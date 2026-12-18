# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Read-only operations dashboard, served on this machine only.

    python -m xr_overflow.ui config.toml --table xr-overflow-state --table-region us-east-1
    # then open http://127.0.0.1:8765

Shows, per workload: the phase and reason the controller stored, how fresh that is, the routing
weights, utilization against the saturation thresholds, every Region's endpoint as the controller
observes it, what the controller would do if it ran now, its recent decisions (from its log group)
and its metrics over the last hours.

Read-only by construction: it calls only Get/Describe/List/Filter APIs with your credentials
(see docs/ui.md for a policy), never writes the table, and never calls a SageMaker write API.
It listens on 127.0.0.1 only. To use it from another machine, open an SSH tunnel
(ssh -L 8765:127.0.0.1:8765 host) instead of widening the listener.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import Config, Workload, load_config
from .controller import Metric, RegionObs, step
from .plan import action_text

log = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("ui_static")
BIND = "127.0.0.1"  # loopback only, by design: there is no option to change it
# Controller metrics per workload (namespace XrOverflow, dimension Workload), 1-period maximum.
WORKLOAD_METRICS = ("home_utilization", "overflow_share", "overflow_regions", "spill_open", "demand", "capacity_home",
                    "capacity_total")
RANGES = {3: 60, 24: 300, 168: 1800}  # hours shown -> CloudWatch period (seconds), at most ~360 points
_ACTION_RE = re.compile(r"workload=(?P<w>\S+) region=(?P<r>\S+) (?P<a>(SetMinCapacity|CreateEndpoint|DeleteEndpoint|"
                        r"SetInstanceCount|ConfigureScaling|ScaleInstanceGroup|SpotFallback|SpotRetry)\(.*?\))(?P<rest>.*)$")
_FAILED_RE = re.compile(r"workload=(?P<w>\S+) region=(?P<r>\S+) (?P<a>action failed: .*)$")


# ---------------------------------------------------------------------------- snapshot (pure)

def _role(w: Workload, region: str) -> str:
    ep = w.endpoints[region]
    if region == w.home:
        return "home"
    if ep.on_demand:
        return "on-demand"
    return "warm" if ep.warm else "cold"


def _flags(o: RegionObs, on_demand: bool = False) -> list[str]:
    # The ownership mark only matters where the controller creates and deletes: an on-demand endpoint
    # without it is someone else's under the configured name and is never adopted. A standby or home is
    # created by its owner and never carries the mark; the controller scales it all the same.
    out = []
    for flag, label in ((o.ice_failure, "capacity failure"), (o.quota_failure, "quota failure"),
                        (o.metric_breach, "trigger past threshold"), (not o.version_ok, "model-version tag missing"),
                        (o.failed, "Failed"), (o.creating, "Creating"), (o.deleting, "Deleting"),
                        (o.updating, "Updating"),
                        (on_demand and o.exists and not o.managed, "not created by the controller: left alone")):
        if flag:
            out.append(label)
    if o.failure_reason:
        out.append(f"last failure: {o.failure_reason[:160]}")
    return out


def region_view(w: Workload, region: str, o: RegionObs, weights: Mapping[str, float]) -> dict[str, Any]:
    from .controller import _capacity
    ep = w.endpoints[region]
    # A missing on-demand endpoint is normal (created only during a spill); any other is an error.
    missing = "not created" if ep.on_demand else "not found"
    status = ("cannot be observed" if not o.ok else missing if not o.exists else
              "serving" if o.serving else "creating" if o.creating else "not serving")
    view = {"region": region, "role": _role(w, region), "endpoint": ep.name, "kind": ep.kind,
            "inference_component": ep.inference_component, "status": status, "serving": o.serving,
            **({"cluster": ep.eks.cluster, "namespace": ep.eks.namespace, "url": ep.eks.url} if ep.kind == "eks" else {}),
            "current": o.current if o.ok and o.exists else None, "desired": o.desired if o.ok and o.exists else None,
            "instance_type": o.instance_type, "concurrency": None if o.concurrency is None else round(o.concurrency, 2),
            # EKS/HyperPod: running copies per capacity type (on-demand, spot, reserved); the configured Spot share.
            "capacity_mix": [list(x) for x in o.capacity_mix],
            "reservation": list(o.reservation) if o.reservation else None,  # [in use, total] of the Region's reservation
            "spot_fraction": ep.eks.spot_fraction if ep.kind == "eks" else None,
            "capacity": None, "weight": float(weights.get(region, 0.0)), "flags": _flags(o, ep.on_demand) if o.ok else []}
    if w.saturation is not None and o.ok and o.exists:
        view["capacity"] = round(_capacity(w.saturation, o), 1)
    return view


def config_view(w: Workload, deployed: Mapping[str, list[str]] | None = None) -> dict[str, Any]:
    """The workload's configuration as the controller loaded it (defaults resolved).

    Container environment values are not included, only their names: they can hold tokens."""
    from .config import DEFAULTS
    b = w.blueprint
    endpoints = []
    for i, (region, ep) in enumerate(w.endpoints.items()):
        types = list(ep.instance_types or (b.instance_types if (ep.on_demand and b) else ()))
        live = list((deployed or {}).get(region) or [])
        endpoints.append({
            "region": region, "role": _role(w, region), "kind": ep.kind,
            "fallback_rank": None if region == w.home else w.fallbacks.index(region) + 1,
            "name": ep.name, "variant": ep.variant, "inference_component": ep.inference_component, "min": ep.min,
            "instance_types": types or live,
            # EKS: the node's instance type is a label the Regions tab reads live; nothing to read in advance.
            "types_from": ("Region override" if ep.instance_types else "blueprint" if types else
                           "deployed endpoint config" if live else "cluster nodes" if ep.kind == "eks" else None),
            "deployed_types": live,  # what is running now; can differ from the blueprint after a change
            "instance_pool": len(types or live) > 1,
            # On-demand: what the controller will create from the blueprint. Other endpoints are created by
            # their owner; their network settings are not in the config and not read here.
            "network": (None if not (ep.on_demand and b) else {
                "vpc": None if region not in b.vpc else {"subnets": list(b.vpc[region].subnets),
                                                         "security_group_ids": list(b.vpc[region].security_group_ids)},
                "isolation": b.network_isolation})})
    t = w.trigger
    return {
        "fallback_order": list(w.fallbacks),
        "endpoints": endpoints,
        "settings": [{"key": k, "value": w.settings[k], "default": DEFAULTS.get(k),
                      "is_default": w.settings[k] == DEFAULTS.get(k)} for k in DEFAULTS if k in w.settings],
        "blueprint": None if b is None else {
            "image": b.image, "model_data": b.model_data, "execution_role_arn": b.execution_role_arn,
            "instance_types": list(b.instance_types), "inference_ami_version": b.inference_ami_version,
            "provision_timeout_seconds": b.provision_timeout_seconds,
            "startup_timeout_seconds": b.startup_timeout_seconds, "max_instances": b.max_instances,
            "scaling_metric": b.scaling_metric, "scaling_target": b.scaling_target,
            "environment_keys": sorted(b.environment), "network_isolation": b.network_isolation,
            "vpc": {r: {"subnets": list(v.subnets), "security_group_ids": list(v.security_group_ids)}
                    for r, v in b.vpc.items()}},
        "trigger": None if t is None else {
            "namespace": t.namespace, "metric": t.metric, "dimensions": dict(t.dimensions), "stat": t.stat,
            "period": t.period, "comparison": t.comparison, "threshold": t.threshold, "region": t.region or w.home},
        "saturation": None if w.saturation is None else {
            k: getattr(w.saturation, k) for k in ("per_copy_capacity", "prewarm_at", "spill_at", "close_at",
                                                  "window_seconds", "max_share", "max_step")}
        | {"by_type": dict(w.saturation.by_type)},
    }


def caller_networks_view(cfg) -> list[dict[str, Any]]:
    """[[caller_networks]] from the config: how callers without internet access reach each Region."""
    out = []
    for n in cfg.caller_networks:
        regions = [{"region": r, "transit_gateway": n.transit_gateways.get(r), "endpoint_vpc_cidr": n.endpoint_vpc_cidrs.get(r)}
                   for r in n.regions]
        out.append({"id": n.id, "region": n.region, "mode": n.mode, "cidrs": list(n.cidrs), "regions": regions,
                    "extra_domains": list(n.extra_domains),
                    "stacks": ([f"XrOverflowNet-{n.id}-{r}" for r in n.regions] if n.mode == "private"
                               else [f"XrOverflowEgress-{n.id}"])})
    return out


def workload_view(w: Workload, item: Mapping[str, Any] | None, obs: Mapping[str, RegionObs], now: float,
                  stale_seconds: float = 300.0, deployed: Mapping[str, list[str]] | None = None,
                  budget: int | None = None) -> dict[str, Any]:
    """Everything the page shows for one workload. Runs the controller's step() on a copy, never applies it."""
    stored = json.loads(item["state"]) if item and item.get("state") else None
    updated = float(item["updated_at"]) if item and item.get("updated_at") is not None else None
    new, acts = step(w, json.loads(json.dumps(stored)) if stored else None, obs, now, budget=budget)
    s = stored or {}
    sat = w.saturation
    view: dict[str, Any] = {
        "id": w.id, "home": w.home, "allowed_regions": list(w.allowed_regions), "model_version": w.model_version,
        "stored": None if stored is None else {
            "phase": s.get("phase"), "reason": s.get("reason"), "weights": s.get("weights") or {},
            "overflow": s.get("overflow"), "extras": s.get("extras") or [], "hunting": s.get("hunting") or [],
            "growing": s.get("growing") or {}, "grow_blocked": s.get("grow_blocked") or {},
            "retiring": s.get("retiring") or {}, "last_grow_failure": s.get("last_grow_failure"),
            "utilization": s.get("utilization"), "total_utilization": s.get("total_utilization"),
            "share": s.get("share"), "home_down": bool(s.get("home_down")), "home_unhealthy": bool(s.get("home_unhealthy")),
            "spill_since": s.get("spill_since"), "hunt_since": s.get("hunt_since"),
            "version": int(item["version"]) if item and item.get("version") is not None else None,
            "controller": (item or {}).get("controller") or None},
        "updated_at": updated, "age_seconds": None if updated is None else round(now - updated, 1),
        "stale": updated is None or now - updated > stale_seconds, "stale_seconds": stale_seconds,
        "now": {"phase": new["phase"], "reason": new["reason"], "weights": new["weights"],
                "utilization": new.get("utilization"), "total_utilization": new.get("total_utilization"),
                "actions": [action_text(a) for a in acts if not isinstance(a, Metric)]},
        "saturation": None if sat is None else {
            "per_copy_capacity": sat.per_copy_capacity, "by_type": dict(sat.by_type), "prewarm_at": sat.prewarm_at,
            "spill_at": sat.spill_at, "close_at": sat.close_at},
        "settings": {k: w.settings[k] for k in ("max_overflow_regions", "hunt_parallelism", "cooldown_minutes",
                                                "drain_minutes", "stall_minutes") if k in w.settings},
        "max_instances": w.blueprint.max_instances if w.blueprint else None,
    }
    weights = (stored or {}).get("weights") or new["weights"]
    view["regions"] = [region_view(w, r, obs[r], weights) for r in w.endpoints]
    view["config"] = config_view(w, deployed)
    from .controller import added_units
    view["_added_units"] = added_units(acts, obs)
    return view


DECISION_PATTERN = ('?SetMinCapacity ?CreateEndpoint ?DeleteEndpoint ?SetInstanceCount '
                    '?ConfigureScaling ?ScaleInstanceGroup ?SpotFallback ?SpotRetry ?"action failed"')
DECISIONS_PAGE = 50
# Windows searched, newest first, for one "load earlier" page: at most 7 days back per request.
_EARLIER_WINDOWS_H = (2, 6, 24, 72, 168)


def earlier_decisions(fetch: Callable[[float, float], list], before: float, limit: int = DECISIONS_PAGE,
                      now: float | None = None, retention_days: float = 30) -> dict[str, Any]:
    """The newest `limit` decisions strictly older than `before`, searching back up to 7 days.

    Returns {"decisions": [...newest first], "next_before": t, "more": bool}. next_before is where the
    next page starts: the oldest decision returned, or the start of the searched span if fewer than
    `limit` were found. more is False once the search has passed the log retention (30 days).
    """
    now = time.time() if now is None else now
    found: list[dict[str, Any]] = []
    start = before
    for hours in _EARLIER_WINDOWS_H:
        start = before - hours * 3600
        found = [d for d in parse_decisions(fetch(start, before)) if d["t"] < before]
        if len(found) >= limit:
            break
    if len(found) >= limit:
        cut = found[limit - 1]["t"]
        page = [d for d in found if d["t"] >= cut]  # keep same-time neighbours of the cut together
        return {"decisions": page, "next_before": cut, "more": True}
    return {"decisions": found, "next_before": start, "more": start > now - retention_days * 86400}


def _before_param(query: str) -> float | None:
    """The 'before' query value: a Unix time in seconds, or None if missing or invalid."""
    from urllib.parse import parse_qs
    try:
        values = parse_qs(query or "", max_num_fields=5).get("before", [])
        v = float(values[0])
    except (IndexError, ValueError):  # too many fields, missing or not a number
        return None
    return v if 1e9 < v < 1e10 else None


def parse_decisions(events: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Controller log lines that record an action or a failed action, newest first."""
    out = []
    for e in events:
        msg = " ".join(str(e.get("message", "")).split())
        m = _ACTION_RE.search(msg) or _FAILED_RE.search(msg)
        if not m:
            continue
        out.append({"t": e.get("timestamp", 0) / 1000, "workload": m["w"], "region": m["r"],
                    "text": m["a"][:300], "failed": m["a"].startswith("action failed")})
    out.sort(key=lambda d: d["t"], reverse=True)
    return out


# ---------------------------------------------------------------------------- AWS reads

@lru_cache(maxsize=256)
def _deployed_types(region: str, config_name: str, variant: str) -> tuple[str, ...]:
    """Instance types of a deployed variant, in priority order. An endpoint config never changes,
    so this is read once per config name."""
    from . import aws
    cfg = aws.client("sagemaker", region).describe_endpoint_config(EndpointConfigName=config_name)
    v = next((v for v in cfg["ProductionVariants"] if v["VariantName"] == variant), None) or cfg["ProductionVariants"][0]
    if v.get("InstancePools"):
        return tuple(p["InstanceType"] for p in sorted(v["InstancePools"], key=lambda p: p.get("Priority", 0)))
    return (v["InstanceType"],) if v.get("InstanceType") else ()


class Reader:
    """All AWS calls the dashboard makes. Every one is a read."""

    def __init__(self, table: str | None, table_region: str | None, metrics_region: str | None,
                 log_group: str | None):
        import boto3
        from botocore.config import Config as BotoConfig
        self._boto = BotoConfig(retries={"mode": "standard", "max_attempts": 3}, connect_timeout=5, read_timeout=15)
        self.boto3 = boto3
        self.table_region = table_region
        self.metrics_region = metrics_region or table_region
        self.log_group = log_group
        self.deployed: dict[str, dict[str, list[str]]] = {}  # workload -> region -> types, from endpoint configs
        self._table = (boto3.resource("dynamodb", region_name=table_region, config=self._boto).Table(table)
                       if table else None)

    def item(self, workload_id: str) -> dict[str, Any] | None:
        if self._table is None:
            return None
        return self._table.get_item(Key={"workload_id": workload_id}, ConsistentRead=True).get("Item")

    def observe(self, w: Workload, now: float) -> dict[str, RegionObs]:
        from dataclasses import replace

        from . import aws
        obs = aws.observe(w, now)
        self.deployed[w.id] = {}
        for region, o in obs.items():
            if not (o.ok and o.exists) or w.endpoints[region].kind == "eks":
                continue  # EKS observations already carry the node instance types
            # Display only. DescribeEndpoint omits a single-type variant's instance type, and only
            # the endpoint config has an Instance Pool's priority order.
            try:
                d = aws.client("sagemaker", region).describe_endpoint(EndpointName=w.endpoints[region].name)
                pv = (d.get("ProductionVariants") or [{}])[0]
                if o.instance_type is None and not o.instance_mix:
                    itype, mix = aws._types_of(region, d, pv)
                    obs[region] = replace(o, instance_type=itype, instance_mix=mix)
                if d.get("EndpointConfigName"):
                    self.deployed[w.id][region] = list(_deployed_types(
                        region, d["EndpointConfigName"], w.endpoints[region].variant or pv.get("VariantName", "AllTraffic")))
            except Exception as e:  # noqa: BLE001 - informational here
                log.debug("instance types of %s in %s not read: %s", w.endpoints[region].name, region, e)
        return obs

    def _logs(self):
        return self.boto3.client("logs", region_name=self.metrics_region, config=self._boto)

    def _group(self, logs) -> tuple[str | None, str | None]:
        if self.log_group:
            return self.log_group, None
        groups = logs.describe_log_groups(logGroupNamePrefix="XrOverflow-ControllerLogs").get("logGroups", [])
        if not groups:
            return None, "controller log group not found (pass --log-group)"
        return groups[0]["logGroupName"], None

    def decision_events(self, start: float, end: float, max_events: int = 2500) -> list[dict[str, Any]]:
        """Raw controller log events that record an action, in [start, end)."""
        logs = self._logs()
        group, problem = self._group(logs)
        if problem:
            raise LookupError(problem)
        kw: dict[str, Any] = {"logGroupName": group, "startTime": int(start * 1000), "endTime": int(end * 1000) - 1,
                              "filterPattern": DECISION_PATTERN, "limit": 500}
        events: list[dict[str, Any]] = []
        while len(events) < max_events:
            r = logs.filter_log_events(**kw)
            events += r.get("events", [])
            if "nextToken" not in r:
                break
            kw["nextToken"] = r["nextToken"]
        return events

    def decisions(self, minutes: int = 120) -> tuple[list[dict[str, Any]], str | None]:
        if not self.metrics_region:
            return [], "no log Region (pass --table-region or --metrics-region)"
        try:
            now = time.time()
            return parse_decisions(self.decision_events(now - minutes * 60, now + 1))[:200], None
        except LookupError as e:
            return [], str(e)

    def earlier(self, before: float, limit: int = DECISIONS_PAGE) -> dict[str, Any]:
        return earlier_decisions(self.decision_events, before, limit)

    def get_metric_data(self, region: str, queries: list[dict[str, Any]], hours: int) -> dict[str, list]:
        """{query id: [[t, value], ...]} for queries in one Region (paged, at most 500 per call)."""
        cw = self.boto3.client("cloudwatch", region_name=region, config=self._boto)
        end = datetime.now(timezone.utc)
        out: dict[str, list] = {}
        for k in range(0, len(queries), 500):
            kw: dict[str, Any] = {"MetricDataQueries": queries[k:k + 500], "StartTime": end - timedelta(hours=hours),
                                  "EndTime": end, "ScanBy": "TimestampAscending"}
            while True:
                r = cw.get_metric_data(**kw)
                for res in r["MetricDataResults"]:
                    out.setdefault(res["Id"], []).extend(
                        [t.timestamp(), v] for t, v in zip(res["Timestamps"], res["Values"]))
                if not r.get("NextToken"):
                    break
                kw["NextToken"] = r["NextToken"]
        return out


    def insights(self, region: str, expression: str, hours: int, period: int) -> list[list[float]]:
        """One CloudWatch Metrics Insights query (the API takes one per call) as [[t, value], ...]."""
        cw = self.boto3.client("cloudwatch", region_name=region, config=self._boto)
        end = datetime.now(timezone.utc)
        r = cw.get_metric_data(MetricDataQueries=[{"Id": "q", "Expression": expression, "Period": period}],
                               StartTime=end - timedelta(hours=hours), EndTime=end, ScanBy="TimestampAscending")
        res = r["MetricDataResults"][0] if r["MetricDataResults"] else {"Timestamps": [], "Values": []}
        return [[t.timestamp(), v] for t, v in zip(res["Timestamps"], res["Values"])]


def build_snapshot(cfg: Config, reader: Any, now: float | None = None, stale_seconds: float = 300.0
                   ) -> dict[str, Any]:
    now = time.time() if now is None else now
    snap: dict[str, Any] = {"generated_at": now, "workloads": [], "errors": [], "decisions": []}
    from .controller import added_units, managed_units
    observed = {}
    for w in cfg.workloads:
        try:
            observed[w.id] = reader.observe(w, now)
        except Exception as e:  # noqa: BLE001 - one workload failing must not hide the others
            snap["errors"].append(f"workload {w.id}: {type(e).__name__}: {str(e)[:200]}")
    used = sum(managed_units(w, observed[w.id]) for w in cfg.workloads if w.id in observed)
    snap["limits"] = {"max_total_instances": cfg.max_total_instances, "managed_units": used}
    snap["caller_networks"] = caller_networks_view(cfg)
    budget = None if cfg.max_total_instances is None else cfg.max_total_instances - used
    for w in cfg.workloads:
        if w.id not in observed:
            continue
        try:
            item = reader.item(w.id)
            deployed = (getattr(reader, "deployed", None) or {}).get(w.id)
            view = workload_view(w, item, observed[w.id], now, stale_seconds, deployed, budget)
            added = view.pop("_added_units", 0)
            snap["workloads"].append(view)
            if budget is not None:
                budget -= added
        except Exception as e:  # noqa: BLE001 - one workload failing must not hide the others
            snap["errors"].append(f"workload {w.id}: {type(e).__name__}: {str(e)[:200]}")
    try:
        snap["decisions"], problem = reader.decisions()
        if problem:
            snap["errors"].append(f"decisions: {problem}")
    except Exception as e:  # noqa: BLE001
        snap["errors"].append(f"decisions: {type(e).__name__}: {str(e)[:200]}")
    return snap


def build_metrics(cfg: Config, reader: Any, hours: int, router_region: str | None = None) -> dict[str, Any]:
    """Time series for the Trends charts, over the last `hours` (3, 24 or 168).

    - per workload: controller metrics (utilization, share, Regions, spill, demand, capacity);
    - per Region: running copies or instances (controller), latency seen by callers (router metrics,
      if routers publish them) and SageMaker ModelLatency p90 (always available, as a fallback); for EKS
      and HyperPod Regions the model's own queue instead (vLLM requests running and waiting, summed over
      the pods, from the CloudWatch agent's Prometheus scraping).
    """
    period = RANGES[hours]
    home_region = reader.metrics_region
    router_region = router_region or home_region
    out: dict[str, Any] = {"hours": hours, "period": period, "workloads": {}, "errors": []}
    if not home_region:
        out["errors"].append("metrics: no metrics Region (pass --table-region or --metrics-region)")
        return out
    q_home, q_router, q_model, keys, eks_queue = [], [], {}, {}, []

    def stat(ns, name, dims, st, qid, bucket, key):
        bucket.append({"Id": qid, "MetricStat": {"Metric": {"Namespace": ns, "MetricName": name,
                       "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]},
                       "Period": period, "Stat": st}})
        keys[qid] = key
    for i, w in enumerate(cfg.workloads):
        out["workloads"][w.id] = {"series": {}, "regions": {r: {} for r in w.endpoints}}
        for j, name in enumerate(WORKLOAD_METRICS):
            stat("XrOverflow", name, {"Workload": w.id}, "Maximum", f"w{i}_{j}", q_home, (w.id, None, name))
        for k, (region, ep) in enumerate(w.endpoints.items()):
            stat("XrOverflow", "running_units", {"Workload": w.id, "Region": region}, "Maximum", f"u{i}_{k}", q_home,
                 (w.id, region, "running_units"))
            for st, label, metric in (("p50", "latency_p50", "RequestLatency"), ("p90", "latency_p90", "RequestLatency"),
                                      ("p90", "ttfb_p90", "TimeToFirstByte")):
                stat("XrOverflow/Router", metric, {"Workload": w.id, "Region": region}, st, f"r{i}_{k}_{label}",
                     q_router, (w.id, region, label))
            if ep.kind == "eks":
                eks_queue.append((w.id, region, ep))
                continue  # no SageMaker latency metric; the router's metrics and vLLM's queue cover EKS Regions
            dims = ({"InferenceComponentName": ep.inference_component} if ep.inference_component else
                    {"EndpointName": ep.name, "VariantName": ep.variant or "AllTraffic"})
            stat("AWS/SageMaker", "ModelLatency", dims, "p90", f"s{i}_{k}", q_model.setdefault(region, []),
                 (w.id, region, "model_latency_p90"))

    def collect(region, queries, scale=1.0):
        if not queries:
            return
        try:
            for qid, points in reader.get_metric_data(region, queries, hours).items():
                wid, reg, name = keys[qid]
                pts = [[t, v * scale] for t, v in points]
                if reg is None:
                    out["workloads"][wid]["series"][name] = pts
                else:
                    out["workloads"][wid]["regions"][reg][name] = pts
        except Exception as e:  # noqa: BLE001 - one Region failing must not hide the rest
            out["errors"].append(f"metrics in {region}: {type(e).__name__}: {str(e)[:160]}")
    collect(home_region, q_home)
    collect(router_region, q_router)
    for region, queries in q_model.items():
        collect(region, queries, scale=1e-6)  # ModelLatency is in microseconds
    from . import eks as _eks
    for wid, region, ep in eks_queue:
        for metric, name in ((_eks.RUNNING_METRIC, "queue_running"), (_eks.WAITING_METRIC, "queue_waiting")):
            # Metrics Insights (not SQL); identifiers come from the validated config and this module.
            expr = " ".join(("SELECT", "SUM(\"" + metric + "\")", "FROM",
                             "SCHEMA(\"" + _eks.DEFAULT_METRICS_NAMESPACE + "\", ClusterName, Namespace, PodName)",
                             "WHERE", "ClusterName = '" + ep.eks.cluster + "' AND Namespace = '" + ep.eks.namespace + "'"))
            try:
                out["workloads"][wid]["regions"][region][name] = reader.insights(region, expr, hours, period)
            except Exception as e:  # noqa: BLE001
                out["errors"].append(f"queue metrics in {region}: {type(e).__name__}: {str(e)[:160]}")
    out["router_metrics"] = any(v for w in out["workloads"].values() for r in w["regions"].values()
                                for k, v in r.items() if k.startswith(("latency", "ttfb")))
    return out


class MetricsCache:
    """One cached result per time range; recomputed at most every `ttl` seconds."""

    def __init__(self, compute: Callable[[int], dict[str, Any]], ttl: float = 60.0):
        self.compute, self.ttl = compute, ttl
        self._lock, self._values = threading.Lock(), {}

    def get(self, hours: int) -> bytes:
        with self._lock:
            hit = self._values.get(hours)
            if hit is None or time.time() - hit[0] >= self.ttl:
                hit = (time.time(), json.dumps(self.compute(hours), default=_json_default).encode())
                self._values[hours] = hit
            return hit[1]


def _hours_param(query: str) -> int | None:
    from urllib.parse import parse_qs
    try:
        h = int(parse_qs(query or "", max_num_fields=5).get("hours", ["3"])[0])
    except ValueError:
        return None
    return h if h in RANGES else None


class SnapshotCache:
    """Recomputes at most every `ttl` seconds, however many browser tabs poll."""

    def __init__(self, compute: Callable[[], dict[str, Any]], ttl: float = 15.0):
        self.compute, self.ttl = compute, ttl
        self._lock, self._value, self._at = threading.Lock(), None, 0.0

    def get(self) -> bytes:
        with self._lock:
            if self._value is None or time.time() - self._at >= self.ttl:
                self._value = json.dumps(self.compute(), default=_json_default).encode()
                self._at = time.time()
            return self._value


def _json_default(o: Any) -> Any:
    try:
        return float(o)  # DynamoDB Decimal
    except (TypeError, ValueError):
        return str(o)


# ---------------------------------------------------------------------------- HTTP (loopback only)

_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8")}


def make_handler(cache: SnapshotCache, port_ref: list[int], earlier_fn: Callable[[float], dict[str, Any]],
                 metrics_fn: Callable[[int], bytes]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "xr-overflow-ui"
        sys_version = ""

        def log_message(self, fmt, *args):  # quiet: no request log on stderr
            pass

        def _send(self, code: int, body: bytes, ctype: str, cache_control: str = "no-store") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            for k, v in _SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _host_ok(self) -> bool:
            # Rejects DNS rebinding: a page on another site cannot make the browser read this one
            # through a hostname that resolves to 127.0.0.1.
            host = (self.headers.get("Host") or "").lower()
            return host in {f"127.0.0.1:{port_ref[0]}", f"localhost:{port_ref[0]}"}

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                self._send(403, b"forbidden host\n", "text/plain; charset=utf-8")
                return
            path = self.path.split("?", 1)[0]
            if path == "/api/snapshot":
                try:
                    self._send(200, cache.get(), "application/json")
                except Exception as e:  # noqa: BLE001
                    body = json.dumps({"fatal": f"{type(e).__name__}: {str(e)[:300]}"}).encode()
                    self._send(500, body, "application/json")
                return
            if path == "/api/metrics":
                hours = _hours_param(self.path.split("?", 1)[1] if "?" in self.path else "")
                if hours is None:
                    self._send(400, b'{"fatal": "hours must be 3, 24 or 168"}', "application/json")
                    return
                try:
                    self._send(200, metrics_fn(hours), "application/json")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"fatal": f"{type(e).__name__}: {str(e)[:300]}"}).encode(),
                               "application/json")
                return
            if path == "/api/decisions":
                before = _before_param(self.path.split("?", 1)[1] if "?" in self.path else "")
                if before is None:
                    self._send(400, b'{"fatal": "before must be a Unix time in seconds"}', "application/json")
                    return
                try:
                    body = json.dumps(earlier_fn(before), default=_json_default).encode()
                    self._send(200, body, "application/json")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"fatal": f"{type(e).__name__}: {str(e)[:300]}"}).encode(),
                               "application/json")
                return
            if path == "/ui-config.json":  # local mode: no sign-in (the hosted page gets Cognito settings here)
                self._send(200, b'{"auth": null}', "application/json")
                return
            if path == "/healthz":
                self._send(200, b"ok\n", "text/plain; charset=utf-8")
                return
            if path in _FILES:
                name, ctype = _FILES[path]
                self._send(200, (STATIC / name).read_bytes(), ctype)
                return
            self._send(404, b"not found\n", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def _read_only(self) -> None:
            self._send(405, b"read-only\n", "text/plain; charset=utf-8")

        do_POST = do_PUT = do_PATCH = do_DELETE = _read_only  # noqa: N815

    return Handler


def serve(cache: SnapshotCache, port: int = 8765,
          earlier_fn: Callable[[float], dict[str, Any]] | None = None,
          metrics_fn: Callable[[int], bytes] | None = None) -> ThreadingHTTPServer:
    port_ref = [port]
    no_logs = lambda before: {"decisions": [], "next_before": before, "more": False}  # noqa: E731
    no_metrics = lambda hours: json.dumps({"hours": hours, "workloads": {}, "errors": []}).encode()  # noqa: E731
    server = ThreadingHTTPServer((BIND, port), make_handler(cache, port_ref, earlier_fn or no_logs,
                                                            metrics_fn or no_metrics))
    port_ref[0] = server.server_address[1]  # the real port when 0 was asked for
    return server


def _groups(claims: Mapping[str, Any]) -> set[str]:
    """cognito:groups as API Gateway passes it: a list, or a string like "[a b]"."""
    raw = claims.get("cognito:groups")
    if isinstance(raw, (list, tuple)):
        return {str(g) for g in raw}
    return {g for g in re.split(r"[\s,]+", str(raw or "").strip("[]")) if g}


_LAMBDA_CACHE: SnapshotCache | None = None
_LAMBDA_READER: Any = None
_LAMBDA_METRICS: Any = None


def lambda_handler(event: Mapping[str, Any], context: Any = None) -> dict[str, Any]:
    """Hosted dashboard API (behind CloudFront and API Gateway's Cognito JWT authorizer).

    API Gateway has already verified the token's signature, issuer, expiry and app client before
    this runs; here the caller must also be in the operators group. Read-only, like the local server.
    """
    import os
    global _LAMBDA_CACHE
    headers = {"Content-Type": "application/json", "Cache-Control": "no-store", **_SECURITY_HEADERS}
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims") or {}
    required = os.environ.get("XR_REQUIRED_GROUP", "")
    if not claims or not required or required not in _groups(claims):
        return {"statusCode": 403, "headers": headers,
                "body": json.dumps({"fatal": f"not authorized: your user must be in the group '{required}'"})}
    if (event.get("requestContext") or {}).get("http", {}).get("method", "GET") not in ("GET", "HEAD"):
        return {"statusCode": 405, "headers": headers, "body": json.dumps({"fatal": "read-only"})}
    global _LAMBDA_READER
    if _LAMBDA_CACHE is None:
        cfg = load_config(os.environ.get("XR_CONFIG", "config.toml"))
        region = os.environ.get("AWS_REGION")
        _LAMBDA_READER = Reader(os.environ["XR_TABLE"], region, region, os.environ.get("XR_LOG_GROUP"))
        reader = _LAMBDA_READER
        _LAMBDA_CACHE = SnapshotCache(lambda: build_snapshot(cfg, reader), ttl=15.0)
        global _LAMBDA_METRICS
        router_region = os.environ.get("XR_ROUTER_METRICS_REGION") or None
        _LAMBDA_METRICS = MetricsCache(lambda hours: build_metrics(cfg, reader, hours, router_region))
    path = (event.get("requestContext") or {}).get("http", {}).get("path") or event.get("rawPath") or ""
    if path.endswith("/api/metrics"):
        hours = _hours_param(event.get("rawQueryString", ""))
        if hours is None:
            return {"statusCode": 400, "headers": headers, "body": json.dumps({"fatal": "hours must be 3, 24 or 168"})}
        return {"statusCode": 200, "headers": headers, "body": _LAMBDA_METRICS.get(hours).decode()}
    if path.endswith("/api/decisions"):
        before = _before_param(event.get("rawQueryString", ""))
        if before is None:
            return {"statusCode": 400, "headers": headers,
                    "body": json.dumps({"fatal": "before must be a Unix time in seconds"})}
        return {"statusCode": 200, "headers": headers,
                "body": json.dumps(_LAMBDA_READER.earlier(before), default=_json_default)}
    return {"statusCode": 200, "headers": headers, "body": _LAMBDA_CACHE.get().decode()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only operations dashboard on 127.0.0.1.")
    ap.add_argument("config")
    ap.add_argument("--table", default="xr-overflow-state", help="state table (read-only)")
    ap.add_argument("--table-region", required=True, help="Region of the table replica to read")
    ap.add_argument("--metrics-region", help="Region of the controller's metrics and logs (default: table Region)")
    ap.add_argument("--log-group", help="controller log group (default: found by prefix XrOverflow-ControllerLogs)")
    ap.add_argument("--router-metrics-region", help="Region where routers publish XrOverflow/Router metrics "
                    "(default: the metrics Region)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--refresh", type=float, default=15, help="seconds between AWS reads (default 15)")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    reader = Reader(a.table, a.table_region, a.metrics_region, a.log_group)
    cache = SnapshotCache(lambda: build_snapshot(cfg, reader), ttl=max(5.0, a.refresh))
    metrics = MetricsCache(lambda hours: build_metrics(cfg, reader, hours, a.router_metrics_region))
    server = serve(cache, a.port, reader.earlier, metrics.get)
    print(f"Read-only dashboard: http://127.0.0.1:{server.server_address[1]}  (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
