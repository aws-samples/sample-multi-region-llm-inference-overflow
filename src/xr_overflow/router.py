# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Client-side router: reads the controller's routing item and invokes the chosen Region.

    router = Router("chat-eu", table_name="xr-overflow-state", table_region="eu-central-1")
    result = router.invoke(json.dumps(payload).encode(), content_type="application/json")
    result.body, result.region, result.retried

Per request:
  1. Use the cached routing item (refreshed every `refresh_seconds`; a stale or missing
     item falls back to 100% home).
  2. Pick a Region by weight, skipping Regions whose circuit is open or whose in-process
     in-flight count reached `max_in_flight` (spill before the endpoint starts queueing).
  3. Invoke. If the call failed *before the model ran* (throttle, model not ready,
     container shed load with 503, connection not established), retry once on another Region.
     Never retry a read timeout, a dropped connection or a model error: the request may
     already have run (`retry_model_errors=True` opts idempotent workloads into one retry of a 5xx).
  4. Watch each Region's failures over a sliding window (5xx from the model, connection and read
     failures, optionally slow answers). A Region clearly worse than the others it shares traffic
     with is an *outlier*: most of its share moves to the other serving Regions and a probe share
     stays, growing back as the window clears. The controller moves capacity; this moves traffic.

Thread-safe. Uses only boto3 and the stdlib.
"""

from __future__ import annotations

import dataclasses
import logging
import random
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping

# ponytail: in-flight counts and circuits are per process. With many router processes,
# max_in_flight should be roughly (endpoint concurrency / processes); a shared counter
# (e.g. a sidecar or gateway) is the upgrade path if that is too coarse.

log = logging.getLogger(__name__)

# Errors returned before the model ran: safe to send the same request elsewhere.
_RETRYABLE_CODES = {"ThrottlingException", "ModelNotReadyException", "ServiceUnavailable",
                    "ServiceUnavailableException", "InternalDependencyException"}
# A container that sheds load (for example vLLM with a bounded queue) answers 503/429,
# which SageMaker surfaces as ModelError with OriginalStatusCode set.
_SHED_STATUS = {429, 503}
_NO_CAPACITY = "has no capacity to process this request"


class NoRouteError(RuntimeError):
    pass


@dataclass(frozen=True)
class Target:
    region: str
    endpoint: str
    inference_component: str | None = None
    url: str | None = None      # EKS target: the HTTPS entry point (POSTed to); None = SageMaker InvokeEndpoint
    auth: str = "none"          # EKS target: "sigv4:<service>", "mtls" or "none"


@dataclass
class Result:
    body: bytes
    region: str
    content_type: str | None
    retried: bool
    reason: str  # routing reason published by the controller


@dataclass
class _Route:
    home: str
    targets: dict[str, Target]
    weights: dict[str, float]
    serving: list[str]  # Regions allowed for retry/spill besides weighted ones (home always is)
    reason: str
    loaded_at: float
    updated_at: float


@dataclass
class _Health:
    in_flight: int = 0
    failures: int = 0       # consecutive failures; only a success resets it (overload leaves it alone)
    open_until: float = 0.0  # > now: open. Set and <= now: half-open, one probe request at a time
    probing: bool = False
    # Outlier detection: requests and failures per time bucket (bucket start -> [requests, failures]).
    buckets: dict[int, list[int]] = field(default_factory=dict)
    shift: float = 1.0       # share of this Region's weight it still gets (1.0 = none moved away)
    shift_at: float = 0.0    # when `shift` last changed


def _window(h: _Health, now: float, seconds: float) -> tuple[int, int]:
    """(requests, failures) over the last `seconds`, dropping buckets that fell out of the window."""
    floor = int(now) - int(seconds)
    for k in [k for k in h.buckets if k < floor]:
        del h.buckets[k]
    req = sum(v[0] for v in h.buckets.values())
    fail = sum(v[1] for v in h.buckets.values())
    return req, fail


class _StreamState:
    failed = False          # a transport or stream error after the stream opened: counts toward the circuit
    outcome = "cancelled"   # the caller stopped early or never iterated: not an error


class Stream:
    """An open response stream: iterate it for the payload bytes.

    Holds the Region's in-flight slot until the stream ends, fails, or is closed. Close it (or use
    `with`) when you may stop before the end; a stream dropped without closing is released when it
    is garbage collected.
    """

    def __init__(self, router: "Router", res: Result, events: Any, started: float):
        self.region, self.content_type, self.retried, self.reason = (res.region, res.content_type,
                                                                     res.retried, res.reason)
        state = _StreamState()
        # The finalizer and the generator never reference this object, so dropping it releases the slot.
        self._release = weakref.finalize(self, _release_stream, router, res.region, started, events, state)
        self._chunks = _chunks(events, router.metrics, res.region, started, state, self._release)

    def __iter__(self) -> "Stream":
        return self

    def __next__(self) -> bytes:
        return next(self._chunks)

    def close(self) -> None:
        self._chunks.close()  # a started generator runs its finally; an unstarted one does not
        self._release()       # runs at most once

    def __enter__(self) -> "Stream":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class StreamResult(tuple):
    """What invoke_stream returns: unpacks as `(region, stream)`, and has the stream's attributes,
    close() and `with` support itself (`with router.invoke_stream(...) as stream:`)."""
    __slots__ = ()

    def __new__(cls, stream: Stream) -> "StreamResult":
        return super().__new__(cls, (stream.region, stream))

    stream = property(lambda self: self[1])
    region = property(lambda self: self[1].region)
    content_type = property(lambda self: self[1].content_type)
    retried = property(lambda self: self[1].retried)
    reason = property(lambda self: self[1].reason)

    def close(self) -> None:
        self[1].close()

    def __enter__(self) -> Stream:
        return self[1]

    def __exit__(self, *exc: Any) -> None:
        self[1].close()


def _chunks(events: Any, metrics: Any, region: str, started: float, state: _StreamState,
            release: Callable[[], Any]) -> Iterator[bytes]:
    first = True
    try:
        for event in events:
            if "PayloadPart" in event:
                if first and metrics:
                    metrics.ttfb(region, time.monotonic() - started)
                first = False
                yield event["PayloadPart"]["Bytes"]
        state.outcome = "ok"
    except Exception:
        # A transport or stream error. GeneratorExit (the caller stopped early) is not an Exception.
        state.outcome, state.failed = "error", True
        raise
    finally:
        release()


def _release_stream(router: "Router", region: str, started: float, events: Any, state: _StreamState) -> None:
    try:
        close = getattr(events, "close", None)  # botocore EventStream: frees the HTTP connection
        if close:
            close()
    except Exception:  # noqa: BLE001 - also runs from garbage collection, must not raise
        log.debug("workload=%s region=%s closing stream failed", router.workload_id, region, exc_info=True)
    finally:
        router._exit(region, "failed" if state.failed else ("ok" if state.outcome == "ok" else "neutral"),
                     time.monotonic() - started)
        if router.metrics:
            router.metrics.request(region, time.monotonic() - started, state.outcome)


@dataclass
class Router:
    workload_id: str
    table_name: str
    table_region: str
    refresh_seconds: float = 10.0
    stale_seconds: float = 300.0          # older routing items are ignored: 100% home
    max_in_flight: int | None = None      # per Region, per process; None = no admission control
    breaker_failures: int = 3             # consecutive retryable failures that open a circuit
    breaker_seconds: float = 30.0
    # Outlier detection (per process): over outlier_window_seconds, a Region with at least
    # outlier_min_requests requests whose failure rate (5xx from the model, connection and read failures,
    # answers slower than outlier_slow_seconds when set) is at least outlier_rate AND at least outlier_gap
    # above the best other Region it shares traffic with keeps outlier_probe_share of its weight; the rest
    # goes to the other serving Regions. The share doubles back each clear window. 0 or None disables it.
    outlier_window_seconds: float = 60.0
    outlier_min_requests: int = 20
    outlier_rate: float = 0.2
    outlier_gap: float = 0.15
    outlier_probe_share: float = 0.05
    outlier_slow_seconds: float | None = None
    # Retry a 5xx from the model once in another Region. Off by default: the model may have run the
    # request (a side effect twice). Turn on for idempotent workloads such as chat completions.
    retry_model_errors: bool = False
    default_targets: Mapping[str, Target] | None = None  # used only if the table is unreachable at start
    default_home: str | None = None
    # Optional: publish what callers see (latency, time to first byte, shed/errors) per Region with
    # PutMetricData, so the controller can use it as a trigger. Needs cloudwatch:PutMetricData.
    metrics_namespace: str | None = None
    metrics_region: str | None = None     # default: table_region
    metrics_interval: float = 60.0
    # A boto3 Session for every AWS call the router makes (InvokeEndpoint in every Region, the table
    # read, PutMetricData). For callers in another account: a session with the inference account's
    # invoker role, e.g. one whose credentials refresh through sts:AssumeRole. Default: boto3's.
    session: Any = None
    # Per-Region SageMaker Runtime URLs, for callers in a VPC without internet access that reach other
    # Regions through interface endpoints (their own DNS names, no Route 53 zone needed), e.g.
    # {"eu-north-1": "https://vpce-0abc-xyz.runtime.sagemaker.eu-north-1.vpce.amazonaws.com"}.
    # Regions not listed use the standard hostname. Default: the XR_ENDPOINT_URLS environment
    # variable (the same mapping as JSON), so pods can set it in their manifest.
    endpoint_urls: Mapping[str, str] | None = None
    # EKS targets over mTLS: (certificate file, key file). Default: XR_CLIENT_CERT / XR_CLIENT_KEY.
    client_cert: tuple[str, str] | None = None
    ca_file: str | None = None            # EKS targets: extra CA bundle to trust (private or test certificates)
    # Injection points for tests.
    client_factory: Callable[[str], Any] | None = None
    http_factory: Callable[[Target], Any] | None = None
    load_item: Callable[[], Mapping[str, Any] | None] | None = None
    metrics_client: Any = None
    clock: Callable[[], float] = time.time
    rng: random.Random = field(default_factory=random.Random)

    def __post_init__(self) -> None:
        # RLock: a stream's finalizer can run from garbage collection while this thread holds the lock.
        self._lock = threading.RLock()
        self._clients_lock = threading.Lock()
        self._route: _Route | None = None
        self._refresh_failing = False
        self._health: dict[str, _Health] = {}
        self._clients: dict[str, Any] = {}
        self._http: dict[str, Any] = {}
        if self.endpoint_urls is None:
            self.endpoint_urls = _endpoint_urls_from_env()
        if self.load_item is None:
            factory = self.session or __import__("boto3")  # deferred so tests run without boto3
            # Short timeouts: a table read sits in the request path when the cached item is due.
            table = factory.resource("dynamodb", region_name=self.table_region,
                                     config=_config(connect_timeout=2, read_timeout=5,
                                                    retries={"mode": "standard", "total_max_attempts": 2})
                                     ).Table(self.table_name)
            self.load_item = lambda: table.get_item(Key={"workload_id": self.workload_id}).get("Item")
        self.metrics: _RouterMetrics | None = None
        if self.metrics_namespace:
            client = self.metrics_client
            if client is None:
                factory = self.session or __import__("boto3")
                client = factory.client("cloudwatch", region_name=self.metrics_region or self.table_region)
            self.metrics = _RouterMetrics(self.workload_id, self.metrics_namespace, client)
            if self.metrics_interval > 0:
                self.metrics.start(self.metrics_interval)

    # ------------------------------------------------------------------ public API

    def close(self) -> None:
        """Stop the metrics thread and send what it has not sent yet. Call at shutdown."""
        if self.metrics:
            self.metrics.stop()
            self.metrics.flush()

    def invoke(self, body: bytes, content_type: str = "application/json",
               accept: str | None = None, **extra: Any) -> Result:
        """InvokeEndpoint through the router. `extra` is passed to boto3 (e.g. CustomAttributes)."""
        _check_extra(extra)
        def call(t: Target) -> Result:
            if t.url:
                _, headers, data = self._http_target(t).post(body, content_type, accept)
                return Result(data, t.region, headers.get("content-type"), False, "")
            r = self._client(t.region).invoke_endpoint(**self._args(t, body, content_type, accept, extra))
            return Result(r["Body"].read(), t.region, r.get("ContentType"), False, "")
        return self._route_call(call)

    def invoke_stream(self, body: bytes, content_type: str = "application/json",
                      accept: str | None = None, **extra: Any) -> StreamResult:
        """InvokeEndpointWithResponseStream. Returns a StreamResult: `region, chunks = ...` still works,
        `chunks` is a Stream of bytes with region, retried, reason, content_type and close().

        Retries happen only if the call fails before the stream opens; once bytes flow,
        an error is raised to the caller.
        """
        _check_extra(extra)
        def call(t: Target) -> Result:
            if t.url:
                _, headers, events = self._http_target(t).post(body, content_type, accept, stream=True)
                return Result(b"", t.region, headers.get("content-type"), False, ""), events
            r = self._client(t.region).invoke_endpoint_with_response_stream(
                **self._args(t, body, content_type, accept, extra))
            return Result(b"", t.region, r.get("ContentType"), False, ""), r["Body"]
        started = time.monotonic()
        res, events = self._route_call(call, hold=True)
        return StreamResult(Stream(self, res, events, started))  # holds the in-flight slot until the stream ends

    # ------------------------------------------------------------------ routing

    def _route_call(self, call: Callable[[Target], Any], hold: bool = False):
        """Run `call` on a picked Region. With hold=True the caller releases the in-flight slot."""
        route = self._current_route()
        tried: list[str] = []
        error: Exception | None = None  # the retryable error from the first attempt
        for attempt in (0, 1):
            region = self._acquire(route, exclude=tried)
            if region is None:
                break
            if error is not None:
                log.warning("workload=%s region=%s retryable error %s, retrying in %s",
                            self.workload_id, tried[-1], _code(error), region)
                if self.metrics:
                    self.metrics.retry(tried[-1])
            tried.append(region)
            started = time.monotonic()
            outcome, handed_over = "neutral", False
            try:
                out = call(route.targets[region])
                outcome, handed_over = "ok", hold
            except Exception as e:  # noqa: BLE001 - classify, then re-raise or retry
                # Overload (the container shed the request, throttling, no capacity, a 503 from the service) is
                # retried but does not open the circuit: under saturation every Region sheds some requests, and
                # opening circuits there refused 83% of requests in round 15 (fix 29). The circuit is for Regions
                # that are broken: connection and read failures and 5xx from the model count, whether or not the
                # request can be retried elsewhere.
                outcome = _circuit_outcome(e)
                if self.metrics:
                    self.metrics.request(region, time.monotonic() - started, "shed" if _overloaded(e) else "error")
                if attempt == 0 and (_retryable(e) or (self.retry_model_errors and _model_5xx(e))):
                    error = e
                    continue
                raise
            finally:  # also on BaseException (KeyboardInterrupt, a cancelled worker): never leak the slot
                if not handed_over:
                    self._exit(region, outcome, time.monotonic() - started)
            if not hold and self.metrics:
                self.metrics.request(region, time.monotonic() - started, "ok")
            res = out[0] if isinstance(out, tuple) else out
            res.retried, res.reason = attempt == 1, route.reason
            return out
        if error is not None:
            raise error  # no other Region to retry in: the original error
        raise NoRouteError(f"no Region available for workload {self.workload_id} (tried {tried})")

    def _acquire(self, route: _Route, exclude: list[str]) -> str | None:
        """Pick a Region and take an in-flight slot in it, atomically (max_in_flight holds across threads)."""
        with self._lock:
            region = self._pick(route, exclude)
            if region is not None:
                h = self._health[region]
                h.in_flight += 1
                if h.open_until:  # half-open: this request is the probe, nobody else goes there until it ends
                    h.probing = True
            return region

    def _pick(self, route: _Route, exclude: list[str]) -> str | None:
        now = self.clock()  # the clock is read before the lock is taken
        with self._lock:
            def usable(r: str, check_cap: bool) -> bool:
                h = self._health.setdefault(r, _Health())
                closed_enough = h.open_until <= now and not (h.open_until and h.probing)
                return (r not in exclude and r in route.targets and closed_enough
                        and (not check_cap or self.max_in_flight is None or h.in_flight < self.max_in_flight))

            weighted = [(r, w) for r, w in route.weights.items() if w > 0 and usable(r, True)]
            if weighted:
                return self._weighted_choice(self._shifted(route, weighted, now, usable))
            # Every weighted Region is saturated or broken: spill to home or a Region the
            # controller reports as serving (never a cold one), rather than queue.
            order = [route.home] + [r for r in route.serving if r != route.home]
            for check_cap in (True, False):
                for r in order:
                    if usable(r, check_cap):
                        return r
            return None

    def _shifted(self, route: _Route, weighted: list[tuple[str, float]], now: float,
                 usable: Callable[[str, bool], bool]) -> list[tuple[str, float]]:
        """Apply the outlier shift to the weights (caller holds the lock). The Regions considered are the
        weighted ones plus the serving ones the controller reports (warm, weight 0): traffic moved away
        from an outlier goes only to them, in proportion to their weights (equally if all are 0)."""
        if not self.outlier_window_seconds or not self.outlier_min_requests:
            return weighted
        pool = dict(weighted)
        for r in [route.home] + list(route.serving):
            if r not in pool and usable(r, True):
                pool[r] = 0.0
        if len(pool) < 2:
            return weighted  # nothing to shift to
        rates: dict[str, float | None] = {}
        for r in pool:
            req, fail = _window(self._health[r], now, self.outlier_window_seconds)
            rates[r] = fail / req if req >= self.outlier_min_requests else None  # None: too few to judge
        out: dict[str, float] = dict(pool)
        for r, rate in rates.items():
            h = self._health[r]
            # Compared with the Regions that have data; failing that, with the warm Regions that get no traffic
            # (weight 0, taken as healthy). Weighted Regions still short of data are waited for.
            others = [v for k, v in rates.items() if k != r and v is not None] or \
                     [0.0 for k, v in rates.items() if k != r and pool[k] == 0]
            outlier = (rate is not None and rate >= self.outlier_rate and others
                       and rate - min(others) >= self.outlier_gap)
            if outlier:
                if h.shift > self.outlier_probe_share:
                    h.shift, h.shift_at = self.outlier_probe_share, now
                    log.warning("workload=%s region=%s outlier: %.0f%% failures in %.0fs, keeping %.0f%% of its "
                                "traffic", self.workload_id, r, rate * 100, self.outlier_window_seconds, h.shift * 100)
                    if self.metrics:
                        self.metrics.outlier(r)
            elif h.shift < 1.0 and now - h.shift_at >= self.outlier_window_seconds:
                h.shift, h.shift_at = min(1.0, h.shift * 2), now  # one clear window: twice the share
                if h.shift >= 1.0:
                    log.info("workload=%s region=%s outlier cleared, full share restored", self.workload_id, r)
            if h.shift < 1.0 and not (h.open_until and h.open_until <= now):  # half-open: the probe must get through
                if self.metrics:
                    self.metrics.active(r)  # OutlierActive: the controller reads it while the shift holds
                # Receivers: the Regions not shifted themselves. With every Region shifted there is nothing
                # better to move to, and moving would only invert the controller's weights (round 26 D).
                receivers = {k: v for k, v in pool.items() if k != r and self._health[k].shift >= 1.0}
                if not receivers:
                    continue
                moved = pool[r] * (1.0 - h.shift)
                out[r] -= moved
                total = sum(receivers.values())
                for k in receivers:
                    out[k] += moved * (receivers[k] / total if total > 0 else 1.0 / len(receivers))
        return [(r, w) for r, w in out.items() if w > 0]

    def _weighted_choice(self, weighted: list[tuple[str, float]]) -> str:
        x = self.rng.random() * sum(w for _, w in weighted)
        for r, w in weighted:
            x -= w
            if x < 0:
                return r
        return weighted[-1][0]

    def _exit(self, region: str, outcome: str, seconds: float | None = None) -> None:
        """Release the in-flight slot and feed the circuit: "ok" closes it, "failed" counts toward
        opening it (or re-opens a half-open one at once), "neutral" (overload, caller's error) does nothing.
        The outlier window counts "ok" and "failed" (a slow "ok" as a failure when outlier_slow_seconds is set)."""
        with self._lock:
            h = self._health[region]
            h.in_flight -= 1
            probe, now = h.probing, self.clock()
            h.probing = False
            if outcome in ("ok", "failed") and self.outlier_window_seconds:
                slow = outcome == "ok" and self.outlier_slow_seconds is not None and seconds is not None \
                    and seconds > self.outlier_slow_seconds
                b = h.buckets.setdefault(int(now) // 5 * 5, [0, 0])
                b[0] += 1
                b[1] += 1 if (outcome == "failed" or slow) else 0
            if outcome == "ok":
                h.failures = 0
                if probe:  # a success that was in flight when the circuit opened does not close it
                    h.open_until = 0.0
                    log.info("workload=%s region=%s circuit closed, probe succeeded", self.workload_id, region)
            elif outcome == "failed" and h.open_until <= now:  # failures while open neither count nor extend
                if probe or h.failures + 1 >= self.breaker_failures:
                    h.open_until, h.failures = now + self.breaker_seconds, 0
                    log.warning("workload=%s region=%s circuit open for %.0fs%s", self.workload_id, region,
                                self.breaker_seconds, " (probe failed)" if probe else "")
                    if self.metrics:
                        self.metrics.circuit_open(region)
                    if self.outlier_window_seconds and h.shift > self.outlier_probe_share:
                        # A circuit that opened is outlier evidence too: when it closes again, the Region comes
                        # back at the probe share and grows, instead of taking its full weight at once and
                        # tripping again (round 26: 35% failures gave open/close cycles of 30 s with a burst of
                        # errors each time the circuit closed).
                        h.shift, h.shift_at = self.outlier_probe_share, now
                else:
                    h.failures += 1

    # ------------------------------------------------------------------ routing item cache

    def _current_route(self) -> _Route:
        now = self.clock()
        route = self._route
        if route is None or now - route.loaded_at >= self.refresh_seconds:
            try:
                route = self._parse(self.load_item(), now)
                if self._refresh_failing:
                    log.warning("workload=%s routing item readable again", self.workload_id)
                self._refresh_failing = False
            except Exception as e:  # noqa: BLE001 - keep serving from the last good route
                # Stack trace on the first failure, one line per refresh interval after that.
                log.warning("workload=%s cannot refresh routing item (%s), keeping the last route for %.0fs",
                            self.workload_id, _code(e), self.refresh_seconds, exc_info=not self._refresh_failing)
                self._refresh_failing = True
                # Back off one refresh interval instead of reading the table on every request.
                route = dataclasses.replace(self._route, loaded_at=now) if self._route else self._default_route(now)
            self._route = route
        if now - route.updated_at > self.stale_seconds:
            # The controller stopped publishing: do not keep spilling on old data.
            return _Route(route.home, route.targets, {route.home: 1.0}, [], "stale",
                          route.loaded_at, route.updated_at)
        return route

    def _parse(self, item: Mapping[str, Any] | None, now: float) -> _Route:
        if not item:
            return self._default_route(now)
        targets = {r: Target(r, t.get("endpoint", ""), t.get("inference_component"), t.get("url"), t.get("auth", "none"))
                   for r, t in item["targets"].items()}
        weights = {r: float(w) for r, w in item["weights"].items() if r in targets}
        serving = [r for r in item.get("serving", []) if r in targets]
        return _Route(item["home"], targets, weights, serving, item.get("reason", ""), now,
                      float(item["updated_at"]))

    def _default_route(self, now: float) -> _Route:
        if not self.default_targets or not self.default_home:
            raise NoRouteError(f"no routing item for workload {self.workload_id} and no defaults")
        return _Route(self.default_home, dict(self.default_targets), {self.default_home: 1.0},
                      [], "default", now, now)

    # ------------------------------------------------------------------ helpers

    def _client(self, region: str):
        client = self._clients.get(region)
        if client is not None:
            return client
        with self._clients_lock:  # boto3 client creation is not thread-safe
            if region not in self._clients:
                if self.client_factory:
                    self._clients[region] = self.client_factory(region)
                else:
                    factory = self.session or __import__("boto3")
                    # Short connect timeout so a broken Region fails fast; read timeout fits LLM calls.
                    url = (self.endpoint_urls or {}).get(region)
                    self._clients[region] = factory.client(
                        "sagemaker-runtime", region_name=region, config=_runtime_config(self.max_in_flight),
                        **({"endpoint_url": url} if url else {}))
            return self._clients[region]

    def _http_target(self, t: Target):
        target = self._http.get(t.region)
        if target is not None and target.url == t.url and target.auth == t.auth:
            return target
        with self._clients_lock:
            if self.http_factory:
                self._http[t.region] = self.http_factory(t)
            else:
                from .http_transport import HttpTarget
                self._http[t.region] = HttpTarget(t.url, t.region, t.auth, session=self.session,
                                                  client_cert=self.client_cert, ca_file=self.ca_file)
            return self._http[t.region]

    @staticmethod
    def _args(t: Target, body: bytes, content_type: str, accept: str | None,
              extra: Mapping[str, Any]) -> dict[str, Any]:
        args = {"EndpointName": t.endpoint, "Body": body, "ContentType": content_type, **extra}
        if accept:
            args["Accept"] = accept
        if t.inference_component:
            args["InferenceComponentName"] = t.inference_component
        return args


def _endpoint_urls_from_env() -> dict[str, str]:
    import json
    import os
    raw = os.environ.get("XR_ENDPOINT_URLS", "").strip()
    if not raw:
        return {}
    urls = json.loads(raw)  # a malformed value fails at start, not at the first spill
    if not isinstance(urls, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.startswith("https://")
                                             for k, v in urls.items()):
        raise ValueError('XR_ENDPOINT_URLS must be a JSON object of Region to https:// URL')
    return urls


_ROUTER_OWNED = frozenset({"EndpointName", "InferenceComponentName", "Body", "ContentType", "Accept"})


def _check_extra(extra: Mapping[str, Any]) -> None:
    """Code moved from a plain invoke_endpoint call often keeps these. The router sets them per
    Region; passed through, EndpointName would pin every Region to one endpoint name."""
    owned = sorted(set(extra) & _ROUTER_OWNED)
    if owned:
        raise TypeError(f"Router sets {', '.join(owned)} itself: pass the body as the first argument, "
                        "content_type= and accept= as keywords, and remove the others")


def _code(e: Exception) -> str:
    response = getattr(e, "response", None) or {}
    return response.get("Error", {}).get("Code", type(e).__name__)


class _RouterMetrics:
    """Per-Region request metrics as seen by this process, sent with PutMetricData.

    Metrics (dimensions Workload, Region): RequestLatency and TimeToFirstByte (Seconds, sent as
    value/count pairs so CloudWatch percentiles work), Requests, Shed (refused because the Region is
    busy: throttled, 429/503 from the container, no capacity), Errors (any other failure, including
    other errors that are retried), Retries, OutlierShift (this process moved traffic away from the
    Region), CircuitOpen (this process opened or re-opened the Region's circuit), OutlierActive (requests
    routed while this process held the Region at a reduced share) (Count). A stream the caller closed early counts as a Request only.
    """

    def __init__(self, workload_id: str, namespace: str, client: Any):
        self.workload_id, self.namespace, self.client = workload_id, namespace, client
        self._lock = threading.RLock()  # see Router._lock
        self._stopped = threading.Event()
        self._reset()

    def _reset(self) -> None:
        self._latency: dict[str, dict[float, int]] = {}
        self._ttfb: dict[str, dict[float, int]] = {}
        self._counts: dict[tuple[str, str], int] = {}

    def request(self, region: str, seconds: float, outcome: str) -> None:
        with self._lock:
            if outcome == "ok":
                bucket = self._latency.setdefault(region, {})
                key = round(seconds, 2)  # 10 ms buckets keep the value list short
                bucket[key] = bucket.get(key, 0) + 1
            self._count(region, "Requests")
            if outcome in ("shed", "error"):
                self._count(region, "Shed" if outcome == "shed" else "Errors")

    def ttfb(self, region: str, seconds: float) -> None:
        with self._lock:
            bucket = self._ttfb.setdefault(region, {})
            key = round(seconds, 2)
            bucket[key] = bucket.get(key, 0) + 1

    def retry(self, region: str) -> None:
        with self._lock:
            self._count(region, "Retries")

    def outlier(self, region: str) -> None:
        with self._lock:
            self._count(region, "OutlierShift")

    def circuit_open(self, region: str) -> None:
        with self._lock:
            self._count(region, "CircuitOpen")

    def active(self, region: str) -> None:
        with self._lock:
            self._count(region, "OutlierActive")

    def _count(self, region: str, name: str) -> None:
        self._counts[(region, name)] = self._counts.get((region, name), 0) + 1

    def start(self, interval: float) -> None:
        def loop() -> None:
            while not self._stopped.wait(interval):
                self.flush()
        threading.Thread(target=loop, name="xr-router-metrics", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def flush(self) -> list[dict[str, Any]]:
        with self._lock:
            latency, ttfb, counts = self._latency, self._ttfb, self._counts
            self._reset()
        data: list[dict[str, Any]] = []

        def dims(region: str) -> list[dict[str, str]]:
            return [{"Name": "Workload", "Value": self.workload_id}, {"Name": "Region", "Value": region}]
        for name, series in (("RequestLatency", latency), ("TimeToFirstByte", ttfb)):
            for region, bucket in series.items():
                items = sorted(bucket.items())
                for i in range(0, len(items), 150):  # PutMetricData allows 150 values per datum
                    chunk = items[i:i + 150]
                    data.append({"MetricName": name, "Dimensions": dims(region), "Unit": "Seconds",
                                 "Values": [v for v, _ in chunk], "Counts": [float(c) for _, c in chunk]})
        for (region, name), n in counts.items():
            data.append({"MetricName": name, "Dimensions": dims(region), "Unit": "Count", "Value": float(n)})
        try:
            for i in range(0, len(data), 1000):
                self.client.put_metric_data(Namespace=self.namespace, MetricData=data[i:i + 1000])
        except Exception:  # noqa: BLE001 - metrics must never break requests
            log.exception("workload=%s router metrics not sent", self.workload_id)
        return data


_SDK_RETRIES = {"mode": "standard", "total_max_attempts": 1}  # one attempt per Region: the router retries


def _config(**kw: Any):
    try:
        from botocore.config import Config
    except ImportError:  # a test session without botocore installed
        return None
    return Config(**kw)


def _runtime_config(max_in_flight: int | None = None):
    # total_max_attempts, not max_attempts: in botocore max_attempts counts retries, so max_attempts=1 made two
    # attempts to the same Region (4 s on a blackholed address instead of 2 s; round 14). The router does the retry.
    # The HTTP pool (botocore default 10) must hold max_in_flight requests, or they queue inside botocore.
    return _config(connect_timeout=2, read_timeout=120, retries=dict(_SDK_RETRIES),
                   max_pool_connections=max(max_in_flight or 64, 10))


_TRANSPORT_ERRORS = {"EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError"}
_SERVICE_ERRORS = {"ModelNotReadyException", "InternalDependencyException", "InternalFailure", "InternalServerError",
                   "GatewayTimeout"}  # GatewayTimeout: an HTTP 504 from an EKS entry point (http_transport)


def _circuit_outcome(e: Exception) -> str:
    """What a failed request says about its Region: "failed" (broken: connection or read failure, 5xx from
    the model or the service) or "neutral" (busy, or the caller's own error: nothing about the Region)."""
    if _overloaded(e):
        return "neutral"
    if type(e).__name__ in _TRANSPORT_ERRORS:
        return "failed"
    response = getattr(e, "response", None)
    if not response:
        return "neutral"  # raised locally (parameter validation, a cancelled worker): not the Region's doing
    code = response.get("Error", {}).get("Code", "")
    if code in _SERVICE_ERRORS:
        return "failed"
    if code == "ModelError":
        status = response.get("OriginalStatusCode")
        return "failed" if status is None or int(status) >= 500 else "neutral"  # 4xx: the request, not the model
    return "neutral"


def _model_5xx(e: Exception) -> bool:
    """A 5xx from the model itself (not a shed 503/429): retried only with retry_model_errors."""
    response = getattr(e, "response", None) or {}
    if response.get("Error", {}).get("Code", "") != "ModelError":
        return False
    status = response.get("OriginalStatusCode")
    return status is not None and int(status) >= 500 and status not in _SHED_STATUS


def _overloaded(e: Exception) -> bool:
    """The destination refused the request because it is busy, not because it is broken."""
    response = getattr(e, "response", None) or {}
    code = response.get("Error", {}).get("Code", "")
    if code in {"ThrottlingException", "ServiceUnavailable", "ServiceUnavailableException"}:
        return True  # SageMaker's own 503 says "not now", like a shed request; the Region is not shown broken
    if code == "ValidationError" and _NO_CAPACITY in str(response.get("Error", {}).get("Message", "")):
        return True
    return code == "ModelError" and response.get("OriginalStatusCode") in _SHED_STATUS


def _retryable(e: Exception) -> bool:
    """True only when the request certainly did not run on the model."""
    name = type(e).__name__
    if name in {"EndpointConnectionError", "ConnectTimeoutError"}:
        return True  # no connection was made
    if name in {"ReadTimeoutError", "ConnectionClosedError"}:
        return False  # the request was sent: the model may have run
    response = getattr(e, "response", None)
    if not response:
        return False
    code = response.get("Error", {}).get("Code", "")
    if code in _RETRYABLE_CODES:
        return True
    if code == "ValidationError" and _NO_CAPACITY in str(response.get("Error", {}).get("Message", "")):
        # An inference component at zero copies refuses the request before any model runs
        # (HTTP 400; seen in the sandbox when the home lost its capacity).
        return True
    if code == "ModelError":
        return response.get("OriginalStatusCode") in _SHED_STATUS
    return False
