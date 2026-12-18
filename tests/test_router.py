# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Router checks with fake SageMaker runtime clients and a fake routing item. Stdlib only."""

import gc
import io
import random
import sys
import threading
import time
import unittest
from unittest.mock import patch
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import xr_overflow.router as router_mod
from xr_overflow.router import NoRouteError, Router, Target  # noqa: E402

NOW = 1_000_000.0


class ClientError(Exception):  # shaped like botocore.exceptions.ClientError
    def __init__(self, code, original_status=None, message=""):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": message}}
        if original_status:
            self.response["OriginalStatusCode"] = original_status


class ReadTimeoutError(Exception):  # name matches botocore's
    pass


class EndpointConnectionError(Exception):  # names match botocore's
    pass


class ConnectTimeoutError(Exception):
    pass


class ConnectionClosedError(Exception):
    pass


class FakeEvents:
    """Shaped like botocore's EventStream: iterable, with close()."""

    def __init__(self, error=None):
        self.error, self.closed = error, False

    def __iter__(self):
        yield {"PayloadPart": {"Bytes": b"a"}}
        if self.error:
            raise self.error
        yield {"PayloadPart": {"Bytes": b"b"}}

    def close(self):
        self.closed = True


class FakeRuntime:
    def __init__(self, region, script, hook=None):
        self.region, self.script, self.calls, self.hook, self.events = region, script, [], hook, []

    def invoke_endpoint(self, **kw):
        self.calls.append(kw)
        if self.hook:
            self.hook(self.region)
        outcome = self.script.get(self.region)
        if isinstance(outcome, Exception):
            raise outcome
        return {"Body": io.BytesIO(f"ok-{self.region}".encode()), "ContentType": "application/json"}

    def invoke_endpoint_with_response_stream(self, **kw):
        self.calls.append(kw)
        outcome = self.script.get(self.region)
        if isinstance(outcome, Exception):
            raise outcome
        self.events.append(FakeEvents(self.script.get("stream_error")))
        return {"Body": self.events[-1], "ContentType": "text/event-stream"}


def item(weights, updated_at=NOW, reason="test", serving=("eu-central-1", "eu-south-2")):
    # eu-north-1 is cold (not serving) unless a test says otherwise.
    return {"workload_id": "chat-eu", "home": "eu-central-1", "reason": reason,
            "updated_at": updated_at, "weights": weights, "serving": list(serving),
            "targets": {"eu-central-1": {"endpoint": "chat-euc1", "inference_component": "chat-euc1-ic"},
                        "eu-south-2": {"endpoint": "chat-eus2", "inference_component": "chat-eus2-ic"},
                        "eu-north-1": {"endpoint": "chat-eun1"}}}


def make_router(routing_item, script=None, hook=None, **kw):
    script = script if script is not None else {}
    clients = {}

    def factory(region):
        clients[region] = FakeRuntime(region, script, hook)
        return clients[region]

    kw.setdefault("load_item", lambda: routing_item)
    kw.setdefault("clock", lambda: NOW)
    r = Router("chat-eu", "xr-overflow-state", "eu-central-1", client_factory=factory,
               rng=random.Random(7), **kw)  # nosec B311 - weighted routing, not security
    return r, clients


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class RouterTests(unittest.TestCase):
    def test_weighted_split(self):
        r, _ = make_router(item({"eu-central-1": 0.8, "eu-south-2": 0.2, "eu-north-1": 0}))
        served = Counter(r.invoke(b"{}").region for _ in range(2000))
        self.assertAlmostEqual(served["eu-south-2"] / 2000, 0.2, delta=0.03)
        self.assertEqual(served["eu-north-1"], 0)

    def test_migration_example_from_docs(self):
        # docs/migrating.md: the "after" call, and what a plain invoke_endpoint response maps to.
        r, clients = make_router(item({"eu-central-1": 1.0}))
        res = r.invoke(b'{"inputs": "hi"}', content_type="application/json", accept="application/json",
                       CustomAttributes="trace=1")
        self.assertEqual((res.body, res.region, res.content_type, res.retried), (b"ok-eu-central-1", "eu-central-1",
                                                                               "application/json", False))
        call = clients["eu-central-1"].calls[0]
        self.assertEqual(call["EndpointName"], "chat-euc1")
        self.assertEqual(call["Accept"], "application/json")
        self.assertEqual(call["CustomAttributes"], "trace=1")
        region, chunks = r.invoke_stream(b"{}")
        self.assertEqual((region, b"".join(chunks)), ("eu-central-1", b"ab"))
        with r.invoke_stream(b"{}") as stream:  # the same result, used as a stream
            self.assertEqual((stream.region, stream.retried, stream.reason, stream.content_type),
                             ("eu-central-1", False, "test", "text/event-stream"))
            self.assertEqual(b"".join(stream), b"ab")

    def test_arguments_kept_from_a_plain_call_are_rejected(self):
        # Kept by mistake when moving code: EndpointName would pin every Region to one name.
        r, clients = make_router(item({"eu-central-1": 0.5, "eu-south-2": 0.5}))
        for kw in ({"EndpointName": "chat-euc1"}, {"InferenceComponentName": "chat-euc1-ic"}, {"Body": b"{}"},
                   {"ContentType": "application/json"}, {"Accept": "application/json"}):
            with self.assertRaisesRegex(TypeError, "Router sets"):
                r.invoke(b"{}", **kw)
            with self.assertRaisesRegex(TypeError, "Router sets"):
                r.invoke_stream(b"{}", **kw)
        self.assertFalse(any(c.calls for c in clients.values()))  # nothing was sent

    def test_endpoint_urls_go_to_the_clients_of_those_regions_only(self):
        made = {}

        class Session:
            def client(self, service, region_name, **kw):
                made[region_name] = kw.get("endpoint_url")
                return FakeRuntime(region_name, {})
        url = "https://vpce-0abc-xyz.runtime.sagemaker.eu-south-2.vpce.amazonaws.com"
        r = Router("chat-eu", "t", "eu-central-1", session=Session(), endpoint_urls={"eu-south-2": url},
                   load_item=lambda: item({"eu-central-1": 0.5, "eu-south-2": 0.5}), clock=lambda: NOW,
                   rng=random.Random(1))  # nosec B311 - weighted routing, not security
        for _ in range(20):
            r.invoke(b"{}")
        self.assertEqual(made, {"eu-central-1": None, "eu-south-2": url})

    def test_endpoint_urls_from_the_environment(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"XR_ENDPOINT_URLS": '{"eu-north-1": "https://vpce-1.example"}'}):
            r, _ = make_router(item({"eu-central-1": 1.0}))
            self.assertEqual(r.endpoint_urls, {"eu-north-1": "https://vpce-1.example"})
        with mock.patch.dict(os.environ, {"XR_ENDPOINT_URLS": '{"eu-north-1": "http://plain"}'}):
            with self.assertRaisesRegex(ValueError, "XR_ENDPOINT_URLS"):
                make_router(item({"eu-central-1": 1.0}))

    def test_inference_component_is_passed(self):
        r, clients = make_router(item({"eu-central-1": 1.0}))
        r.invoke(b"{}")
        self.assertEqual(clients["eu-central-1"].calls[0]["InferenceComponentName"], "chat-euc1-ic")

    def test_retry_once_when_model_did_not_run(self):
        r, _ = make_router(item({"eu-central-1": 1.0, "eu-south-2": 0}),
                           script={"eu-central-1": ClientError("ThrottlingException")})
        res = r.invoke(b"{}")
        self.assertTrue(res.retried)
        self.assertNotEqual(res.region, "eu-central-1")

    def test_container_shedding_load_is_retried(self):
        r, _ = make_router(item({"eu-central-1": 1.0}),
                           script={"eu-central-1": ClientError("ModelError", original_status=503)})
        self.assertTrue(r.invoke(b"{}").retried)

    def test_component_without_capacity_is_retried(self):
        # Sandbox: an inference component at zero copies answers HTTP 400 ValidationError.
        msg = ("Inference Component has no capacity to process this request. ApplicationAutoScaling "
               "may be in-progress (if configured) or try to increase the capacity by invoking "
               "UpdateInferenceComponentRuntimeConfig API.")
        r, _ = make_router(item({"eu-central-1": 1.0}),
                           script={"eu-central-1": ClientError("ValidationError", message=msg)})
        res = r.invoke(b"{}")
        self.assertTrue(res.retried)
        self.assertEqual(res.region, "eu-south-2")

    def test_errors_before_the_model_ran_are_retried(self):
        for err in (ClientError("ModelError", original_status=429), ClientError("ModelNotReadyException"),
                    ClientError("InternalDependencyException"), EndpointConnectionError("no route"),
                    ConnectTimeoutError("connect")):
            r, clients = make_router(item({"eu-central-1": 1.0}), script={"eu-central-1": err})
            res = r.invoke(b"{}")
            self.assertEqual((res.region, res.retried), ("eu-south-2", True), repr(err))

    def test_no_retry_when_model_may_have_run(self):
        for err in (ReadTimeoutError("read"), ClientError("ModelError", original_status=500),
                    ClientError("ValidationError"), ConnectionClosedError("closed after send")):
            r, clients = make_router(item({"eu-central-1": 1.0}), script={"eu-central-1": err})
            with self.assertRaises(type(err)):
                r.invoke(b"{}")
            self.assertEqual(list(clients), ["eu-central-1"], f"{err!r} must not be retried")

    def test_stream_holds_in_flight_slot_until_done(self):
        r, _ = make_router(item({"eu-central-1": 1.0}))
        region, chunks = r.invoke_stream(b"{}")
        self.assertEqual(r._health[region].in_flight, 1)  # stream open
        self.assertEqual(b"".join(chunks), b"ab")
        self.assertEqual(r._health[region].in_flight, 0)  # released at the end
        self.assertTrue(r._clients["eu-central-1"].events[0].closed)

    def test_stream_closed_early_is_not_a_failure(self):
        cw = FakeCloudWatch()
        r, clients = make_router(item({"eu-central-1": 1.0}), breaker_failures=1, metrics_namespace="N",
                                 metrics_client=cw, metrics_interval=0)
        for _ in range(3):
            _, chunks = r.invoke_stream(b"{}")
            self.assertEqual(next(chunks), b"a")
            chunks.close()  # the caller stopped reading
        h = r._health["eu-central-1"]
        self.assertEqual((h.in_flight, h.failures, h.open_until), (0, 0, 0.0))
        for _ in range(3):  # a for loop left with break, then dropped
            for _chunk in r.invoke_stream(b"{}")[1]:
                break
        gc.collect()
        self.assertEqual((h.in_flight, h.failures, h.open_until), (0, 0, 0.0))
        self.assertTrue(all(e.closed for e in clients["eu-central-1"].events))
        names = {d["MetricName"] for d in r.metrics.flush()}
        self.assertNotIn("Errors", names)
        self.assertIn("Requests", names)

    def test_stream_error_is_a_failure(self):
        r, clients = make_router(item({"eu-central-1": 1.0}), breaker_failures=1,
                                 script={"stream_error": ConnectionClosedError("mid-stream")})
        _, chunks = r.invoke_stream(b"{}")
        with self.assertRaises(ConnectionClosedError):
            list(chunks)
        h = r._health["eu-central-1"]
        self.assertEqual(h.in_flight, 0)
        self.assertGreater(h.open_until, NOW)
        self.assertTrue(clients["eu-central-1"].events[0].closed)

    def test_never_iterated_stream_releases_its_slot(self):
        r, clients = make_router(item({"eu-central-1": 1.0}), breaker_failures=1)
        res = r.invoke_stream(b"{}")
        self.assertEqual(r._health["eu-central-1"].in_flight, 1)
        res.close()
        res.close()  # twice is harmless
        self.assertEqual(r._health["eu-central-1"].in_flight, 0)
        self.assertTrue(clients["eu-central-1"].events[0].closed)
        r.invoke_stream(b"{}")  # dropped at once: the finalizer releases the slot
        gc.collect()
        h = r._health["eu-central-1"]
        self.assertEqual((h.in_flight, h.open_until), (0, 0.0))

    def test_stream_open_failure_is_retried(self):
        r, _ = make_router(item({"eu-central-1": 1.0}), script={"eu-central-1": ClientError("ThrottlingException")})
        res = r.invoke_stream(b"{}")
        self.assertEqual((res.region, res.retried, b"".join(res.stream)), ("eu-south-2", True, b"ab"))
        self.assertEqual(r._health["eu-central-1"].in_flight, 0)

    def test_cold_region_never_used_for_retry(self):
        r, clients = make_router(item({"eu-central-1": 1.0}, serving=["eu-central-1"]),
                                 script={"eu-central-1": ClientError("ThrottlingException")})
        with self.assertRaises(ClientError):  # original error, not a call into a cold Region
            r.invoke(b"{}")
        self.assertEqual(list(clients), ["eu-central-1"])

    def test_stale_item_falls_back_to_home(self):
        r, _ = make_router(item({"eu-central-1": 0.5, "eu-south-2": 0.5}, updated_at=NOW - 3600))
        self.assertEqual({r.invoke(b"{}").region for _ in range(50)}, {"eu-central-1"})

    def test_admission_control_spills_when_home_is_full(self):
        r, _ = make_router(item({"eu-central-1": 1.0}), max_in_flight=2)
        route = r._current_route()
        for _ in range(2):  # two requests already in flight
            self.assertEqual(r._acquire(route, []), "eu-central-1")
        self.assertEqual(r.invoke(b"{}").region, "eu-south-2")  # first non-home target in order

    def test_max_in_flight_holds_across_threads(self):
        threads, cap = 8, 4
        lock, now, peak = threading.Lock(), Counter(), Counter()
        barrier = threading.Barrier(threads, timeout=10)

        def hook(region):
            with lock:
                now[region] += 1
                peak[region] = max(peak[region], now[region])
            barrier.wait()  # all requests in flight at once
            with lock:
                now[region] -= 1
        r, _ = make_router(item({"eu-central-1": 0.5, "eu-south-2": 0.5}), hook=hook, max_in_flight=cap)
        errors = []

        def run():
            try:
                r.invoke(b"{}")
            except Exception as e:  # noqa: BLE001 - reported below
                errors.append(e)
        workers = [threading.Thread(target=run) for _ in range(threads)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        self.assertEqual(errors, [])
        self.assertEqual(peak, Counter({"eu-central-1": cap, "eu-south-2": cap}))
        self.assertEqual({h.in_flight for h in r._health.values()}, {0})

    def test_slot_released_on_base_exception(self):
        def hook(region):
            raise KeyboardInterrupt
        r, _ = make_router(item({"eu-central-1": 1.0}), hook=hook)
        with self.assertRaises(KeyboardInterrupt):
            r.invoke(b"{}")
        self.assertEqual(r._health["eu-central-1"].in_flight, 0)

    def test_circuit_opens_after_repeated_failures(self):
        r, clients = make_router(item({"eu-central-1": 1.0}), breaker_failures=2,
                                 script={"eu-central-1": ClientError("InternalDependencyException")})
        for _ in range(2):
            r.invoke(b"{}")  # each retried elsewhere
        self.assertGreater(r._health["eu-central-1"].open_until, NOW)
        for _ in range(3):  # home skipped while its circuit is open
            self.assertEqual(r.invoke(b"{}").region, "eu-south-2")
        self.assertEqual(len(clients["eu-central-1"].calls), 2)

    def test_circuit_closes_after_breaker_seconds(self):
        clock = Clock()
        script = {"eu-central-1": ClientError("InternalDependencyException")}
        r, clients = make_router(item({"eu-central-1": 1.0}), script=script, breaker_failures=2,
                                 breaker_seconds=30, clock=clock)
        for _ in range(2):
            r.invoke(b"{}")
        script.clear()  # home recovered
        clock.now = NOW + 29
        self.assertEqual(r.invoke(b"{}").region, "eu-south-2")
        clock.now = NOW + 31
        self.assertEqual(r.invoke(b"{}").region, "eu-central-1")

    def test_no_route_when_every_circuit_is_open(self):
        down = ClientError("InternalDependencyException")
        r, _ = make_router(item({"eu-central-1": 1.0}), breaker_failures=1,
                           script={"eu-central-1": down, "eu-south-2": down})
        with self.assertRaises(ClientError):  # home failed, the retry Region failed too
            r.invoke(b"{}")
        with self.assertRaises(NoRouteError):
            r.invoke(b"{}")

    def test_retry_region_failing_is_not_retried_again(self):
        busy = ClientError("ThrottlingException")
        r, clients = make_router(item({"eu-central-1": 1.0}, serving=("eu-central-1", "eu-south-2", "eu-north-1")),
                                 script={"eu-central-1": busy, "eu-south-2": busy, "eu-north-1": busy})
        with self.assertRaises(ClientError):
            r.invoke(b"{}")
        self.assertEqual(sum(len(c.calls) for c in clients.values()), 2)
        self.assertNotIn("eu-north-1", clients)

    def test_table_down_keeps_last_route_and_backs_off(self):
        clock, reads, table = Clock(), [], {"up": True}

        def load():
            reads.append(clock.now)
            if not table["up"]:
                raise ClientError("ProvisionedThroughputExceededException")
            return item({"eu-south-2": 1.0})
        r, _ = make_router(None, load_item=load, clock=clock, refresh_seconds=10)
        self.assertEqual(r.invoke(b"{}").region, "eu-south-2")
        table["up"] = False
        clock.now = NOW + 10
        with self.assertLogs("xr_overflow.router", "WARNING") as logs:
            for _ in range(5):
                self.assertEqual(r.invoke(b"{}").region, "eu-south-2")  # last good route
            clock.now = NOW + 20
            r.invoke(b"{}")
        self.assertEqual(reads, [NOW, NOW + 10, NOW + 20])  # one read per refresh interval, not per request
        self.assertEqual(len(logs.records), 2)
        self.assertTrue(logs.records[0].exc_info)   # stack trace once
        self.assertFalse(logs.records[1].exc_info)  # then one line

    def test_overload_is_retried_but_never_opens_the_circuit(self):
        # Round 15 (fix 29): two Regions shedding 503s under load opened both circuits and refused 83% of requests.
        for err in (ClientError("ModelError", original_status=503), ClientError("ThrottlingException"),
                    ClientError("ValidationError", message="Inference Component has no capacity to process this request")):
            r, _ = make_router(item({"eu-central-1": 1.0}), breaker_failures=2, script={"eu-central-1": err})
            for _ in range(5):
                self.assertEqual(r.invoke(b"{}").region, "eu-south-2")  # retried elsewhere every time
            self.assertLessEqual(r._health["eu-central-1"].open_until, NOW, err.response["Error"]["Code"])

    def test_half_open_circuit_lets_one_probe_through(self):
        # After breaker_seconds one request probes the Region; a failure re-opens the circuit at once
        # (not after breaker_failures more), a success closes it.
        clock = Clock()
        script = {"eu-central-1": EndpointConnectionError("down")}
        r, clients = make_router(item({"eu-central-1": 1.0}), script=script, breaker_failures=3,
                                 breaker_seconds=30, clock=clock)
        for _ in range(3):
            r.invoke(b"{}")
        clock.now = NOW + 31
        self.assertEqual(r.invoke(b"{}").region, "eu-south-2")  # the probe failed, retried elsewhere
        self.assertEqual(len(clients["eu-central-1"].calls), 4)
        self.assertGreater(r._health["eu-central-1"].open_until, clock.now)  # re-opened by one failure
        for _ in range(3):
            r.invoke(b"{}")
        self.assertEqual(len(clients["eu-central-1"].calls), 4)  # no more attempts while open
        clock.now = NOW + 62
        script.clear()  # recovered
        self.assertEqual(r.invoke(b"{}").region, "eu-central-1")  # probe succeeded
        self.assertEqual(r._health["eu-central-1"].open_until, 0.0)
        self.assertFalse(r._health["eu-central-1"].probing)

    def test_half_open_probe_is_a_single_request(self):
        clock = Clock()
        r, clients = make_router(item({"eu-central-1": 1.0}), breaker_failures=1, breaker_seconds=30, clock=clock,
                                 script={"eu-central-1": EndpointConnectionError("down")})
        r.invoke(b"{}")
        clock.now = NOW + 31
        with r._lock:
            # Simulate a probe in flight: a second request must not go to the half-open Region.
            self.assertEqual(r._acquire(r._current_route(), []), "eu-central-1")
            self.assertTrue(r._health["eu-central-1"].probing)
            self.assertEqual(r._acquire(r._current_route(), []), "eu-south-2")
        r._exit("eu-central-1", "ok")
        r._exit("eu-south-2", "ok")
        self.assertEqual(r._health["eu-central-1"].open_until, 0.0)

    def test_non_retryable_transport_errors_open_the_circuit(self):
        # A read timeout or a 5xx from the model is raised to the caller (the model may have run), but
        # three of them in a row still mean the Region is broken.
        for err in (ReadTimeoutError("read"), ConnectionClosedError("closed"),
                    ClientError("ModelError", original_status=500), ClientError("ModelError")):
            r, clients = make_router(item({"eu-central-1": 1.0}), breaker_failures=3, script={"eu-central-1": err})
            for _ in range(3):
                with self.assertRaises(type(err)):
                    r.invoke(b"{}")
            self.assertGreater(r._health["eu-central-1"].open_until, NOW, repr(err))
            self.assertEqual(r.invoke(b"{}").region, "eu-south-2")  # circuit open: home skipped
            self.assertEqual(len(clients["eu-central-1"].calls), 3)

    def test_callers_errors_and_overload_are_neutral_for_the_circuit(self):
        # A 4xx from the model or a validation error says nothing about the Region; overload neither
        # counts nor resets the failure count (only a success does).
        for err in (ClientError("ModelError", original_status=400), ClientError("ValidationError", message="bad body"),
                    ClientError("ServiceUnavailable"), ClientError("ModelError", original_status=503)):
            r, _ = make_router(item({"eu-central-1": 1.0}), breaker_failures=2, script={"eu-central-1": err})
            for _ in range(5):
                try:
                    r.invoke(b"{}")
                except ClientError:
                    pass
            self.assertEqual(r._health["eu-central-1"].open_until, 0.0, repr(err))
        script = {"eu-central-1": EndpointConnectionError("down")}
        r, _ = make_router(item({"eu-central-1": 1.0}), breaker_failures=2, script=script)
        r.invoke(b"{}")  # failure 1
        script["eu-central-1"] = ClientError("ModelError", original_status=503)
        r.invoke(b"{}")  # shed: neutral, the count stays at 1
        self.assertEqual(r._health["eu-central-1"].failures, 1)
        script["eu-central-1"] = EndpointConnectionError("down")
        r.invoke(b"{}")  # failure 2 opens the circuit
        self.assertGreater(r._health["eu-central-1"].open_until, NOW)

    def test_in_flight_success_does_not_close_an_open_circuit(self):
        r, _ = make_router(item({"eu-central-1": 1.0}), breaker_failures=1,
                           script={"eu-central-1": EndpointConnectionError("down")})
        route = r._current_route()
        self.assertEqual(r._acquire(route, []), "eu-central-1")  # a slow request, started before the failure
        r.invoke(b"{}")  # fails: circuit opens
        self.assertGreater(r._health["eu-central-1"].open_until, NOW)
        r._exit("eu-central-1", "ok")  # the slow one comes back fine
        self.assertGreater(r._health["eu-central-1"].open_until, NOW)  # still open
        self.assertEqual(r._health["eu-central-1"].in_flight, 0)

    def test_missing_item_uses_defaults_or_fails(self):
        r, _ = make_router(None, default_home="eu-central-1",
                           default_targets={"eu-central-1": Target("eu-central-1", "chat-euc1")})
        self.assertEqual(r.invoke(b"{}").region, "eu-central-1")
        r, _ = make_router(None)
        with self.assertRaises(NoRouteError):
            r.invoke(b"{}")


class FakeCloudWatch:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, Namespace, MetricData):
        self.calls.append((Namespace, MetricData))


class OutlierTests(unittest.TestCase):
    """Error failover in the router: a Region failing clearly more than the others it shares traffic with
    loses most of its share to the other serving Regions, keeps a probe share, and gets it back as the
    window clears. Shed requests do not count; a Region without data counts as healthy."""

    def setUp(self):
        self.clock = Clock()
        self.script = {}
        self.r, self.clients = make_router(item({"eu-central-1": 1.0}), self.script, clock=self.clock, stale_seconds=3600,
                                           breaker_failures=1000, outlier_window_seconds=60, outlier_min_requests=10)

    def run_n(self, n):
        regions = []
        for _ in range(n):
            try:
                regions.append(self.r.invoke(b"{}").region)
            except Exception:  # noqa: BLE001
                regions.append("error")
        return regions

    def test_failing_home_sends_most_traffic_to_the_serving_region(self):
        # 100% home by weight; eu-south-2 is serving (warm) with weight 0. Home starts answering 500.
        self.script["eu-central-1"] = ClientError("ModelError", original_status=500)
        self.run_n(10)                                    # fills the window: 10 requests, 10 failures, all home
        calls = {r: len(c.calls) for r, c in self.clients.items()}
        self.assertEqual(calls.get("eu-central-1"), 10)
        regions = self.run_n(200)
        home, other = regions.count("error"), regions.count("eu-south-2")
        self.assertGreater(other, 170, regions[:20])      # ~95% moved to the serving Region
        self.assertGreater(home, 2)                       # a probe share keeps testing home
        self.assertEqual(self.r._health["eu-central-1"].shift, 0.05)
        # A cold Region (eu-north-1, not serving) never receives shifted traffic.
        self.assertNotIn("eu-north-1", self.clients)

    def test_share_grows_back_as_the_window_clears(self):
        self.script["eu-central-1"] = ClientError("ModelError", original_status=500)
        self.run_n(30)
        self.assertEqual(self.r._health["eu-central-1"].shift, 0.05)
        del self.script["eu-central-1"]                    # home healthy again
        self.clock.now += 61                               # the failing window has aged out
        self.run_n(40)
        self.assertEqual(self.r._health["eu-central-1"].shift, 0.1)   # one clear window: doubled
        for _ in range(5):
            self.clock.now += 61
            self.run_n(40)
        self.assertEqual(self.r._health["eu-central-1"].shift, 1.0)
        regions = self.run_n(50)
        self.assertEqual(set(regions), {"eu-central-1"})   # full share restored

    def test_shed_requests_do_not_make_an_outlier(self):
        self.script["eu-central-1"] = ClientError("ModelError", original_status=503)   # busy, retried elsewhere
        self.run_n(40)
        self.assertEqual(self.r._health["eu-central-1"].shift, 1.0)
        self.assertEqual(self.r._health["eu-central-1"].buckets, {})

    def test_everything_failing_is_not_an_outlier(self):
        # Both Regions return 500: no gap, so no shift (nothing better to move to).
        self.r, self.clients = make_router(item({"eu-central-1": 0.5, "eu-south-2": 0.5}), self.script, clock=self.clock,
                                           breaker_failures=1000, outlier_window_seconds=60, outlier_min_requests=10)
        self.script["eu-central-1"] = ClientError("ModelError", original_status=500)
        self.script["eu-south-2"] = ClientError("ModelError", original_status=500)
        self.run_n(60)
        self.assertEqual({h.shift for h in self.r._health.values()}, {1.0})

    def test_slow_answers_count_when_configured(self):
        self.r, self.clients = make_router(item({"eu-central-1": 1.0}), self.script, clock=self.clock,
                                           breaker_failures=1000, outlier_window_seconds=60, outlier_min_requests=10,
                                           outlier_slow_seconds=0.5)
        with patch.object(router_mod.time, "monotonic", side_effect=[i * 0.6 for i in range(0, 400, 1)]):
            self.run_n(12)                                 # every answer ~0.6 s: slow
        self.assertEqual(self.r._health["eu-central-1"].shift, 0.05)

    def test_retry_model_errors_opt_in(self):
        self.script["eu-central-1"] = ClientError("ModelError", original_status=500)
        with self.assertRaises(ClientError):
            self.r.invoke(b"{}")                            # default: a 5xx is not retried (the model may have run)
        r2, _ = make_router(item({"eu-central-1": 1.0}), self.script, clock=self.clock, retry_model_errors=True)
        res = r2.invoke(b"{}")
        self.assertEqual((res.region, res.retried), ("eu-south-2", True))
        self.script["eu-central-1"] = ClientError("ModelError", original_status=503)   # shed: retried regardless
        self.assertEqual(self.r.invoke(b"{}").region, "eu-south-2")

    def test_an_opened_circuit_brings_the_region_back_at_the_probe_share(self):
        # Default breaker: 3 consecutive failures open it. When it closes again the Region gets the probe
        # share, not its full weight, so a Region failing a third of the time does not flap.
        self.r, self.clients = make_router(item({"eu-central-1": 1.0}), self.script, clock=self.clock, stale_seconds=3600,
                                           breaker_failures=3, breaker_seconds=30, outlier_window_seconds=60, outlier_min_requests=10)
        self.script["eu-central-1"] = ClientError("ModelError", original_status=500)
        self.run_n(3)
        h = self.r._health["eu-central-1"]
        self.assertGreater(h.open_until, NOW)
        self.assertEqual(h.shift, 0.05)
        del self.script["eu-central-1"]
        self.clock.now += 31                                 # half-open: the probe succeeds, circuit closes
        regions = self.run_n(100)
        self.assertEqual(h.open_until, 0.0)
        self.assertGreater(regions.count("eu-south-2"), 85)   # back at ~5%, not 100%

    def test_every_region_shifted_moves_nothing(self):
        # Round 26 D: both circuits opened (both Regions failing) and both came back at the probe share; moving
        # each Region's "rest" to the other inverted the controller's weights. Nothing moves when nobody is healthy.
        self.r, self.clients = make_router(item({"eu-central-1": 0.05, "eu-south-2": 0.95}), self.script, clock=self.clock,
                                           stale_seconds=3600, breaker_failures=3, breaker_seconds=30, outlier_window_seconds=60)
        for reg in ("eu-central-1", "eu-south-2"):
            self.script[reg] = ClientError("ModelError", original_status=500)
        self.run_n(20)
        self.assertEqual({h.shift for h in self.r._health.values()}, {0.05})
        self.script.clear()
        self.clock.now += 31
        regions = self.run_n(400)
        self.assertGreater(regions.count("eu-south-2"), 340, regions.count("eu-south-2"))   # ~95%, as the controller said

    def test_disabled(self):
        r, _ = make_router(item({"eu-central-1": 1.0}), self.script, clock=self.clock, breaker_failures=1000,
                           outlier_window_seconds=0)
        self.script["eu-central-1"] = ClientError("ModelError", original_status=500)
        self.r = r
        self.assertEqual(set(self.run_n(30)), {"error"})


class RouterMetricsTests(unittest.TestCase):
    def test_latency_shed_retries_and_ttfb_are_published(self):
        cw = FakeCloudWatch()
        r, _ = make_router(item({"eu-central-1": 1.0}), metrics_namespace="XrOverflow/Router",
                           metrics_client=cw, metrics_interval=0,
                           script={"eu-central-1": ClientError("ThrottlingException")})
        r.invoke(b"{}")                       # shed in eu-central-1, retried and served by eu-south-2
        r2, _ = make_router(item({"eu-central-1": 1.0}), metrics_namespace="XrOverflow/Router",
                            metrics_client=cw, metrics_interval=0)
        _, chunks = r2.invoke_stream(b"{}")
        list(chunks)
        data = r.metrics.flush() + r2.metrics.flush()
        by = {(d["MetricName"], d["Dimensions"][1]["Value"]): d for d in data}
        self.assertEqual(by[("Shed", "eu-central-1")]["Value"], 1.0)
        self.assertEqual(by[("Retries", "eu-central-1")]["Value"], 1.0)
        self.assertEqual(sum(by[("RequestLatency", "eu-south-2")]["Counts"]), 1.0)
        self.assertIn(("TimeToFirstByte", "eu-central-1"), by)
        requests = sum(d["Value"] for d in data
                       if d["MetricName"] == "Requests" and d["Dimensions"][1]["Value"] == "eu-central-1")
        self.assertEqual(requests, 2.0)  # 1 shed (router r) + 1 stream (router r2)
        self.assertEqual({ns for ns, _ in cw.calls}, {"XrOverflow/Router"})
        self.assertEqual(r.metrics.flush(), [])  # counters reset after each flush

    def test_only_overload_counts_as_shed(self):
        for err, metric in ((ClientError("ThrottlingException"), "Shed"),
                            (ClientError("ModelError", original_status=503), "Shed"),
                            (ClientError("ServiceUnavailable"), "Shed"),
                            (ClientError("ModelNotReadyException"), "Errors"),
                            (EndpointConnectionError("down"), "Errors")):
            r, _ = make_router(item({"eu-central-1": 1.0}), metrics_namespace="N", metrics_client=FakeCloudWatch(),
                               metrics_interval=0, script={"eu-central-1": err})
            r.invoke(b"{}")
            names = {d["MetricName"] for d in r.metrics.flush() if d["Dimensions"][1]["Value"] == "eu-central-1"}
            self.assertIn(metric, names, repr(err))
            self.assertNotIn({"Shed": "Errors", "Errors": "Shed"}[metric], names, repr(err))

    def test_close_flushes_and_stops(self):
        cw = FakeCloudWatch()
        r, _ = make_router(item({"eu-central-1": 1.0}), metrics_namespace="N", metrics_client=cw,
                           metrics_interval=3600)
        r.invoke(b"{}")
        r.close()
        sent = [d["MetricName"] for _, data in cw.calls for d in data]
        self.assertIn("Requests", sent)
        self.assertTrue(r.metrics._stopped.is_set())

    def test_metrics_off_by_default(self):
        r, _ = make_router(item({"eu-central-1": 1.0}))
        self.assertIsNone(r.metrics)



class SessionArgument(unittest.TestCase):
    """Router(session=...): every AWS client comes from the caller's session (cross-account callers)."""

    def test_all_clients_come_from_the_session(self):
        class Table:
            def get_item(self, Key):
                return {"Item": item({"eu-central-1": 1.0})}

        class Session:
            def __init__(self):
                self.made = []

            def client(self, service, region_name=None, config=None):
                self.made.append((service, region_name))
                return FakeRuntime(region_name, {}) if service == "sagemaker-runtime" else object()

            def resource(self, service, region_name=None, config=None):
                self.made.append((service, region_name))
                return type("R", (), {"Table": lambda _self, name: Table()})()

        s = Session()
        r = Router("chat-eu", "xr-overflow-state", "eu-central-1", session=s,
                   metrics_namespace="XrOverflow/Router", metrics_interval=0)
        self.assertEqual(r.invoke(b"{}").region, "eu-central-1")
        self.assertEqual(s.made, [("dynamodb", "eu-central-1"), ("cloudwatch", "eu-central-1"),
                                  ("sagemaker-runtime", "eu-central-1")])

class SdkRetries(unittest.TestCase):
    def test_pool_holds_max_in_flight(self):
        try:
            from botocore.config import Config  # noqa: F401
        except ImportError:  # not installed, or another test module put a stub in sys.modules
            self.skipTest("botocore not installed")
        from xr_overflow.router import _runtime_config
        if _runtime_config() is None:
            self.skipTest("botocore.config stubbed by another test module")
        self.assertEqual(_runtime_config(None).max_pool_connections, 64)
        self.assertEqual(_runtime_config(200).max_pool_connections, 200)

    def test_the_sdk_makes_one_attempt_the_router_does_the_retry(self):
        # botocore's retries.max_attempts counts retries: 1 meant two attempts to the same Region (round 14).
        from xr_overflow.router import _SDK_RETRIES
        self.assertEqual(_SDK_RETRIES.get("total_max_attempts"), 1)
        self.assertNotIn("max_attempts", _SDK_RETRIES)

if __name__ == "__main__":
    unittest.main()
