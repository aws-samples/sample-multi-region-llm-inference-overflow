# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Thin boto3 layer: observe endpoints, apply actions, persist state, emit metrics."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any, Iterable, Mapping

import boto3
from botocore.config import Config as BotoConfig

from .config import MANAGED_TAG, Endpoint, Workload

WORKLOAD_TAG = "xr:workload"
from .controller import (Action, ConfigureScaling, CreateEndpoint, DeleteEndpoint, Metric, RegionObs,
                         SetInstanceCount, SetMinCapacity)

log = logging.getLogger(__name__)

VERSION_TAG = "xr:model-version"
# Application Auto Scaling records a failed activity when SageMaker cannot get instances;
# a CreateEndpoint that cannot get instances ends in Failed with a similar FailureReason.
ICE_RE = re.compile(r"insufficient\s*(instance\s*)?capacity|InsufficientInstanceCapacity", re.IGNORECASE)
# A scale-out refused because an account quota is used up is as final as missing capacity.
QUOTA_RE = re.compile(r"ResourceLimitExceeded|service\s*limit|limit\s*exceeded|quota", re.IGNORECASE)
_SERVING_STATUSES = {"InService", "Updating"}  # scaling puts an endpoint in Updating
# connect_timeout: an unreachable Region costs (addresses per name) x attempts x this per poll. With 5 s,
# one unreachable Region took 40.7 s of the 55 s poll in the sandbox (round 13); AWS endpoints accept a
# TCP connection in milliseconds, even from another Region.
_BOTO = BotoConfig(retries={"mode": "standard", "max_attempts": 3}, connect_timeout=2, read_timeout=10)


def service_urls(raw: str | None) -> dict[str, dict[str, str]]:
    """XR_SERVICE_URLS: {"<region>": {"<boto3 service>": "https://vpce-..."}} for a controller without an
    internet path (set by the stack with -c private_controller=true). Other Regions and services use
    the standard host names. A malformed value fails at cold start, not at the first spill."""
    if not raw or not raw.strip():
        return {}
    urls = json.loads(raw)
    if not isinstance(urls, dict) or not all(
            isinstance(m, dict) and all(isinstance(u, str) and u.startswith("https://") for u in m.values())
            for m in urls.values()):
        raise ValueError("XR_SERVICE_URLS must be a JSON object of Region to {service: https:// URL}")
    return urls


_SERVICE_URLS = service_urls(os.environ.get("XR_SERVICE_URLS"))


@lru_cache(maxsize=None)
def client(service: str, region: str):
    url = _SERVICE_URLS.get(region, {}).get(service)
    return boto3.client(service, region_name=region, config=_BOTO, **({"endpoint_url": url} if url else {}))


def botocore_version() -> str:
    import botocore
    return botocore.__version__


def _code(e: Exception) -> str:
    return (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")


def _not_found(e: Exception) -> bool:
    msg = str(e)
    return _code(e) in {"ValidationException", "ResourceNotFound"} and (
        "Could not find" in msg or "does not exist" in msg)


# ---------------------------------------------------------------------------- observe

def observe(w: Workload, now: float) -> dict[str, RegionObs]:
    obs = {}
    for region, ep in w.endpoints.items():
        if ep.kind == "eks":
            from . import eks
            obs[region] = eks.observe(w, ep, now)
        else:
            obs[region] = _observe_on_demand(w, ep) if ep.on_demand else _observe_one(w, ep, now)
    if w.trigger and obs[w.home].ok:
        breach = _metric_breach(w)
        if breach is None:
            obs[w.home] = RegionObs(ok=False, in_service=False)  # unknown home state: change nothing
        else:
            obs[w.home] = replace(obs[w.home], metric_breach=breach)
    if w.health and obs[w.home].ok:
        health = _home_health(w)
        if health is None:
            obs[w.home] = RegionObs(ok=False, in_service=False)  # unknown home state: change nothing
        else:
            unhealthy, detail = health
            obs[w.home] = replace(obs[w.home], unhealthy=unhealthy, health_detail=detail)
    if w.saturation:
        for region, o in obs.items():
            if o.ok and o.serving:
                ep = w.endpoints[region]
                if ep.kind == "eks":
                    from . import eks
                    obs[region] = replace(o, concurrency=eks.concurrency(w, ep, o.current))
                else:
                    obs[region] = replace(o, concurrency=_concurrency(w, ep))
    return obs


def _concurrency(w: Workload, ep: Endpoint) -> float | None:
    """Window average of SageMaker's 10-second concurrency metric (Maximum per datapoint).

    ConcurrentRequestsPerCopy is per inference-component copy. ConcurrentRequestsPerModel is
    per model container; with one container per instance that is per instance. Both include
    requests queued inside the container, and a streamed request until its last token.
    """
    if ep.inference_component:
        name, dims = "ConcurrentRequestsPerCopy", [{"Name": "InferenceComponentName", "Value": ep.inference_component}]
    else:
        name, dims = "ConcurrentRequestsPerModel", [{"Name": "EndpointName", "Value": ep.name},
                                                    {"Name": "VariantName", "Value": ep.variant or "AllTraffic"}]
    window = w.saturation.window_seconds
    end = datetime.now(timezone.utc)
    try:
        r = client("cloudwatch", ep.region).get_metric_data(
            MetricDataQueries=[{"Id": "c", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": "AWS/SageMaker", "MetricName": name, "Dimensions": dims},
                "Period": 10, "Stat": "Maximum"}}],
            # Datapoints arrive with some delay: look further back, then keep the newest window.
            StartTime=end - timedelta(seconds=window + 180), EndTime=end, ScanBy="TimestampDescending")
        values = r["MetricDataResults"][0].get("Values", [])[: max(1, window // 10)]
    except Exception:
        log.exception("workload=%s region=%s concurrency read failed", w.id, ep.region)
        return None
    return sum(values) / len(values) if values else None


def _observe_one(w: Workload, ep: Endpoint, now: float) -> RegionObs:
    sm = client("sagemaker", ep.region)
    try:
        try:
            if ep.inference_component:
                d = sm.describe_inference_component(InferenceComponentName=ep.inference_component)
                rc = d.get("RuntimeConfig", {})
                desired, current = rc.get("DesiredCopyCount", 0), rc.get("CurrentCopyCount", 0)
                status, arn = d["InferenceComponentStatus"], d["InferenceComponentArn"]
            else:
                d = sm.describe_endpoint(EndpointName=ep.name)
                pv = next(v for v in d["ProductionVariants"] if v["VariantName"] == ep.variant)
                current = pv.get("CurrentInstanceCount", 0)
                desired = pv.get("DesiredInstanceCount", current)
                status, arn = d["EndpointStatus"], d["EndpointArn"]
        except Exception as e:  # noqa: BLE001
            if _not_found(e):  # a definite answer, unlike an API error: the resource is gone
                return RegionObs(ok=True, in_service=False, exists=False)
            raise

        version_ok = _version_ok(w, sm, arn)
        ice, quota = _recent_failures(w, ep, now)
        itype, mix = None, ()
        if w.saturation is not None and w.saturation.by_type:
            # Per-type capacity needs the instance type (one more describe for an inference component).
            ed = d if not ep.inference_component else sm.describe_endpoint(EndpointName=ep.name)
            epv = next((v for v in ed.get("ProductionVariants", []) if v["VariantName"] ==
                        (d.get("VariantName") if ep.inference_component else ep.variant)), {})
            itype, mix = _types_of(ep.region, ed, epv)
            if ep.inference_component:
                mix = ()  # copies, not instances, are the unit; all copies run on the variant's type
        # A failed scale-out is recorded once, but the gap stays until capacity arrives: a home
        # below its own MinCapacity is still stalled after the failure ages out (sandbox finding).
        desired = max(desired, _min_capacity(ep))
        return RegionObs(ok=True, in_service=status in _SERVING_STATUSES, desired=desired,
                         current=current, ice_failure=ice, quota_failure=quota, version_ok=version_ok,
                         creating=status == "Creating", failed=status == "Failed", instance_type=itype,
                         instance_mix=mix)
    except Exception:  # one Region failing must not hide the others
        log.exception("observe failed for workload=%s region=%s", w.id, ep.region)
        return RegionObs(ok=False, in_service=False)


def _observe_on_demand(w: Workload, ep: Endpoint) -> RegionObs:
    sm = client("sagemaker", ep.region)
    try:
        try:
            d = sm.describe_endpoint(EndpointName=ep.name)
        except Exception as e:  # noqa: BLE001
            if _not_found(e):
                return RegionObs(ok=True, in_service=False, exists=False, managed=False)
            raise
        status = d["EndpointStatus"]
        pv = (d.get("ProductionVariants") or [{}])[0]
        current = pv.get("CurrentInstanceCount", 0) or 0
        desired = pv.get("DesiredInstanceCount", current) or current
        tags = {t["Key"]: t["Value"] for t in _all_tags(sm, d["EndpointArn"])}
        # Ours only if it carries the controller tag AND names this workload: two workloads (or two
        # deployments) with the same on-demand endpoint name must never delete each other's endpoint.
        managed = tags.get(MANAGED_TAG[0]) == MANAGED_TAG[1] and tags.get(WORKLOAD_TAG, w.id) == w.id
        version_ok = not w.model_version or tags.get(VERSION_TAG) == w.model_version
        failed = status == "Failed"
        ice = failed and bool(ICE_RE.search(d.get("FailureReason", "")))
        quota = failed and bool(QUOTA_RE.search(d.get("FailureReason", "")))
        if failed:
            log.warning("workload=%s region=%s on-demand endpoint failed: %s", w.id, ep.region,
                        d.get("FailureReason", ""))
        return RegionObs(ok=True, in_service=status in _SERVING_STATUSES, desired=desired, current=current,
                         ice_failure=ice, quota_failure=quota, version_ok=version_ok, exists=True, failed=failed,
                         deleting=status == "Deleting", managed=managed, creating=status == "Creating",
                         updating=status == "Updating", failure_reason=d.get("FailureReason"),
                         reservation=_ml_reservation_usage(pv) if ep.ml_reservation_arn else None,
                         **_on_demand_types(w, ep.region, d, pv))
    except Exception:
        log.exception("observe failed for workload=%s region=%s", w.id, ep.region)
        return RegionObs(ok=False, in_service=False)


def _ml_reservation_usage(pv: Mapping[str, Any]) -> tuple[int, int] | None:
    """(in use, total) of the ML capacity reservation the variant runs on, from DescribeEndpoint's
    CapacityReservationConfig summary (TotalInstanceCount / AvailableInstanceCount)."""
    cfg = pv.get("CapacityReservationConfig") or {}
    total = cfg.get("TotalInstanceCount")
    if total is None:
        return None
    return int(total) - int(cfg.get("AvailableInstanceCount") or 0), int(total)


def _instance_type(pv: Mapping[str, Any]) -> str | None:
    if pv.get("CurrentInstanceType") or pv.get("InstanceType"):
        return pv.get("CurrentInstanceType") or pv.get("InstanceType")
    pools = [p for p in pv.get("InstancePools", []) or [] if p.get("CurrentInstanceCount", 0)]
    return ",".join(p.get("InstanceType", "?") for p in pools) or None


@lru_cache(maxsize=256)
def _config_instance_type(region: str, config_name: str, variant: str) -> str | None:
    """A single-type variant's instance type. DescribeEndpoint does not report it (sandbox finding);
    the endpoint config does, and it never changes for a given config name, so it is cached."""
    cfg = client("sagemaker", region).describe_endpoint_config(EndpointConfigName=config_name)
    v = next((v for v in cfg["ProductionVariants"] if v["VariantName"] == variant), {})
    return v.get("InstanceType")


def _on_demand_types(w: Workload, region: str, d: Mapping[str, Any], pv: Mapping[str, Any]) -> dict[str, Any]:
    if w.saturation is not None and w.saturation.by_type:
        itype, mix = _types_of(region, d, pv)
    else:
        itype, mix = _instance_type(pv), _instance_mix(pv)
    return {"instance_type": itype, "instance_mix": mix}


def _types_of(region: str, d: Mapping[str, Any], pv: Mapping[str, Any]) -> tuple[str | None, tuple]:
    """(instance type, pool mix) of a variant, from DescribeEndpoint plus the cached endpoint config."""
    itype, mix = _instance_type(pv), _instance_mix(pv)
    if itype is None and not mix and d.get("EndpointConfigName"):
        itype = _config_instance_type(region, d["EndpointConfigName"], pv.get("VariantName", "AllTraffic"))
    return itype, mix


def _instance_mix(pv: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    """(type, running instances) per Instance Pool; empty for a single-type variant."""
    return tuple((p["InstanceType"], int(p.get("CurrentInstanceCount") or 0))
                 for p in pv.get("InstancePools", []) or [] if p.get("InstanceType"))


def _version_ok(w: Workload, sm, arn: str) -> bool:
    if not w.model_version:
        return True
    tags = _all_tags(sm, arn)
    return any(t["Key"] == VERSION_TAG and t["Value"] == w.model_version for t in tags)


def _min_capacity(ep: Endpoint) -> int:
    targets = client("application-autoscaling", ep.region).describe_scalable_targets(
        ServiceNamespace="sagemaker", ResourceIds=[ep.resource_id],
        ScalableDimension=ep.dimension).get("ScalableTargets", [])
    return int(targets[0]["MinCapacity"]) if targets else 0


def _recent_failures(w: Workload, ep: Endpoint, now: float) -> tuple[bool, bool]:
    """(capacity failure, quota failure) among recent failed scaling activities."""
    activities = client("application-autoscaling", ep.region).describe_scaling_activities(
        ServiceNamespace="sagemaker", ResourceId=ep.resource_id,
        ScalableDimension=ep.dimension, MaxResults=10).get("ScalingActivities", [])
    cutoff = now - w.settings["ice_lookback_minutes"] * 60
    recent = [a.get("StatusMessage", "") for a in activities
              if a.get("StatusCode") == "Failed" and a["StartTime"].timestamp() >= cutoff]
    for msg in recent:
        log.info("workload=%s region=%s failed scaling activity: %s", w.id, ep.region, msg[:300])
    return any(ICE_RE.search(m) for m in recent), any(QUOTA_RE.search(m) for m in recent)


def _metric_breach(w: Workload) -> bool | None:
    """Latest datapoint of the trigger metric in the home Region. None = cannot tell."""
    t = w.trigger
    end = datetime.now(timezone.utc)
    try:
        r = client("cloudwatch", t.region or w.home).get_metric_data(
            MetricDataQueries=[{"Id": "m", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": t.namespace, "MetricName": t.metric,
                           "Dimensions": [{"Name": k, "Value": v} for k, v in t.dimensions.items()]},
                "Period": t.period, "Stat": t.stat}}],
            StartTime=end - timedelta(seconds=max(t.period * 5, 300)), EndTime=end,
            ScanBy="TimestampDescending")
        values = r["MetricDataResults"][0].get("Values", [])
    except Exception:
        log.exception("workload=%s trigger metric read failed", w.id)
        return None
    # No datapoint means no traffic, which is not a breach.
    return bool(values) and t.breached(values[0])


def _home_health(w: Workload) -> tuple[bool, str] | None:
    """[workloads.health]: (unhealthy, detail) from the home's error rate and median latency over the window.
    None = the metrics could not be read. Too few requests = healthy (no traffic is not a failure)."""
    h, ep = w.health, w.endpoints[w.home]
    period = h.minutes * 60
    if h.source == "router":
        ns, dims = h.namespace, [{"Name": "Workload", "Value": w.id}, {"Name": "Region", "Value": w.home}]
        names = {"errors": "Errors", "total": "Requests", "latency": "RequestLatency"}
        scale = 1.0
    else:
        ns = "AWS/SageMaker"
        dims = [{"Name": "EndpointName", "Value": ep.name}]
        if ep.inference_component:
            dims = [{"Name": "InferenceComponentName", "Value": ep.inference_component}]
        else:
            dims.append({"Name": "VariantName", "Value": ep.variant or "AllTraffic"})
        names = {"errors": "Invocation5XXErrors", "total": "Invocations", "latency": "ModelLatency"}
        scale = 1e-6  # ModelLatency is in microseconds
    queries = [{"Id": "e", "ReturnData": True, "MetricStat": {"Metric": {"Namespace": ns, "MetricName": names["errors"],
                "Dimensions": dims}, "Period": period, "Stat": "Sum"}},
               {"Id": "t", "ReturnData": True, "MetricStat": {"Metric": {"Namespace": ns, "MetricName": names["total"],
                "Dimensions": dims}, "Period": period, "Stat": "Sum"}}]
    if h.latency_seconds is not None:
        queries.append({"Id": "l", "ReturnData": True, "MetricStat": {"Metric": {"Namespace": ns,
                        "MetricName": names["latency"], "Dimensions": dims}, "Period": period, "Stat": "p50"}})
    if h.source == "router":
        # The routers' own verdicts: a circuit opened or traffic shifted away in the window. Routers shield a
        # failing home so well that its request counts fall below min_requests (round 26: one probe per 30 s).
        for qid, name in (("c", "CircuitOpen"), ("o", "OutlierShift"), ("a", "OutlierActive")):
            queries.append({"Id": qid, "ReturnData": True, "MetricStat": {"Metric": {"Namespace": ns,
                            "MetricName": name, "Dimensions": dims}, "Period": period, "Stat": "Sum"}})
    end = datetime.now(timezone.utc)
    try:
        r = client("cloudwatch", h.region or w.home).get_metric_data(
            MetricDataQueries=queries, StartTime=end - timedelta(seconds=period + 120), EndTime=end,
            ScanBy="TimestampDescending")
        results = {x["Id"]: x.get("Values", []) for x in r["MetricDataResults"]}
    except Exception:
        log.exception("workload=%s health metrics read failed", w.id)
        return None
    errors = results.get("e", [None])[0] if results.get("e") else 0.0
    total = results.get("t", [None])[0] if results.get("t") else 0.0
    rate = (errors or 0.0) / total if total else 0.0
    parts, unhealthy = [], False
    if total >= h.min_requests and rate >= h.error_rate:
        unhealthy = True
        parts.append(f"{rate:.0%} errors over {h.minutes} min")
    if h.latency_seconds is not None and results.get("l"):
        p50 = results["l"][0] * scale
        if total >= h.min_requests and p50 > h.latency_seconds:
            unhealthy = True
            parts.append(f"p50 {p50:.1f}s")
    opened = sum(results.get("c", [])[:1]) if results.get("c") else 0.0
    shifted = sum(results.get("o", [])[:1]) if results.get("o") else 0.0
    active = sum(results.get("a", [])[:1]) if results.get("a") else 0.0
    if opened or shifted or active:
        # While routers hold the Region at their probe share on top of the controller's, the home sees too few
        # requests for the rate and latency checks (round 26: 0.05 x 0.05 of the traffic): their verdict stands in.
        unhealthy = True
        parts.append(f"routers opened the circuit {int(opened)}x, shifted traffic {int(shifted)}x"
                     f"{', hold it at their probe share' if active else ''} in {h.minutes} min")
    detail = ", ".join(parts) if parts else f"{rate:.0%} errors, {int(total or 0)} requests"
    return unhealthy, detail


# ---------------------------------------------------------------------------- act

LAST_ERRORS: dict[str, str] = {}  # region -> message of the last failed action in apply()


def apply(w: Workload, actions: Iterable[Action], dry_run: bool) -> list[str]:
    """Apply actions. Returns the Regions whose pre-warm or create failed, for the next poll."""
    metrics: dict[str, float] = {}
    failed: list[str] = []
    LAST_ERRORS.clear()
    for a in actions:
        if isinstance(a, Metric):
            metrics[a.name] = a.value
            continue
        ep = w.endpoints[a.region]
        log.info("workload=%s region=%s %s%s", w.id, a.region, a, " [dry-run]" if dry_run else "")
        if dry_run:
            continue
        try:
            if ep.kind == "eks":
                from . import eks
                eks.apply(w, ep, a)
            elif isinstance(a, SetMinCapacity):
                client("application-autoscaling", a.region).register_scalable_target(
                    ServiceNamespace="sagemaker", ResourceId=ep.resource_id,
                    ScalableDimension=ep.dimension, MinCapacity=a.min)
                if a.min == 0 and ep.inference_component:
                    # Lowering MinCapacity does not cancel copies already requested by a pre-warm,
                    # so set the copy count too. Fails while the component is Updating; the
                    # controller re-issues the release every poll until desired copies are 0.
                    client("sagemaker", a.region).update_inference_component_runtime_config(
                        InferenceComponentName=ep.inference_component, DesiredRuntimeConfig={"CopyCount": 0})
            elif isinstance(a, CreateEndpoint):
                create_on_demand(w, ep)
            elif isinstance(a, DeleteEndpoint):
                delete_on_demand(ep, w.id)
            elif isinstance(a, ConfigureScaling):
                configure_scaling(w, ep)
            elif isinstance(a, SetInstanceCount):
                # Resource-scoped to the endpoint the controller created: no scalable target needed.
                client("sagemaker", a.region).update_endpoint_weights_and_capacities(
                    EndpointName=ep.name, DesiredWeightsAndCapacities=[
                        {"VariantName": ep.variant or "AllTraffic", "DesiredInstanceCount": a.count}])
        except Exception as e:  # one failed action must not block the others; state retries next poll
            if ("in-progress" in str(e) or "IN_PROGRESS" in str(e)) and not isinstance(a, CreateEndpoint) \
                    and not (isinstance(a, SetMinCapacity) and a.min >= 1):
                # Endpoints and inference components reject changes while Creating/Updating;
                # the controller re-issues the release every poll until it succeeds.
                log.warning("workload=%s region=%s %s deferred: resource busy", w.id, a.region, type(a).__name__)
                metrics["release_deferred"] = metrics.get("release_deferred", 0) + 1
                continue
            log.exception("workload=%s region=%s action failed: %s", w.id, a.region, a)
            metrics["action_error"] = metrics.get("action_error", 0) + 1
            if isinstance(a, (CreateEndpoint, SetInstanceCount)) or (isinstance(a, SetMinCapacity) and a.min >= 1):
                failed.append(a.region)
                LAST_ERRORS[a.region] = f"{_code(e) or type(e).__name__}: {str(e)[:240]}"
    emit_metrics(w.id, metrics)
    return failed


def resource_names(w: Workload, ep: Endpoint) -> tuple[str, str]:
    """(model name, endpoint config name). The digest changes whenever the blueprint does."""
    b = w.blueprint
    spec_fields: dict[str, Any] = {
        "image": b.image, "data": b.model_data, "env": dict(b.environment),
        "types": list(ep.instance_types or b.instance_types), "ami": b.inference_ami_version,
        "role": b.execution_role_arn, "timeouts": [b.provision_timeout_seconds, b.startup_timeout_seconds],
        "region": ep.region}
    # Added only when set, so the names of existing endpoints without a VPC do not change.
    vpc = vpc_config(w, ep)
    if vpc:
        spec_fields["vpc"] = vpc
    if b.network_isolation:
        spec_fields["isolation"] = True
    spec = json.dumps(spec_fields, sort_keys=True)
    digest = hashlib.sha256(spec.encode()).hexdigest()[:8]
    return f"{ep.name}-{digest}", f"{ep.name}-{digest}"


def vpc_config(w: Workload, ep: Endpoint) -> dict[str, list[str]] | None:
    """CreateModel VpcConfig for this Region's on-demand endpoint, or None without a VPC."""
    v = w.blueprint.vpc.get(ep.region) if w.blueprint else None
    return None if v is None else {"Subnets": list(v.subnets), "SecurityGroupIds": list(v.security_group_ids)}


def create_on_demand(w: Workload, ep: Endpoint) -> None:
    b = w.blueprint
    sm = client("sagemaker", ep.region)
    model_name, config_name = resource_names(w, ep)
    tags = [{"Key": MANAGED_TAG[0], "Value": MANAGED_TAG[1]}, {"Key": WORKLOAD_TAG, "Value": w.id}]
    if w.model_version:
        tags.append({"Key": VERSION_TAG, "Value": w.model_version})

    container: dict[str, Any] = {"Image": b.image.format(region=ep.region), "Environment": dict(b.environment)}
    if b.model_data:
        container["ModelDataSource"] = {"S3DataSource": {
            "S3Uri": b.model_data.format(region=ep.region), "S3DataType": "S3Prefix",
            "CompressionType": "None"}}
    model_args: dict[str, Any] = {"ModelName": model_name, "PrimaryContainer": container,
                                  "ExecutionRoleArn": b.execution_role_arn, "Tags": tags}
    vpc = vpc_config(w, ep)
    if vpc:
        model_args["VpcConfig"] = vpc
    if b.network_isolation:
        model_args["EnableNetworkIsolation"] = True
    _ignore_exists(lambda: sm.create_model(**model_args))

    types = ep.instance_types or b.instance_types
    variant: dict[str, Any] = {"VariantName": "AllTraffic", "ModelName": model_name, "InitialInstanceCount": 1,
                               "ContainerStartupHealthCheckTimeoutInSeconds": b.startup_timeout_seconds,
                               "ModelDataDownloadTimeoutInSeconds": b.startup_timeout_seconds,
                               # Bounds the capacity search. Without it, a create that cannot get an
                               # instance stayed in Creating for ~31 min before failing (sandbox, Nov 2026).
                               "VariantInstanceProvisionTimeoutInSeconds": b.provision_timeout_seconds}
    if len(types) == 1:
        variant["InstanceType"] = types[0]
    else:
        variant["InstancePools"] = [{"InstanceType": t, "Priority": i + 1} for i, t in enumerate(types)]
    if b.inference_ami_version:
        variant["InferenceAmiVersion"] = b.inference_ami_version
    if ep.ml_reservation_arn:
        # Reserved SageMaker capacity (a SageMaker Capacity Reservation's or a training plan's ML
        # reservation): the instances launch there and nowhere else, so a shortage elsewhere in the
        # Region cannot touch this endpoint; a full reservation fails the create like any other shortage.
        variant["CapacityReservationConfig"] = {"CapacityReservationPreference": "capacity-reservations-only",
                                                "MlReservationArn": ep.ml_reservation_arn}
    _ignore_exists(lambda: sm.create_endpoint_config(EndpointConfigName=config_name,
                                                     ProductionVariants=[variant], Tags=tags))
    _ignore_exists(lambda: sm.create_endpoint(EndpointName=ep.name, EndpointConfigName=config_name, Tags=tags))


def delete_on_demand(ep: Endpoint, workload_id: str | None = None) -> None:
    """Delete an on-demand endpoint the controller created. Refuses an endpoint that does not carry
    the controller's tag (and, when given, this workload's tag): a defence in depth next to the
    IAM condition on DeleteEndpoint."""
    sm = client("sagemaker", ep.region)
    try:
        arn = sm.describe_endpoint(EndpointName=ep.name)["EndpointArn"]
    except Exception as e:
        if _not_found(e):
            return
        raise
    tags = {t["Key"]: t["Value"] for t in _all_tags(sm, arn)}
    if tags.get(MANAGED_TAG[0]) != MANAGED_TAG[1] or (workload_id and tags.get(WORKLOAD_TAG, workload_id) != workload_id):
        raise PermissionError(f"refusing to delete {ep.name} in {ep.region}: not created by this controller")
    try:
        client("application-autoscaling", ep.region).deregister_scalable_target(
            ServiceNamespace="sagemaker", ResourceId=ep.resource_id, ScalableDimension=ep.dimension)
    except Exception as e:  # noqa: BLE001 - usually "not registered"
        if _code(e) != "ObjectNotFoundException":
            log.warning("deregister_scalable_target %s: %s", ep.resource_id, e)
    try:
        sm.delete_endpoint(EndpointName=ep.name)
    except Exception as e:
        if not _not_found(e):
            raise


def _all_tags(sm, arn: str) -> list[dict]:
    """ListTags is paginated (50 per page); a heavily tagged resource could hide ours."""
    page = sm.list_tags(ResourceArn=arn)
    out = list(page.get("Tags", []))
    while page.get("NextToken"):
        page = sm.list_tags(ResourceArn=arn, NextToken=page["NextToken"])
        out += page.get("Tags", [])
    return out


def configure_scaling(w: Workload, ep: Endpoint) -> None:
    b = w.blueprint
    aas = client("application-autoscaling", ep.region)
    exists = aas.describe_scalable_targets(ServiceNamespace="sagemaker", ResourceIds=[ep.resource_id],
                                           ScalableDimension=ep.dimension).get("ScalableTargets")
    # A target the controller creates carries its tag, so a tag-scoped role (scoped_scaling) can
    # manage it later. An existing target is updated without Tags: re-tagging is denied there.
    tags = {} if exists else {"Tags": {MANAGED_TAG[0]: MANAGED_TAG[1]}}
    aas.register_scalable_target(ServiceNamespace="sagemaker", ResourceId=ep.resource_id,
                                 ScalableDimension=ep.dimension, MinCapacity=1, MaxCapacity=b.max_instances, **tags)
    if b.scaling_metric:
        aas.put_scaling_policy(
            PolicyName="xr-overflow-target-tracking", ServiceNamespace="sagemaker",
            ResourceId=ep.resource_id, ScalableDimension=ep.dimension, PolicyType="TargetTrackingScaling",
            TargetTrackingScalingPolicyConfiguration={
                "TargetValue": b.scaling_target,
                "PredefinedMetricSpecification": {"PredefinedMetricType": b.scaling_metric},
                "ScaleInCooldown": 300, "ScaleOutCooldown": 60})


def _ignore_exists(call) -> None:
    try:
        call()
    except Exception as e:
        if not (_code(e) == "ValidationException" and "already exist" in str(e)):
            raise


# ---------------------------------------------------------------------------- metrics + state

def emit_region_metrics(workload_id: str, obs: Mapping[str, RegionObs], namespace: str = "XrOverflow") -> None:
    """Running copies (inference component) or instances (variant) per Region, one EMF line each."""
    for region, o in obs.items():
        if not o.ok:
            continue  # unknown is not zero
        print(json.dumps({
            "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
                "Namespace": namespace, "Dimensions": [["Workload", "Region"]],
                "Metrics": [{"Name": "running_units"}]}]},
            "Workload": workload_id, "Region": region, "running_units": max(o.current, 0) if o.exists else 0}))
        if o.reservation:
            # Reserved capacity the Region draws on (EC2 or ML reservation): how much of it is in use, by anyone.
            print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
                "Namespace": namespace, "Dimensions": [["Workload", "Region"]],
                "Metrics": [{"Name": "reservation_used"}, {"Name": "reservation_total"}]}]},
                "Workload": workload_id, "Region": region, "reservation_used": o.reservation[0],
                "reservation_total": o.reservation[1]}))


def emit_metrics(workload_id: str, metrics: Mapping[str, float], namespace: str = "XrOverflow") -> None:
    """CloudWatch Embedded Metric Format: printed to Lambda logs, no PutMetricData calls."""
    if not metrics:
        return
    print(json.dumps({
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": namespace, "Dimensions": [["Workload"]],
            "Metrics": [{"Name": k} for k in metrics]}]},
        "Workload": workload_id, **metrics}))


def _target(ep: Endpoint) -> dict[str, Any]:
    if ep.kind == "eks":
        from . import eks
        return eks.target(ep)
    return {"endpoint": ep.name, **({"inference_component": ep.inference_component} if ep.inference_component else {})}


class StaleState(Exception):
    """Another controller wrote this workload since we read it: our decision is void."""


class StateStore:
    """One DynamoDB item per workload: controller state plus the published routing weights.

    Routers read `weights` (and `phase`, `updated_at`) from this table; make it a global
    table replicated to every Region where a router runs.

    Writes are conditional on `version`, so two controllers (a manual invoke, or a standby
    taking over) can never both act on the same decision: the loser gets StaleState.
    """

    def __init__(self, table_name: str, region: str | None = None):
        self._table = boto3.resource("dynamodb", region_name=region, config=_BOTO).Table(table_name)

    def load_item(self, workload_id: str) -> dict[str, Any] | None:
        return self._table.get_item(Key={"workload_id": workload_id}, ConsistentRead=True).get("Item")

    def load(self, workload_id: str) -> dict[str, Any] | None:
        item = self.load_item(workload_id)
        return json.loads(item["state"]) if item else None

    def save(self, w: Workload, state: Mapping[str, Any], now: float,
             obs: Mapping[str, RegionObs] | None = None, version: int | None = None,
             controller: str = "", dry_run: bool = False) -> int:
        """Write the item if nobody else has since `version` was read. Returns the new version.

        In dry run the routing fields say 100% home with only home serving, whatever the controller
        decided: routers must never move traffic on a decision that was not applied. The decided
        weights stay visible in `state` (and the dashboard) as `dry_run_weights`."""
        new_version = (version or 0) + 1
        weights = dict(state["weights"])
        serving = list(state["serving"])
        if dry_run:
            weights = {r: (1.0 if r == w.home else 0.0) for r in w.endpoints}
            serving = [w.home] if w.home in state["serving"] else []
            state = {**state, "dry_run": True, "dry_run_weights": dict(state["weights"]),
                     "dry_run_serving": list(state["serving"])}
        else:
            # A controller switched from dry run to live must not leave stale dry-run fields behind.
            state = {k: v for k, v in state.items() if k not in ("dry_run", "dry_run_weights", "dry_run_serving")}
        item = {
            "workload_id": w.id,
            "state": json.dumps(state),
            "phase": state["phase"],
            "reason": state["reason"],
            "home": w.home,
            # Everything a router needs, so routers do not need the controller's config file.
            "targets": {r: _target(ep) for r, ep in w.endpoints.items()},
            "weights": {r: Decimal(str(v)) for r, v in weights.items()},
            "serving": serving,
            "dry_run": dry_run,
            "instance_types": {r: o.instance_type for r, o in (obs or {}).items() if o.instance_type},
            "updated_at": Decimal(str(round(now, 3))),
            "version": new_version,
            "controller": controller,
        }
        kw: dict[str, Any] = {}
        if version is None:
            kw = {"ConditionExpression": "attribute_not_exists(workload_id) OR attribute_not_exists(version)"}
        else:
            kw = {"ConditionExpression": "version = :v", "ExpressionAttributeValues": {":v": version}}
        try:
            self._table.put_item(Item=item, **kw)
        except Exception as e:
            if _code(e) == "ConditionalCheckFailedException":
                raise StaleState(w.id) from e
            raise
        return new_version
