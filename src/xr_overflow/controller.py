# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
r"""Spill state machine for one workload. Pure: no AWS calls, no clock, no I/O.

    CLOSED --home stalled--> HUNTING --a fallback serves--> SPILLING --home healthy--> DRAINING --> CLOSED
       \______warm fallback already serving________________/^                              |
                                                            \_____home stalls again________/

`step()` takes the previous state and fresh observations and returns the new state plus
the actions to apply. The state is a plain dict so it can be stored as JSON.

Fallback kinds:
  warm       min >= 1, always serving, never touched; joins a spill as soon as it is needed
  cold       inference component at 0 copies; hunting raises min to 1, release sets it back
  on_demand  does not exist until hunted; hunting creates it, release deletes it

With a saturation signal and max_overflow_regions > 1, a spill can use several Regions: the
first one (`overflow`) plus `extras`. When total demand still exceeds pre-warm level, the
controller independently (a) adds one instance to the newest on-demand overflow it scales itself
(`growing`) and (b) adds one more Region: a serving warm fallback joins at once, otherwise it
hunts a cold or on-demand one. Extra capacity is removed newest first.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .config import Workload

CLOSED, HUNTING, SPILLING, DRAINING = "CLOSED", "HUNTING", "SPILLING", "DRAINING"

INITIAL_STATE: Mapping[str, Any] = {
    "phase": CLOSED,
    "stall_since": None,
    "hunting": [],
    "hunt_since": None,
    "tried": [],
    "overflow": None,
    "ramp_idx": 0,
    "spill_since": None,
    "clean": 0,
    "drain_since": None,
    "weights": None,
    "serving": [],
    "deleting": [],
    "releasing": [],
    "share": 0.0,
    "extras": [],        # more overflow Regions, in the order they joined
    "growing": {},       # region -> {"target": instances, "since": t}
    "grow_blocked": {},  # region -> t until which growth is not retried
    "retiring": {},      # region -> t when its weight went to 0; released after drain_minutes
    "shrink_clean": 0,
    "reason": "initial",
}


@dataclass(frozen=True)
class RegionObs:
    """What the controller knows about one Region's endpoint in this poll."""
    ok: bool = True               # False when the describe calls failed
    in_service: bool = True       # endpoint/IC status is InService or Updating
    desired: int = 0
    current: int = 0
    ice_failure: bool = False     # recent failed scaling activity for lack of capacity
    quota_failure: bool = False   # recent failed scaling activity because a service quota was reached
    version_ok: bool = True       # carries the workload's model_version tag
    exists: bool = True           # the endpoint (and inference component) exists
    creating: bool = False        # status Creating: not serving yet, but not down either
    failed: bool = False          # on_demand: endpoint status Failed
    deleting: bool = False        # on_demand: endpoint status Deleting
    updating: bool = False        # on_demand: endpoint status Updating (e.g. an instance-count change)
    failure_reason: str | None = None  # on_demand: the endpoint's FailureReason (stays set after recovery)
    managed: bool = True          # on_demand: carries the controller's xr:managed-by tag
    metric_breach: bool = False   # home only: the configured trigger metric is breached
    unhealthy: bool = False       # home only: [workloads.health] says the home is up but failing
    health_detail: str | None = None  # home only: what the health metrics said, for the reason line
    instance_type: str | None = None
    # Instance Pool endpoints: (instance type, running instances) per pool, for per-type capacity.
    instance_mix: tuple[tuple[str, int], ...] = ()
    # EKS and HyperPod: (capacity type, running copies): on-demand, spot, reserved (Karpenter's label).
    capacity_mix: tuple[tuple[str, int], ...] = ()
    # Reserved capacity the Region draws on: (instances in use, total) of the configured EC2 capacity
    # reservation (EKS) or ML capacity reservation (SageMaker endpoint); None when none is configured.
    reservation: tuple[int, int] | None = None
    concurrency: float | None = None  # concurrent requests per copy (or per instance), window average

    @property
    def serving(self) -> bool:
        return (self.ok and self.exists and self.in_service and self.current >= 1
                and self.version_ok and not self.failed)


@dataclass(frozen=True)
class SetMinCapacity:
    region: str
    min: int
    reason: str


@dataclass(frozen=True)
class CreateEndpoint:
    region: str
    reason: str


@dataclass(frozen=True)
class DeleteEndpoint:
    region: str
    reason: str


@dataclass(frozen=True)
class SetInstanceCount:
    """Change the instance count of an on-demand overflow endpoint the controller scales itself."""
    region: str
    count: int
    reason: str


@dataclass(frozen=True)
class ConfigureScaling:
    """Register autoscaling on an on-demand endpoint once it serves spilled traffic."""
    region: str


@dataclass(frozen=True)
class Metric:
    name: str
    value: float


Action = SetMinCapacity | CreateEndpoint | DeleteEndpoint | ConfigureScaling | SetInstanceCount | Metric


def step(w: Workload, state: Mapping[str, Any] | None, obs: Mapping[str, RegionObs],
         now: float, budget: int | None = None) -> tuple[dict[str, Any], list[Action]]:
    """One poll for one workload. `budget` is how many more instances (or copies) the controller may
    add this poll across the account ([limits] max_total_instances); None = no cap. Creating an
    on-demand endpoint, pre-warming a cold fallback and growing an overflow each use one."""
    s: dict[str, Any] = {**INITIAL_STATE, **(state or {})}
    # The config may have changed since the state was saved: forget Regions it no longer has.
    known = set(w.endpoints)
    for key in ("hunting", "tried", "deleting", "releasing", "extras"):
        s[key] = [r for r in (s.get(key) or []) if r in known]
    for key in ("growing", "grow_blocked", "retiring"):
        s[key] = {r: v for r, v in (s.get(key) or {}).items() if r in known}
    if s["overflow"] not in known:
        if s["extras"]:
            # The overflow Region left the config while others served: promote the first extra.
            s["overflow"] = s["extras"].pop(0)
        else:
            s.update(overflow=None, extras=[], growing={}, retiring={},
                     phase=CLOSED if s["phase"] in (SPILLING, DRAINING) else s["phase"])
    if s["phase"] == HUNTING and not s["hunting"]:
        s["phase"] = CLOSED
    # The ramp may have been shortened since the index was saved.
    s["ramp_idx"] = max(0, min(int(s.get("ramp_idx") or 0), len(w.settings["ramp"]) - 1))
    # Regions whose pre-warm/create call failed in the previous poll (set by the handler).
    action_errors = set(s.pop("action_errors", None) or [])
    s["_error_reasons"] = s.pop("action_error_reasons", None) or {}  # read by _manage_extra_capacity
    cfg = w.settings
    acts: list[Action] = []
    home = obs[w.home]

    # Home down: it served before and now has no running capacity (failed hardware, deleted, or
    # stuck at zero), or it cannot be observed for unobservable_minutes when that option is on.
    if home.ok and home.serving:
        s["home_served"] = True
    frozen = False
    if home.ok:
        s["unobserved_since"] = None
        down_now = bool(s.get("home_served")) and not home.serving and not home.creating
    else:
        if s.get("unobserved_since") is None:
            s["unobserved_since"] = now
        limit = cfg["unobservable_minutes"]
        frozen = not limit or now - s["unobserved_since"] < limit * 60
        # Without a reliable view of home, decide nothing: no new hunt, spill, close or growth. The
        # housekeeping below still runs (deletes and releases are retried, leftovers are collected).
        down_now = (not frozen) and bool(s.get("home_served"))  # a home that served, then went dark
    if not down_now:
        s["down_since"] = None
    elif s.get("down_since") is None:
        s["down_since"] = now
    home_down = down_now and now - s["down_since"] >= cfg["down_minutes"] * 60
    s["home_down"] = home_down

    # Only an endpoint that is serving can be "stalled": an inference component that is still
    # being created also shows desired > current (false trigger seen in the sandbox).
    capacity_error = home.ok and (home.ice_failure or home.quota_failure)
    # Unhealthy: up but failing ([workloads.health]); the window in the metric read is the damping.
    home_unhealthy = home.ok and home.in_service and home.unhealthy
    s["home_unhealthy"] = home_unhealthy
    home_stalled = down_now or (home.in_service and (
        home.desired > home.current or capacity_error or home.metric_breach or home_unhealthy))

    # Saturation (optional): total demand measured against home capacity. Demand counts the
    # overflow's load too, so moving traffic away does not make home look idle.
    util = _home_utilization(w, s, obs)
    s["utilization"] = None if util is None else round(util, 3)
    sat = w.saturation
    pressure = sat is not None and util is not None and util >= sat.prewarm_at
    relief = sat is None or util is None or util < sat.close_at
    if pressure:
        home_stalled = True

    if not home_stalled:
        s["stall_since"] = None
    elif s["stall_since"] is None:
        s["stall_since"] = now
    # Capacity and quota errors are final answers: no need to wait stall_minutes. Saturation is
    # already averaged over window_seconds, and pre-warming early is its purpose.
    triggered = capacity_error or home_down or pressure or home_unhealthy or (
        s["stall_since"] is not None and now - s["stall_since"] >= cfg["stall_minutes"] * 60)
    # With saturation, a hunt or spill only ends once demand fits home with room to spare.
    settled = not home_stalled and relief

    def kind(region: str) -> str:
        ep = w.endpoints[region]
        return "on_demand" if ep.on_demand else "warm" if ep.warm else "cold"

    def release(region: str, reason: str) -> None:
        k = kind(region)
        if k == "cold":
            acts.append(SetMinCapacity(region, w.endpoints[region].min, reason))
            if region not in s["releasing"]:
                s["releasing"].append(region)
        elif k == "on_demand" and region not in s["deleting"]:
            s["deleting"].append(region)
            acts.append(DeleteEndpoint(region, reason))

    room = [float("inf") if budget is None else budget]

    def take() -> bool:
        """Use one unit of the account-wide instance budget; False (and a metric) if none is left."""
        if room[0] < 1:
            acts.append(Metric("instance_cap_reached", 1))
            return False
        room[0] -= 1
        return True

    def prewarm(region: str) -> None:
        if kind(region) == "cold":
            acts.append(SetMinCapacity(region, 1, "pre-warm for spill"))
        elif not obs[region].exists:
            acts.append(CreateEndpoint(region, "create for spill"))
        # An on-demand endpoint that already exists (e.g. still Creating) is reused as is.

    def open_spill(region: str, reason: str) -> None:
        for r in s["hunting"]:
            if r != region:
                release(r, f"hunt won by {region}")
        if kind(region) == "on_demand" and w.blueprint and w.blueprint.scaling_metric:
            acts.append(ConfigureScaling(region))  # autoscaling; otherwise the controller grows it
        s.update(phase=SPILLING, overflow=region, ramp_idx=0, spill_since=now, clean=0, share=0.0,
                 hunting=[], hunt_since=None, tried=[], reason=reason)

    def hunt_failed(region: str) -> bool:
        o = obs[region]
        return region in action_errors or (o.ok and (o.failed or o.ice_failure or o.quota_failure))

    def usable_candidate(r: str) -> bool:
        o = obs[r]
        if kind(r) == "warm" or not o.ok or not o.version_ok or hunt_failed(r):
            return False
        if r in s["deleting"]:
            # Reclaim an on-demand endpoint whose delete is still pending (for example it is
            # still Creating after an earlier hunt stood down) instead of waiting to recreate it.
            return kind(r) == "on_demand" and o.exists and o.managed and not o.deleting
        # Never adopt an endpoint with the on-demand name that the controller did not create.
        return not (kind(r) == "on_demand" and o.exists and not o.managed)

    def released_this_poll() -> set[str]:
        return {a.region for a in acts if isinstance(a, (DeleteEndpoint, SetMinCapacity))
                and not (isinstance(a, SetMinCapacity) and a.min >= 1)}

    def start_hunt() -> None:
        def candidates() -> list[str]:
            # A Region released in this same poll is not hunted again until the next poll: its
            # delete or scale-to-zero is already in the action list.
            skip = released_this_poll()
            return [r for r in w.fallbacks if r not in s["tried"] and r not in skip and usable_candidate(r)]
        cands = candidates()
        if not cands and s["tried"]:
            s["tried"] = []  # every candidate was tried once; start another round
            cands = candidates()
        cands = cands[: cfg["hunt_parallelism"]]
        if not cands:
            acts.append(Metric("no_fallback_candidates", 1))
            s.update(phase=CLOSED, hunting=[], hunt_since=None, reason="stalled, no candidates")
            return
        started = []
        for r in cands:
            if r in s["deleting"]:
                s["deleting"].remove(r)  # reclaimed: stop deleting it, it is hunting again
                acts.append(Metric("reclaimed_endpoint", 1))
            elif obs[r].exists and kind(r) == "on_demand":
                pass  # already exists (e.g. still Creating): reused, adds nothing
            elif not take():
                continue
            else:
                prewarm(r)
            started.append(r)
        if not started:
            s.update(phase=CLOSED, hunting=[], hunt_since=None, reason="stalled, instance cap reached")
            return
        s.update(phase=HUNTING, hunting=started, hunt_since=now, tried=s["tried"] + started, clean=0,
                 reason=f"hunting {','.join(started)}")

    def ready_fallbacks() -> list[str]:
        return [r for r in w.fallbacks
                if (kind(r) == "warm" or r in s["hunting"]) and obs[r].serving]

    # A released cold component can keep scaling out: lowering MinCapacity does not cancel
    # copies a pre-warm already requested (sandbox finding). Release again until desired is back.
    for r in list(s["releasing"]):
        o = obs[r]
        if r in s["hunting"] or r == s["overflow"] or r in s["extras"]:
            s["releasing"].remove(r)
        elif o.ok and o.desired <= w.endpoints[r].min:
            s["releasing"].remove(r)
        elif o.ok:
            acts.append(SetMinCapacity(r, w.endpoints[r].min, "retry release"))

    def housekeeping() -> None:
        # Deletions are retried every poll until the endpoint is gone (DeleteEndpoint can fail
        # while an endpoint is still Creating, and a poll can fail half-way). Deletes issued this
        # poll are not repeated.
        issued = {a.region for a in acts if isinstance(a, DeleteEndpoint)}
        for r in list(s["deleting"]):
            o = obs[r]
            if o.ok and not o.exists:
                s["deleting"].remove(r)
            elif o.ok and not o.deleting and r not in issued:
                acts.append(DeleteEndpoint(r, "retry delete"))
        # Garbage-collect on-demand endpoints the controller created but is not using (for example
        # left over after a crash). Only endpoints carrying the controller's tags are touched.
        in_use = (set(s["hunting"]) | set(s["extras"]) | set(s["retiring"])
                  | ({s["overflow"]} if s["overflow"] else set()))
        for r in w.fallbacks:
            o = obs[r]
            if (kind(r) == "on_demand" and o.ok and o.exists and o.managed and not o.deleting
                    and r not in in_use and r not in s["deleting"]):
                release(r, "not in use")

    if frozen:
        housekeeping()
        if s["weights"] is None:
            s["weights"] = _weights(w, s, cfg)  # first poll ever: publish 100% home
        s["serving"] = s.get("serving") or [w.home]
        s.pop("_error_reasons", None)
        return s, acts + [Metric("home_observe_error", 1)]

    phase = s["phase"]

    if phase == CLOSED and triggered:
        ready = ready_fallbacks()
        open_spill(ready[0], "home down, warm fallback serving" if home_down else
                   f"home unhealthy ({home.health_detail}), warm fallback serving" if home_unhealthy else "warm fallback serving") \
            if ready else start_hunt()

    elif phase == HUNTING:
        ready = ready_fallbacks()
        if ready:
            open_spill(ready[0], f"home down, {ready[0]} serving" if home_down else
                       f"home unhealthy ({home.health_detail}), {ready[0]} serving" if home_unhealthy else f"{ready[0]} serving")
        elif settled and _count_clean(s) >= (cfg["clean_windows"] if sat else 1):
            # With saturation, one quiet reading is not enough to give up a hunt: a gap in the
            # metric (sandbox S10: the load generator stalled for 2 min) would cancel it.
            for r in s["hunting"]:
                release(r, "home recovered during hunt")
            s.update(phase=CLOSED, hunting=[], hunt_since=None, tried=[], reason="home recovered")
        else:
            if not settled:
                s["clean"] = 0
            failed = [r for r in s["hunting"] if hunt_failed(r)]
            for r in failed:  # give up on this Region now instead of waiting for the timeout
                release(r, "hunt failed")
                acts.append(Metric("hunt_region_failed", 1))
            s["hunting"] = [r for r in s["hunting"] if r not in failed]
            if not s["hunting"]:
                start_hunt()
            elif now - s["hunt_since"] >= cfg["hunt_timeout_minutes"] * 60:
                for r in s["hunting"]:
                    release(r, "hunt timeout")
                acts.append(Metric("hunt_timeout", 1))
                s["hunting"] = []
                start_hunt()

    elif phase == SPILLING:
        ov = obs[s["overflow"]]
        # Lost: observed, not serving, and nothing on its way. An unobservable overflow is unknown, not
        # lost; one whose copies are being replaced (EKS: a pod evicted by Karpenter drift or a Spot
        # reclaim comes back on a new node in minutes) is creating, not lost (round 24: the first drift
        # eviction closed the spill and deleted the overflow). A capacity failure clears `creating`.
        lost = ov.ok and not ov.serving and not ov.creating
        if lost and s["extras"]:
            # The first overflow lost its capacity, but another Region serves: promote it.
            release(s["overflow"], "overflow lost capacity")
            s["growing"].pop(s["overflow"], None)
            s.update(overflow=s["extras"].pop(0), reason="overflow lost capacity, next Region promoted")
            ov = obs[s["overflow"]]
            lost = ov.ok and not ov.serving and not ov.creating
        if not ov.ok:
            acts.append(Metric("overflow_observe_error", 1))
        if lost:
            # Overflow lost its capacity: stop sending to it and look again next poll.
            release(s["overflow"], "overflow lost capacity")
            for r in s["hunting"]:
                release(r, "spill closed")
            s.update(phase=CLOSED, tried=[s["overflow"]], overflow=None, hunting=[], hunt_since=None,
                     growing={}, reason="overflow lost capacity")
        elif not settled:
            s["clean"] = 0
            s["ramp_idx"] = min(s["ramp_idx"] + 1, len(cfg["ramp"]) - 1)
            if home_unhealthy and not s["reason"].startswith("home unhealthy"):
                s["reason"] = f"home unhealthy ({home.health_detail}), {s['overflow']} serving"
        else:
            s["clean"] += 1
            if s["reason"].startswith("home down") or s["reason"].startswith("home unhealthy"):
                s["reason"] = f"home back, {s['overflow']} serving"
            # Without a saturation signal, home looks healthier once traffic spills and may close
            # too early; cooldown + clean_windows damp that. With one, "settled" already means the
            # total demand fits home below close_at.
            if s["clean"] >= cfg["clean_windows"] and now - s["spill_since"] >= cfg["cooldown_minutes"] * 60:
                s.update(phase=DRAINING, drain_since=now, reason="home healthy, draining overflow")

        if sat is not None and s["phase"] == SPILLING:
            _manage_extra_capacity(w, s, obs, now, acts, release, prewarm, usable_candidate, hunt_failed,
                                   action_errors, settled, take)

    elif phase == DRAINING:
        ov = obs[s["overflow"]]
        if triggered and (ov.serving or not ov.ok):
            s.update(phase=SPILLING, ramp_idx=0, spill_since=now, clean=0, drain_since=None, share=0.0,
                     reason="home down again" if home_down else "home unhealthy again" if home_unhealthy else "home stalled again")
        elif triggered:
            # Home stalled again but the overflow is gone: do not wait for the drain to end.
            for r in [s["overflow"], *s["extras"], *s["retiring"], *s["hunting"]]:
                release(r, "spill closed")
            s.update(phase=CLOSED, overflow=None, extras=[], retiring={}, growing={}, hunting=[],
                     hunt_since=None, drain_since=None, tried=[], reason="overflow lost during drain")
            start_hunt()
        elif now - s["drain_since"] >= cfg["drain_minutes"] * 60:
            for r in [s["overflow"], *s["extras"], *s["retiring"], *s["hunting"]]:
                release(r, "spill closed")
            s.update(phase=CLOSED, overflow=None, extras=[], retiring={}, growing={}, hunting=[], hunt_since=None,
                     drain_since=None, tried=[], reason="spill closed")

    for r, since in list(s["retiring"].items()):
        if now - since >= cfg["drain_minutes"] * 60:
            del s["retiring"][r]
            release(r, "extra overflow no longer needed")

    housekeeping()  # after the phase logic so a hunt can reclaim an endpoint first

    if sat is not None and s["phase"] == SPILLING:
        s["share"] = _saturation_share(w, s, obs, home_down)
    s["weights"] = _weights(w, s, cfg)
    # Regions with running, version-matched capacity: routers may use them for retries and
    # admission spill even at weight 0 (e.g. warm fallbacks), but never cold Regions.
    # An unobservable Region (describe failed) is unknown, not gone: keep it in serving if it was.
    last_serving = set(s.get("serving") or [])
    s["serving"] = [r for r in w.endpoints if r not in s["deleting"]
                    and (obs[r].serving or (not obs[r].ok and r in last_serving))]
    # Everything not sent home, across every overflow Region (not only the first one).
    share = round(1 - s["weights"].get(w.home, 1.0), 4)
    acts += [Metric("spill_open", 1 if s["phase"] in (SPILLING, DRAINING) else 0),
             Metric("overflow_share", share),
             Metric("hunting_regions", len(s["hunting"])),
             Metric("home_metric_breach", 1 if home.metric_breach else 0),
             Metric("home_down", 1 if home_down else 0),
             Metric("home_unhealthy", 1 if home_unhealthy else 0),
             Metric("home_quota_failure", 1 if home.quota_failure else 0),
             Metric("overflow_regions", (1 if s["overflow"] else 0) + len(s["extras"])),
             Metric("growing_regions", len(s["growing"]))]
    s.pop("_error_reasons", None)
    if util is not None:
        acts.append(Metric("home_utilization", round(util, 3)))
    if w.saturation is not None:
        # Absolute numbers behind the ratios, for the dashboard's demand-vs-capacity chart.
        regions = _overflow_regions(s) + list(s.get("retiring") or {})
        demands = [d for r in [w.home, *regions] if (d := _demand(obs[r])) is not None]
        cap_home = _capacity(w.saturation, home) if home.ok else 0.0
        cap_total = cap_home + sum(_capacity(w.saturation, obs[r]) for r in _overflow_regions(s) if obs[r].serving)
        if demands:
            acts.append(Metric("demand", round(sum(demands), 2)))
        acts += [Metric("capacity_home", round(cap_home, 1)), Metric("capacity_total", round(cap_total, 1))]
    return s, acts


def _count_clean(s: dict[str, Any]) -> int:
    s["clean"] = int(s.get("clean") or 0) + 1
    return s["clean"]


def _demand(o: RegionObs) -> float | None:
    """Concurrent requests on one Region's endpoint: per-copy concurrency x copies."""
    if not o.ok or o.concurrency is None:
        return None
    return o.concurrency * max(o.current, 0)


def _capacity(sat, o: RegionObs) -> float:
    """Concurrent requests a Region's running copies serve well, by instance type."""
    if o.instance_mix:
        return sum(n * sat.capacity_of(t) for t, n in o.instance_mix)
    return max(o.current, 0) * sat.capacity_of(o.instance_type)


def _home_utilization(w: Workload, s: Mapping[str, Any], obs: Mapping[str, RegionObs]) -> float | None:
    """Total demand (home + current overflow) over home capacity. None without the signal."""
    sat = w.saturation
    if sat is None:
        return None
    home = obs[w.home]
    demand = _demand(home)
    capacity = _capacity(sat, home)
    if demand is None or capacity <= 0:
        return None  # no data, or no home capacity (handled by the home-down signal)
    for r in _overflow_regions(s) + list(s.get("retiring") or {}):
        if _demand(obs[r]) is not None:
            demand += _demand(obs[r])
    return demand / capacity


def _saturation_share(w: Workload, s: Mapping[str, Any], obs: Mapping[str, RegionObs], home_down: bool) -> float:
    """Overflow share = the part of demand home cannot carry at spill_at, limited per poll.

    When demand is more than home and overflow together carry at spill_at, that rule would keep home
    at spill_at and overload the overflow (seen in the sandbox: home 26% at 5.4 s, a one-instance
    overflow 74% at 16.9 s). The share is then the overflow's part of the capacity instead, so every
    Region runs at the same utilization. Both rules give the same share at the switch point.
    """
    sat, prev = w.saturation, float(s.get("share") or 0.0)
    if home_down:
        return 1.0
    if s.get("home_unhealthy"):
        return round(1.0 - w.health.probe_share, 4)  # the probe share keeps the health metrics fed
    util = s.get("utilization")
    if util is None:
        return prev  # no fresh data: keep the current split
    target = 0.0 if util <= sat.spill_at else 1 - sat.spill_at / util
    home_cap = _capacity(sat, obs[w.home]) if obs[w.home].ok else 0.0
    over_cap = sum(_capacity(sat, obs[r]) for r in _overflow_regions(s) if obs[r].serving)
    if home_cap > 0 and over_cap > 0:
        target = min(target, over_cap / (home_cap + over_cap))
    target = min(target, sat.max_share)
    step = max(-sat.max_step, min(sat.max_step, target - prev))
    return round(max(0.0, prev + step), 4)


def _weights(w: Workload, s: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, float]:
    weights = {r: 0.0 for r in w.endpoints}
    if s["phase"] == SPILLING:
        if s.get("home_down"):
            share = 1.0  # a home that is down gets nothing
        elif s.get("home_unhealthy") and w.health is not None:
            share = round(1.0 - w.health.probe_share, 4)  # up but failing: the probe share shows recovery
        elif w.saturation is not None:
            share = float(s.get("share") or 0.0)  # follows demand vs home capacity
            if s.get("utilization") is None and share == 0.0:
                # The saturation signal is missing (metrics not scraped yet, CloudWatch unreachable), yet the
                # spill opened because home cannot add capacity: move traffic in the fixed steps a workload
                # without a saturation signal uses, rather than nothing at all (round 17).
                share = float(cfg["ramp"][s["ramp_idx"]])
        else:
            share = float(cfg["ramp"][s["ramp_idx"]])  # fixed steps
        weights[w.home] = round(1 - share, 4)
        regions = _overflow_regions(s)
        # Split the overflow share by capacity (running instances x per-type capacity), or by
        # running instances when no capacity is known.
        caps = s.get("capacities") or {}
        copies = {r: float(caps.get(r) or 0) or max(1, int((s.get("copies") or {}).get(r, 1))) for r in regions}
        total = sum(copies.values())
        for r in regions:
            weights[r] = round(share * copies[r] / total, 4)
    else:
        weights[w.home] = 1.0
    return weights


def managed_units(w: Workload, obs: Mapping[str, RegionObs]) -> int:
    """Instances (on-demand endpoints) or copies (cold fallbacks) the controller has running or
    requested for this workload. Home and warm endpoints are not counted. An endpoint that cannot be
    observed counts as its maximum, so an API outage can only make the cap stricter."""
    total = 0
    for r, ep in w.endpoints.items():
        if r == w.home or ep.warm:
            continue
        o = obs.get(r)
        if o is None or not o.ok:
            total += ((w.eks_blueprint.max_replicas if ep.kind == "eks" and w.eks_blueprint else
                       w.blueprint.max_instances if w.blueprint else 1) if ep.on_demand else 1)
        elif o.exists:
            total += max(o.current, o.desired, 0)
    return total


def added_units(actions: Iterable[Action], obs: Mapping[str, RegionObs]) -> int:
    """How many instances or copies these actions add (the part of the budget a step used)."""
    n = 0
    for a in actions:
        if isinstance(a, CreateEndpoint) or (isinstance(a, SetMinCapacity) and a.min >= 1):
            n += 1
        elif isinstance(a, SetInstanceCount) and a.count > max(obs[a.region].current, obs[a.region].desired):
            n += a.count - max(obs[a.region].current, obs[a.region].desired)
    return n


def _overflow_regions(s: Mapping[str, Any]) -> list[str]:
    return ([s["overflow"]] if s.get("overflow") else []) + list(s.get("extras") or [])


def _grow_limit(w: Workload, region: str) -> int:
    """How many copies the controller may give an on-demand endpoint it created: 0 when it must not change
    the count (not on-demand, or autoscaled). EKS Deployments grow by replica (eks_blueprint.max_replicas),
    SageMaker endpoints by instance (blueprint.max_instances)."""
    ep = w.endpoints[region]
    if not ep.on_demand:
        return 0
    if ep.kind == "eks":
        return w.eks_blueprint.max_replicas if w.eks_blueprint is not None else 0
    return w.blueprint.max_instances if w.blueprint is not None and not w.blueprint.scaling_metric else 0


def _manage_extra_capacity(w, s, obs, now, acts, release, prewarm, usable_candidate, hunt_failed,
                           action_errors, settled, take=lambda: True) -> None:
    """With saturation: grow overflow endpoints, hunt more Regions, and remove what is not needed."""
    cfg, sat = w.settings, w.saturation
    home = obs[w.home]

    # Extra Regions that lost their capacity leave the spill; a hunted Region that serves joins.
    for r in [r for r in s["extras"] if obs[r].ok and not obs[r].serving]:
        s["extras"].remove(r)
        s["growing"].pop(r, None)
        release(r, "extra overflow lost capacity")
    if s["hunting"]:
        ready = [r for r in s["hunting"] if obs[r].serving]
        if ready:
            s["extras"].append(ready[0])
            for r in s["hunting"]:
                if r != ready[0]:
                    release(r, f"extra hunt won by {ready[0]}")
            s.update(hunting=[], hunt_since=None)
            acts.append(Metric("extra_region_added", 1))

    regions = _overflow_regions(s)
    # Keep the last known copies and capacity of a Region that cannot be observed this poll, so an
    # API error does not shrink its share to a one-copy default.
    prev_copies, prev_caps = s.get("copies") or {}, s.get("capacities") or {}
    s["copies"] = {r: (obs[r].current if obs[r].ok else prev_copies.get(r, 1)) for r in regions}
    s["capacities"] = {r: (_capacity(sat, obs[r]) if obs[r].ok else prev_caps.get(r, 0)) for r in regions}
    demand = sum(d for r in [w.home, *regions, *s["retiring"]] if (d := _demand(obs[r])) is not None)
    have = _capacity(sat, home) + sum(_capacity(sat, obs[r]) for r in regions if obs[r].serving)
    total_util = demand / have if have else None
    s["total_utilization"] = None if total_util is None else round(total_util, 3)
    need_more = total_util is not None and total_util >= sat.prewarm_at
    s["reason"] = f"{', '.join(regions)} serving" if not s["reason"].startswith("home") else s["reason"]

    # Growth in progress: done, failed, or timed out. A failed or timed-out Region is not grown
    # again for hunt_timeout_minutes; the hunt for another Region goes on independently.
    # SageMaker sets the endpoint Updating as soon as it accepts an increase. When it is serving and
    # no longer Updating with fewer instances than the target, the increase is over without success.
    # Sandbox findings: an instance that cannot start is rolled back (desired back to the old count);
    # insufficient capacity leaves desired at the target, with a FailureReason saying SageMaker keeps
    # trying. Neither sets the endpoint to Failed. FailureReason alone is no signal: it stays set.
    for r, g in list(s["growing"].items()):
        o = obs[r]
        # EKS has no Updating state: a replica on its way is desired > current (a Pending or starting pod),
        # so a growth is over only when the provider has stopped asking for more (round 23: a Deployment
        # that reached 2/2 a few minutes later had been written off as "ended below target" after 30 s
        # and growth blocked for hunt_timeout_minutes).
        settled_count = o.desired <= o.current if w.endpoints[r].kind == "eks" else True
        ended = o.ok and o.in_service and not o.updating and settled_count and now - g["since"] >= 30
        if o.ok and o.current >= g["target"]:
            del s["growing"][r]
            acts.append(Metric("grow_succeeded", 1))
        elif r in action_errors or ended or (o.ok and (o.failed or o.ice_failure or o.quota_failure)) \
                or now - g["since"] >= cfg["grow_timeout_minutes"] * 60 or r not in regions:
            s["last_grow_failure"] = {"region": r, "t": now, "reason": (
                f"request refused: {s['_error_reasons'][r]}" if r in s.get("_error_reasons", {}) else
                "request refused" if r in action_errors else
                (o.failure_reason or "ended below target") if ended else
                "timeout" if now - g["since"] >= cfg["grow_timeout_minutes"] * 60 else "overflow lost")[:300]}
            del s["growing"][r]
            s["grow_blocked"][r] = now + cfg["hunt_timeout_minutes"] * 60
            acts.append(Metric("grow_failed", 1))
    s["grow_blocked"] = {r: t for r, t in s["grow_blocked"].items() if t > now}

    # A hunt for one more Region while spilling: stand down, fail, or time out.
    if s["hunting"]:
        if not need_more and settled:
            for r in s["hunting"]:
                release(r, "extra capacity no longer needed")
            s.update(hunting=[], hunt_since=None)
        else:
            failed = [r for r in s["hunting"] if hunt_failed(r)]
            for r in failed:
                release(r, "extra hunt failed")
                s["grow_blocked"][r] = now + cfg["hunt_timeout_minutes"] * 60  # not hunted again soon
            s["hunting"] = [r for r in s["hunting"] if r not in failed]
            if s["hunting"] and now - s["hunt_since"] >= cfg["hunt_timeout_minutes"] * 60:
                for r in s["hunting"]:
                    release(r, "extra hunt timeout")
                    s["grow_blocked"][r] = now + cfg["hunt_timeout_minutes"] * 60
                acts.append(Metric("hunt_timeout", 1))
                s["hunting"] = []
            if not s["hunting"]:
                s["hunt_since"] = None

    def growable(r: str) -> bool:
        o = obs[r]
        return o.serving and o.desired <= o.current < _grow_limit(w, r) and r not in s["grow_blocked"]

    if need_more:
        s["shrink_clean"] = 0
        # (a) grow the newest overflow that can still grow
        if not s["growing"]:
            for r in reversed(_overflow_regions(s)):
                if growable(r):
                    if not take():
                        break
                    s["growing"][r] = {"target": obs[r].current + 1, "since": now}
                    acts.append(SetInstanceCount(r, obs[r].current + 1, "demand above overflow capacity"))
                    break
        # (b) independently, add one more Region. A warm fallback that already serves joins at once:
        #     nothing to create or pay for, and the controller never scales it. Otherwise hunt a cold
        #     or on-demand one.
        if not s["hunting"] and len(_overflow_regions(s)) < cfg["max_overflow_regions"]:
            in_use = set(_overflow_regions(s)) | set(s["retiring"])
            warm = [r for r in w.fallbacks if r not in in_use and w.endpoints[r].warm
                    and obs[r].ok and obs[r].serving and obs[r].version_ok]
            if warm:
                r = warm[0]
                s["extras"].append(r)
                s["copies"][r], s["capacities"][r] = obs[r].current, _capacity(sat, obs[r])
                acts.append(Metric("extra_region_added", 1))
                return
            # Regions that failed or timed out recently (grow_blocked) and Regions released in this
            # poll are skipped, so the extra hunt rotates instead of looping on one Region.
            released = {a.region for a in acts if isinstance(a, DeleteEndpoint)
                        or (isinstance(a, SetMinCapacity) and a.min < 1)}
            cands = [r for r in w.fallbacks if r not in in_use and r not in s["grow_blocked"]
                     and r not in released and usable_candidate(r)][:1]
            for r in cands:
                if r in s["deleting"]:
                    s["deleting"].remove(r)
                elif not (obs[r].exists and w.endpoints[r].on_demand) and not take():
                    break
                else:
                    prewarm(r)
                s.update(hunting=cands, hunt_since=now)
                acts.append(Metric("extra_hunt_started", 1))
        return

    # Remove capacity newest first, one unit per clean_windows quiet readings, while the rest
    # would still be below close_at. The first overflow is closed by the normal SPILLING path.
    if total_util is None or not regions:
        return
    last = regions[-1]
    o = obs[last]
    if last in s["growing"] or o.updating or o.desired > o.current:
        return  # an instance-count change is in flight; do not shrink under it
    growable_down = _grow_limit(w, last) > 0 and o.current > 1
    if last == s["overflow"] and not growable_down:
        return
    region_cap = _capacity(sat, o)
    per_unit = region_cap / max(o.current, 1)  # with a mixed pool, the average instance
    remaining = have - (per_unit if growable_down else region_cap)
    if remaining > 0 and demand / remaining < sat.close_at:
        s["shrink_clean"] = int(s.get("shrink_clean") or 0) + 1
        if s["shrink_clean"] >= cfg["clean_windows"]:
            s["shrink_clean"] = 0
            if growable_down:
                acts.append(SetInstanceCount(last, o.current - 1, "demand fits with one instance less"))
            else:
                s["extras"].remove(last)
                s["retiring"][last] = now
                acts.append(Metric("extra_region_retired", 1))
    else:
        s["shrink_clean"] = 0
