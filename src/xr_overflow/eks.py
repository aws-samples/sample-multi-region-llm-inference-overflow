# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""EKS provider: observe a model Deployment and change its capacity, through the Kubernetes API.

A `kind = "eks"` endpoint is a Deployment (vLLM or any OpenAI-compatible server) in one cluster per
Region. The controller's units are replicas:

  warm       replicas >= 1, never touched
  cold       Deployment at 0 replicas; pre-warm scales it to 1 (and a static NodePool to 1 when set)
  on_demand  does not exist until hunted; hunting applies the blueprint manifest, release deletes it

`hyperpod = true` marks a SageMaker HyperPod cluster: the model is an InferenceEndpointConfig and its
Deployment is scaled through that object. Observation is the same (the operator's Deployment and pods);
the HyperPod Global Inference Gateway routes only to clusters with a ready pod for the model, so the
pre-warm is what makes a standby cluster eligible.

Capacity shortage shows up differently from SageMaker: Karpenter deletes a NodeClaim that got
InsufficientInstanceCapacity, so there is no failed object to read. What stays is a Warning event
(`InsufficientCapacityError`) on the pending pods and the NodeClaim, and the pods stay Pending. The
controller reads both, the NodeClaim only when it was nominated for one of the Deployment's pods (the
`Nominated` event): a pod pending with an ICE event within `ice_lookback_minutes` is the
"failed scaling activity" of the SageMaker provider; a pod pending for `stall_minutes` without one is
the same stall rule as desired > current.

Saturation comes from vLLM's own metrics (`vllm:num_requests_running` + `vllm:num_requests_waiting`,
summed over the Deployment's pods and divided by ready replicas), read through CloudWatch Metrics
Insights from the namespace the CloudWatch agent scrapes them into.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from . import k8s
from .config import MANAGED_TAG, Endpoint, Workload
from .controller import (Action, ConfigureScaling, CreateEndpoint, DeleteEndpoint, RegionObs, SetInstanceCount,
                         SetMinCapacity)

log = logging.getLogger(__name__)

LABEL_MANAGED = "xr.aws/managed-by"
LABEL_WORKLOAD = "xr.aws/workload"
LABEL_VERSION = "xr.aws/model-version"
MANAGED_VALUE = MANAGED_TAG[1]
INSTANCE_TYPE_LABEL = "node.kubernetes.io/instance-type"
CAPACITY_TYPE_LABEL = "karpenter.sh/capacity-type"              # on-demand | spot | reserved (EKS Auto Mode, Karpenter)
HP_GROUP_LABEL = "sagemaker.amazonaws.com/instance-group-name"  # HyperPod node: its instance group
ICE_REASONS = {"InsufficientCapacityError", "InsufficientInstanceCapacity"}
# Karpenter: "insufficient capacity" / InsufficientInstanceCapacity; HyperPod: "do not have sufficient capacity".
ICE_RE = re.compile(r"insufficient\s*(instance\s*)?capacity|InsufficientInstanceCapacity|not have sufficient capacity", re.IGNORECASE)
NODECLAIM_RE = re.compile(r"nodeclaim/([A-Za-z0-9.-]+)")  # Karpenter's "Pod should schedule on: nodeclaim/<name>"
QUOTA_RE = re.compile(r"VcpuLimitExceeded|MaxSpotInstanceCountExceeded|InstanceLimitExceeded|limit\s*exceeded|quota",
                      re.IGNORECASE)
WAITING_FAILED = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError",
                  "InvalidImageName"}
# CloudWatch agent (Prometheus scraping) defaults; override per endpoint with `metrics_namespace`.
DEFAULT_METRICS_NAMESPACE = "ContainerInsights/Prometheus"
RUNNING_METRIC, WAITING_METRIC = "vllm:num_requests_running", "vllm:num_requests_waiting"

_clusters: dict[tuple[str, str, str | None], k8s.Cluster] = {}
_sessions: dict[str | None, Any] = {}


# ---------------------------------------------------------------------- sessions and clusters

def _session(role_arn: str | None):
    """boto3 session: the Lambda's own, or the configured role in the cluster's account."""
    import boto3
    if role_arn not in _sessions:
        if role_arn is None:
            _sessions[None] = boto3.Session()
        else:
            c = boto3.client("sts").assume_role(RoleArn=role_arn, RoleSessionName="xr-overflow")["Credentials"]
            _sessions[role_arn] = boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"],
                                                aws_session_token=c["SessionToken"])
    return _sessions[role_arn]


def cluster(ep: Endpoint) -> k8s.Cluster:
    e = ep.eks
    key = (ep.region, e.cluster, e.role_arn)
    if key not in _clusters:
        _clusters[key] = k8s.connect(_session(e.role_arn), e.cluster, ep.region)
    return _clusters[key]


# ---------------------------------------------------------------------- observe

def observe(w: Workload, ep: Endpoint, now: float) -> RegionObs:
    """One Region's Deployment as a RegionObs. Never raises: an API error is ok=False."""
    e = ep.eks
    try:
        c = cluster(ep)
        dep = c.get("apps/v1", "Deployment", e.namespace, e.deployment)
        if dep is None:
            return RegionObs(ok=True, in_service=False, exists=False, managed=False)
        labels = dep["metadata"].get("labels") or {}
        spec, status = dep.get("spec") or {}, dep.get("status") or {}
        desired = int(spec.get("replicas") or 0)
        ready = int(status.get("readyReplicas") or 0)
        pods = _pods_of(c, e.namespace, dep)
        od_pods = list(pods)
        updating = int(status.get("replicas") or 0) != desired or int(status.get("updatedReplicas") or 0) != desired
        if e.spot_fraction and not e.hyperpod:
            # The Spot half of the Region: a second Deployment pinned to Spot nodes. One Region to the
            # controller: copies, pods and events are summed; its absence (not created yet) is 0 copies.
            spot = c.get("apps/v1", "Deployment", e.namespace, e.spot_name)
            if spot is not None:
                sspec, sstatus = spot.get("spec") or {}, spot.get("status") or {}
                sdesired = int(sspec.get("replicas") or 0)
                sready = int(sstatus.get("readyReplicas") or 0)
                if ((spot.get("metadata") or {}).get("annotations") or {}).get(RETRY_AT) is not None:
                    # A Spot retry on its way: that copy is the probe's, not the Region's, until it serves and
                    # the housekeeping releases an On-Demand copy for it.
                    sdesired, sready = max(sdesired - 1, 0), min(sready, max(sdesired - 1, 0))
                desired += sdesired
                ready += sready
                pods += _pods_of(c, e.namespace, spot)
                updating = updating or int(sstatus.get("replicas") or 0) != sdesired \
                    or int(sstatus.get("updatedReplicas") or 0) != sdesired
        pending = [p for p in pods if (p.get("status") or {}).get("phase") == "Pending"]
        failed_pods = [p for p in pods if _waiting_reason(p) in WAITING_FAILED]
        # A Spot shortage is not the Region's shortage: the Spot fallback moves those copies to On-Demand.
        # Only the On-Demand pods' events count as ICE here.
        ice, quota, reason = _capacity_events(c, e.namespace, od_pods, now, w.settings["ice_lookback_minutes"] * 60)
        if e.hyperpod_instance_group and pending and not ice:
            # HyperPod provisions the node itself; a shortage is an Error event on the cluster, not in Kubernetes.
            # The On-Demand group's shortage is the Region's; the Spot group's is handled by the Spot fallback.
            hp_ice, hp_reason = _hyperpod_capacity_events(ep, now, w.settings["ice_lookback_minutes"] * 60)
            ice, reason = ice or hp_ice, reason or hp_reason
        managed = labels.get(LABEL_MANAGED) == MANAGED_VALUE and labels.get(LABEL_WORKLOAD, w.id) == w.id
        version_ok = not w.model_version or labels.get(LABEL_VERSION) == w.model_version
        itype, mix, capacity = _instance_types(c, pods, e)
        reservation = _reservation_usage(ep) if e.capacity_reservation else None
        if not ep.on_demand:
            desired = max(desired, ep.min)  # a Deployment below its own min is stalled (same rule as SageMaker)
        creating = desired > ready and bool(pending) and not ice and not failed_pods
        return RegionObs(ok=True, in_service=ready >= 1, desired=desired, current=ready, ice_failure=ice,
                         quota_failure=quota, version_ok=version_ok, exists=True, creating=creating,
                         failed=bool(failed_pods) and ready == 0 and ep.on_demand,
                         deleting=bool(dep["metadata"].get("deletionTimestamp")), managed=managed,
                         updating=updating,
                         failure_reason=reason or (_waiting_reason(failed_pods[0]) if failed_pods else None),
                         instance_type=itype, instance_mix=mix, capacity_mix=capacity, reservation=reservation)
    except Exception:  # one Region failing must not hide the others
        log.exception("observe failed for workload=%s region=%s (eks)", w.id, ep.region)
        return RegionObs(ok=False, in_service=False)


def _reservation_usage(ep: Endpoint, ec2=None) -> tuple[int, int] | None:
    """(in use, total) of the EC2 capacity reservation the config names for this Region, for the dashboard
    and the metrics. Best effort: an unreadable or ended reservation reads as None."""
    e = ep.eks
    try:
        client = ec2 or _session(e.role_arn).client("ec2", region_name=ep.region)
        r = client.describe_capacity_reservations(CapacityReservationIds=[e.capacity_reservation])["CapacityReservations"]
        if not r or r[0].get("State") != "active":
            return None
        total = int(r[0]["TotalInstanceCount"])
        return total - int(r[0]["AvailableInstanceCount"]), total
    except Exception as err:  # noqa: BLE001
        log.warning("capacity reservation %s unreadable (%s)", e.capacity_reservation, err)
        return None


def _pods_of(c: k8s.Cluster, namespace: str, dep: Mapping[str, Any]) -> list[dict]:
    selector = ((dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    if not selector:
        return []
    return c.list("v1", "Pod", namespace, labelSelector=",".join(f"{k}={v}" for k, v in selector.items()))


def _waiting_reason(pod: Mapping[str, Any]) -> str | None:
    for cs in (pod.get("status") or {}).get("containerStatuses") or []:
        waiting = (cs.get("state") or {}).get("waiting")
        if waiting:
            return waiting.get("reason")
    return None


def _capacity_events(c: k8s.Cluster, namespace: str, pods: list[dict], now: float, lookback: float):
    """ICE/quota Warning events on the Deployment's pods (namespace) or on NodeClaims (cluster-wide,
    recorded in the default namespace) younger than `lookback`. Returns (ice, quota, reason)."""
    names = {p["metadata"]["name"] for p in pods}
    try:
        events = c.list("v1", "Event", namespace)
        events += c.list("v1", "Event", "default", fieldSelector="type=Warning,involvedObject.kind=NodeClaim")
    except k8s.ApiError as e:
        log.warning("events unreadable (%s); capacity errors not detected this poll", e)
        return False, False, None
    # Only the NodeClaims nominated for these pods count: a NodeClaim event is cluster-wide, and one
    # left by an earlier attempt (or by another Deployment) must not fail this one (round 18, fix 37).
    claims = {m.group(1) for ev in events
              if ev.get("reason") == "Nominated" and (ev.get("involvedObject") or {}).get("name") in names
              for m in NODECLAIM_RE.finditer(ev.get("message") or "")}
    ice = quota = False
    reason = None
    for ev in events:
        if ev.get("type") != "Warning":
            continue
        obj = ev.get("involvedObject") or {}
        if obj.get("kind") == "Pod" and obj.get("name") not in names:
            continue
        if obj.get("kind") == "NodeClaim" and obj.get("name") not in claims:
            continue
        t = ev.get("lastTimestamp") or ev.get("eventTime") or (ev.get("series") or {}).get("lastObservedTime") \
            or ev.get("firstTimestamp")
        if not t or now - _ts(t) > lookback:
            continue
        text = f"{ev.get('reason', '')} {ev.get('message', '')}"
        if ev.get("reason") in ICE_REASONS or ICE_RE.search(text):
            ice, reason = True, reason or text[:300]
        elif QUOTA_RE.search(text):
            quota, reason = True, reason or text[:300]
    return ice, quota, reason


def _hyperpod_capacity_events(ep: Endpoint, now: float, lookback: float, sagemaker=None,
                              group: str | None = None) -> tuple[bool, str | None]:
    """Error events on the HyperPod instance group younger than `lookback` that say the instance could not be
    provisioned for lack of capacity (round 20: "We currently do not have sufficient capacity to launch new
    ml.g5.xlarge instances"). Returns (ice, reason); unreadable events are not ICE."""
    e = ep.eks
    try:
        sm = sagemaker or _session(e.role_arn).client("sagemaker", region_name=ep.region)
        after = datetime.fromtimestamp(now - lookback, tz=timezone.utc)
        r = sm.list_cluster_events(ClusterName=e.hyperpod_cluster, InstanceGroupName=group or e.hyperpod_instance_group,
                                   EventTimeAfter=after, ResourceType="Instance", MaxResults=50)
    except Exception as err:  # noqa: BLE001
        log.warning("hyperpod cluster events unreadable (%s); capacity errors not detected this poll", err)
        return False, None
    for ev in r.get("Events", []):
        text = ev.get("Description") or ""
        if ev.get("EventLevel") == "Error" and ICE_RE.search(text):
            return True, text[:300]
        if ev.get("EventLevel") == "Error" and "Failed to provision" in text:
            try:  # the capacity message is in the event's details
                d = sm.describe_cluster_event(ClusterName=e.hyperpod_cluster, EventId=ev["EventId"])
                msg = str(((d.get("EventDetails") or {}).get("EventMetadata") or {}).get("Instance", {}).get("FailureMessage", ""))
                if ICE_RE.search(msg):
                    return True, msg[:300]
            except Exception:  # noqa: BLE001
                pass
    return False, None


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _instance_types(c: k8s.Cluster, pods: list[dict], e=None) -> tuple[str | None, tuple[tuple[str, int], ...],
                                                                       tuple[tuple[str, int], ...]]:
    """(most common instance type, (type, running pods) per type, (capacity type, running pods) per capacity
    type) from the nodes the running pods sit on. Capacity type is Karpenter's label on EKS; on HyperPod the
    node's instance group tells Spot from On-Demand (the Spot group is in the config)."""
    counts: dict[str, int] = {}
    capacity: dict[str, int] = {}
    nodes: dict[str, dict] = {}
    for p in pods:
        node = (p.get("spec") or {}).get("nodeName")
        if not node or (p.get("status") or {}).get("phase") != "Running":
            continue
        if node not in nodes:
            nodes[node] = c.get("v1", "Node", None, node) or {}
        labels = (nodes[node].get("metadata") or {}).get("labels", {})
        t = labels.get(INSTANCE_TYPE_LABEL)
        if t:
            counts[t] = counts.get(t, 0) + 1
        kind = labels.get(CAPACITY_TYPE_LABEL)
        if kind is None and e is not None and labels.get(HP_GROUP_LABEL):
            kind = "spot" if labels.get(HP_GROUP_LABEL) == e.hyperpod_spot_instance_group else "on-demand"
        if kind:
            capacity[kind] = capacity.get(kind, 0) + 1
    if not counts:
        return None, (), tuple(sorted(capacity.items()))
    first = max(counts, key=counts.get)
    return first, tuple(sorted(counts.items())), tuple(sorted(capacity.items()))


# ---------------------------------------------------------------------- saturation

def concurrency(w: Workload, ep: Endpoint, ready: int, cloudwatch: Any = None) -> float | None:
    """Running + waiting requests per ready replica, averaged over the saturation window.

    The vLLM gauges reach CloudWatch through the CloudWatch agent's Prometheus scraping (EMF, namespace
    ContainerInsights/Prometheus, one series per pod with dimensions ClusterName, Namespace, PodName).
    Metrics Insights returns one series per pod (GROUP BY PodName); each is averaged over the window and
    the pods are summed, so the scrape interval does not inflate the total."""
    e, sat = ep.eks, w.saturation
    if ready < 1:
        return None
    ns = DEFAULT_METRICS_NAMESPACE
    where = f"ClusterName = '{e.cluster}' AND Namespace = '{e.namespace}'"
    end = datetime.now(timezone.utc)
    keep = max(1, sat.window_seconds // 60)
    cw = cloudwatch or _session(None).client("cloudwatch", region_name=ep.region)
    totals: dict[str, float | None] = {}
    for metric in (RUNNING_METRIC, WAITING_METRIC):
        # One Metrics Insights query per GetMetricData call (the API allows no more).
        # CloudWatch Metrics Insights, not SQL: the metric and namespace names come from this module and the
        # config (validated identifiers), the WHERE clause from _insights_where.
        expression = " ".join(("SELECT", "AVG(\"" + metric + "\")", "FROM", "SCHEMA(\"" + ns + "\", ClusterName, Namespace, PodName)",
                               "WHERE", where, "GROUP BY PodName"))
        query = {"Id": "m", "ReturnData": True, "Period": 60, "Expression": expression}
        try:
            r = cw.get_metric_data(MetricDataQueries=[query], StartTime=end.timestamp() - sat.window_seconds - 180,
                                   EndTime=end, ScanBy="TimestampDescending")
        except Exception:
            log.exception("workload=%s region=%s concurrency read failed (eks)", w.id, ep.region)
            return None
        total, seen = 0.0, False
        for res in r["MetricDataResults"]:
            values = (res.get("Values") or [])[:keep]
            if values:
                total += sum(values) / len(values)
                seen = True
        totals[metric] = total if seen else None
    if totals[RUNNING_METRIC] is None:
        return None
    return (totals[RUNNING_METRIC] + (totals[WAITING_METRIC] or 0.0)) / ready


# ---------------------------------------------------------------------- apply

def apply(w: Workload, ep: Endpoint, a: Action) -> None:
    """One action on one Region. Raises on failure; the caller records it for the next poll."""
    e, c = ep.eks, cluster(ep)
    if isinstance(a, SetMinCapacity):
        if e.hyperpod_instance_group and a.min >= 1:
            _scale_instance_group(ep, a.min, workload=w.id)  # the node first: the pod below would otherwise wait on nothing
        if e.hyperpod:
            _hyperpod_scale(c, e, a.min)
        else:
            _scale_split(w, c, ep, a.min)
        if e.node_pool:
            _scale_node_pool(c, e.node_pool, a.min)
        if e.hyperpod_instance_group and a.min == 0:
            _scale_instance_group(ep, 0, workload=w.id)
    elif isinstance(a, SetInstanceCount):
        _scale_split(w, c, ep, a.count)
    elif isinstance(a, CreateEndpoint):
        create_on_demand(w, ep)
    elif isinstance(a, DeleteEndpoint):
        delete_on_demand(w, ep)
    elif isinstance(a, ConfigureScaling):
        pass  # autoscaling of an EKS Deployment is the cluster's HPA/KEDA; nothing to register here


def _scale_split(w: Workload, c: k8s.Cluster, ep: Endpoint, copies: int, on_demand: int | None = None) -> None:
    """Scale the Region's copies: all on the one Deployment without Spot, otherwise split between the
    On-Demand Deployment and the Spot one (floor(copies * spot_fraction) on Spot). A Spot Deployment that
    does not exist yet is created from the blueprint, pinned to Spot nodes; `on_demand` overrides the split
    (the Spot fallback)."""
    e = ep.eks
    if not e.spot_fraction:
        c.scale(e.namespace, e.deployment, copies)
        return
    od, spot = e.split(copies) if on_demand is None else (on_demand, copies - on_demand)
    c.scale(e.namespace, e.deployment, od)
    twin = c.get("apps/v1", "Deployment", e.namespace, e.spot_name)
    if twin is not None and ((twin.get("metadata") or {}).get("annotations") or {}).get(RETRY_AT) is not None:
        c.merge_patch("apps/v1", "Deployment", e.namespace, e.spot_name,
                      {"metadata": {"annotations": {RETRY_AT: None}}})  # the split just set supersedes the probe
    if twin is None:
        if spot == 0:
            return
        if w.eks_blueprint is None:
            raise PermissionError(f"{e.namespace}/{e.spot_name} does not exist and the workload has no eks_blueprint to create it")
        for o in render_manifest(w, ep, replicas=spot, name=e.spot_name, capacity_types=("spot",)):
            c.apply(o)
        log.info("workload=%s applied %s/%s on Spot (%d replicas)", w.id, e.namespace, e.spot_name, spot)
    else:
        c.scale(e.namespace, e.spot_name, spot)


FALLBACK_AT = "xr.aws/spot-fallback-at"  # annotation (EKS twin) / tag (HyperPod cluster): unix time of the last fallback
RETRY_AT = "xr.aws/spot-retry-at"  # same places: a retry copy is on its way and On-Demand has not been lowered for it yet


def spot_fallback(w: Workload, ep: Endpoint, now: float, dry_run: bool) -> str | None:
    """Spot housekeeping for one Region, every poll, in two directions. Down: Spot copies that stay Pending
    for spot_fallback_minutes are moved to On-Demand (the Spot Deployment, or the HyperPod Spot group, is
    lowered to what it managed to start, the difference added to the On-Demand side) and the time is
    recorded on the cluster side. Up: spot_retry_minutes after the last fallback, while the Region holds fewer
    Spot copies than its share says, one Spot copy is added (`SpotRetry`) with On-Demand left as it is; once
    that copy serves, one On-Demand copy is released (a second `SpotRetry` line); a Spot pool still short
    leaves it Pending and the next fallback drops it, On-Demand untouched. So a retry never costs serving
    capacity (round 25: the earlier swap killed the On-Demand copy first and the Region sat a copy short for
    the whole model load). Per Region: a Region whose Spot came back returns to its share while another stays
    On-Demand. Returns the action line when something moved (None otherwise)."""
    e = ep.eks
    if not e.spot_fraction:
        return None
    try:
        if e.hyperpod:
            return _hyperpod_spot_fallback(w, ep, now, dry_run) or _hyperpod_spot_retry(w, ep, now, dry_run)
        c = cluster(ep)
        spot = c.get("apps/v1", "Deployment", e.namespace, e.spot_name)
        if spot is None:
            return None
        sdesired = int((spot.get("spec") or {}).get("replicas") or 0)
        sready = int((spot.get("status") or {}).get("readyReplicas") or 0)
        od = c.get("apps/v1", "Deployment", e.namespace, e.deployment) or {}
        odesired = int((od.get("spec") or {}).get("replicas") or 0)
        ann = (spot.get("metadata") or {}).get("annotations") or {}
        probing = ann.get(RETRY_AT) is not None
        if sdesired > sready:
            pods = _pods_of(c, e.namespace, spot)
            stuck = [p for p in pods if (p.get("status") or {}).get("phase") == "Pending"
                     and now - _ts(p["metadata"]["creationTimestamp"]) >= e.spot_fallback_minutes * 60]
            if stuck:
                moved = min(len(stuck), sdesired - sready)
                new_od = odesired if probing else odesired + moved  # a probe never lowered On-Demand: nothing to give back
                line = (f"workload={w.id} region={ep.region} SpotFallback(spot={sdesired}->{sdesired - moved}, "
                        f"on_demand={odesired}->{new_od}, reason='{moved} Spot cop{'y' if moved == 1 else 'ies'} "
                        f"pending for {e.spot_fallback_minutes:g} min{', retry dropped' if probing else ''}')")
                if dry_run:
                    log.info("%s (dry run)", line)
                    return line
                c.merge_patch("apps/v1", "Deployment", e.namespace, e.spot_name,
                              {"metadata": {"annotations": {FALLBACK_AT: str(int(now)), RETRY_AT: None}}})
                c.scale(e.namespace, e.spot_name, sdesired - moved)
                if new_od != odesired:
                    c.scale(e.namespace, e.deployment, new_od)
                log.info(line)
                return line
            return None  # Spot copies on their way: neither direction
        if probing:
            # The retry copy serves: release the On-Demand copy it stands in for.
            if odesired <= 0:
                c.merge_patch("apps/v1", "Deployment", e.namespace, e.spot_name, {"metadata": {"annotations": {RETRY_AT: None}}})
                return None
            line = (f"workload={w.id} region={ep.region} SpotRetry(spot={sdesired} serving, "
                    f"on_demand={odesired}->{odesired - 1}, reason='the Spot copy is ready; one On-Demand copy released')")
            if dry_run:
                log.info("%s (dry run)", line)
                return line
            c.merge_patch("apps/v1", "Deployment", e.namespace, e.spot_name, {"metadata": {"annotations": {RETRY_AT: None}}})
            c.scale(e.namespace, e.deployment, odesired - 1)
            log.info(line)
            return line
        # Up: a share short of what the config says, long enough after the last fallback: one more Spot copy,
        # On-Demand kept until it serves. Set spot_retry_minutes = 0 to never retry.
        want_od, want_spot = e.split(odesired + sdesired)
        last = ann.get(FALLBACK_AT)
        if not e.spot_retry_minutes or sdesired >= want_spot or odesired <= want_od or not last:
            return None
        if now - float(last) < e.spot_retry_minutes * 60:
            return None
        line = (f"workload={w.id} region={ep.region} SpotRetry(spot={sdesired}->{sdesired + 1}, "
                f"on_demand={odesired} kept until it serves, reason='{e.spot_retry_minutes:g} min since the last fallback')")
        if dry_run:
            log.info("%s (dry run)", line)
            return line
        c.merge_patch("apps/v1", "Deployment", e.namespace, e.spot_name,
                      {"metadata": {"annotations": {FALLBACK_AT: str(int(now)), RETRY_AT: str(int(now))}}})  # the clock restarts either way
        c.scale(e.namespace, e.spot_name, sdesired + 1)
        log.info(line)
        return line
    except Exception as err:  # noqa: BLE001 - best effort, the next poll tries again
        log.warning("workload=%s region=%s spot housekeeping skipped: %s", w.id, ep.region, err)
        return None


def _scale_node_pool(c: k8s.Cluster, name: str, replicas: int) -> None:
    """Static Karpenter NodePool (`spec.replicas`): a warm node for the next pod. Best effort: the
    Deployment change is the one that matters; a cluster without static pools logs and continues."""
    try:
        c.merge_patch("karpenter.sh/v1", "NodePool", None, name, {"spec": {"replicas": int(replicas)}})
    except k8s.ApiError as err:
        log.warning("nodepool %s not scaled to %d: %s", name, replicas, err)


def _scale_instance_group(ep: Endpoint, count: int, sagemaker=None, workload: str = "",
                          on_demand: int | None = None) -> None:
    """HyperPod adds nodes only up to an instance group's target count; a standby group at 0 would leave
    the pre-warmed pod Pending forever. UpdateCluster takes the full group list, so every group is sent back
    as described with only the target groups' InstanceCount changed. With a Spot group configured the count
    is split (floor(count * spot_fraction) on the Spot group; `on_demand` overrides, for the fallback).
    Best effort, like the NodePool: an update already in progress is logged and left to the next poll."""
    e = ep.eks
    sm = sagemaker or _session(e.role_arn).client("sagemaker", region_name=ep.region)
    if e.hyperpod_spot_instance_group:
        od, spot = e.split(count) if on_demand is None else (on_demand, count - on_demand)
        targets = {e.hyperpod_instance_group: od, e.hyperpod_spot_instance_group: spot}
    else:
        targets = {e.hyperpod_instance_group: int(count)}
    try:
        desc = sm.describe_cluster(ClusterName=e.hyperpod_cluster)
        by_name = {g["InstanceGroupName"]: g for g in desc["InstanceGroups"]}
        missing = [g for g in targets if g not in by_name]
        if missing:
            log.warning("hyperpod cluster %s has no instance group %s", e.hyperpod_cluster, ", ".join(missing))
            return
        if all(int(by_name[g]["TargetCount"]) == int(n) for g, n in targets.items()):
            return
        groups = [_group_spec(g, int(targets.get(g["InstanceGroupName"], g["TargetCount"]))) for g in desc["InstanceGroups"]]
        try:
            sm.update_cluster(ClusterName=e.hyperpod_cluster, InstanceGroups=groups)
        except Exception as err:  # noqa: BLE001
            # One UpdateCluster carries both groups: a Spot quota at 0 ("ml.g5.xlarge for cluster spot instance
            # usage") would otherwise deny the On-Demand half too. Put everything On-Demand and say so.
            spot_group = e.hyperpod_spot_instance_group
            if not (spot_group and targets.get(spot_group) and "ResourceLimitExceeded" in type(err).__name__ + str(err)):
                raise
            log.warning("workload=%s region=%s SpotFallback(spot=%s->0, on_demand=%s->%s, reason='quota: %s')",
                        workload, ep.region, targets[spot_group], targets[e.hyperpod_instance_group], count, str(err)[:160])
            targets = {e.hyperpod_instance_group: int(count), spot_group: 0}
            for spec in groups:
                if spec["InstanceGroupName"] in targets:
                    spec["InstanceCount"] = targets[spec["InstanceGroupName"]]
            sm.update_cluster(ClusterName=e.hyperpod_cluster, InstanceGroups=groups)
        # Shaped like the other action lines so the dashboard's Decisions tab lists it.
        for g, n in targets.items():
            if int(by_name[g]["TargetCount"]) != int(n):
                log.info("workload=%s region=%s ScaleInstanceGroup(cluster=%r, group=%r, count=%s) from %s",
                         workload, ep.region, e.hyperpod_cluster, g, n, by_name[g]["TargetCount"])
    except Exception as err:  # noqa: BLE001 - best effort, the Deployment change is the one that matters
        # Shaped like a failed action so the dashboard's Decisions tab shows it: a pod with no node to come
        # (round 22: a denied UpdateCluster left the pre-warmed pod Pending with nothing on the page).
        log.warning("workload=%s region=%s action failed: ScaleInstanceGroup(cluster=%r, groups=%r): %s",
                    workload, ep.region, e.hyperpod_cluster, targets, err)


def _hyperpod_spot_fallback(w: Workload, ep: Endpoint, now: float, dry_run: bool, sagemaker=None) -> str | None:
    """HyperPod: a Spot group short of its target for spot_fallback_minutes (CurrentCount < TargetCount and a
    capacity Error event on that group within the window, or the group just short that long) hands the
    shortfall to the On-Demand group: the Spot target is lowered to what it has, the On-Demand target raised
    by the difference. The total the controller asked for is kept. A shortfall that is a retry's probe node
    is simply dropped: the On-Demand group was never lowered for it."""
    e = ep.eks
    sm = sagemaker or _session(e.role_arn).client("sagemaker", region_name=ep.region)
    desc = sm.describe_cluster(ClusterName=e.hyperpod_cluster)
    by_name = {g["InstanceGroupName"]: g for g in desc["InstanceGroups"]}
    spot, od = by_name.get(e.hyperpod_spot_instance_group), by_name.get(e.hyperpod_instance_group)
    if not spot or not od:
        return None
    short = int(spot["TargetCount"]) - int(spot["CurrentCount"])
    if short <= 0:
        return None
    ice, reason = _hyperpod_capacity_events(ep, now, e.spot_fallback_minutes * 60, sagemaker=sm,
                                            group=e.hyperpod_spot_instance_group)
    if not ice:
        return None
    probing = RETRY_AT in _cluster_tags(sm, desc["ClusterArn"])
    new_od = int(od["TargetCount"]) if probing else int(od["TargetCount"]) + short
    total = new_od + int(spot["CurrentCount"])
    line = (f"workload={w.id} region={ep.region} SpotFallback(spot={spot['TargetCount']}->{spot['CurrentCount']}, "
            f"on_demand={od['TargetCount']}->{new_od}, reason='{(reason or 'Spot capacity')[:120]}"
            f"{'; retry dropped' if probing else ''}')")
    if dry_run:
        log.info("%s (dry run)", line)
        return line
    _set_tags(sm, desc["ClusterArn"], {FALLBACK_AT: str(int(now))}, remove=[RETRY_AT])
    _scale_instance_group(ep, total, sagemaker=sm, workload=w.id, on_demand=new_od)
    log.info(line)
    return line


def _cluster_tags(sm, cluster_arn: str) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in sm.list_tags(ResourceArn=cluster_arn).get("Tags", [])}


def _set_tags(sm, cluster_arn: str, tags: Mapping[str, str], remove: Sequence[str] = ()) -> None:
    """The Spot clock lives in tags on the HyperPod cluster so a controller restart does not forget it."""
    try:
        if tags:
            sm.add_tags(ResourceArn=cluster_arn, Tags=[{"Key": k, "Value": v} for k, v in tags.items()])
        if remove:
            sm.delete_tags(ResourceArn=cluster_arn, TagKeys=list(remove))
    except Exception as err:  # noqa: BLE001
        log.warning("hyperpod spot marker not recorded (%s); the Spot retry may misstep", err)


def _hyperpod_spot_retry(w: Workload, ep: Endpoint, now: float, dry_run: bool, sagemaker=None) -> str | None:
    """The HyperPod mirror of the EKS retry, in two steps. Start: spot_retry_minutes after the last fallback
    (a tag on the cluster), with the Spot group below its share and every node it asked for present, the Spot
    group is raised by one, the On-Demand group kept. Settle: once that node is present (CurrentCount back at
    TargetCount) the On-Demand group gives one node back and the total is as before. A Spot shortage in
    between shows as a capacity event within minutes and the fallback drops the probe."""
    e = ep.eks
    if not e.spot_retry_minutes:
        return None
    sm = sagemaker or _session(e.role_arn).client("sagemaker", region_name=ep.region)
    desc = sm.describe_cluster(ClusterName=e.hyperpod_cluster)
    by_name = {g["InstanceGroupName"]: g for g in desc["InstanceGroups"]}
    spot, od = by_name.get(e.hyperpod_spot_instance_group), by_name.get(e.hyperpod_instance_group)
    if not spot or not od or int(spot["CurrentCount"]) < int(spot["TargetCount"]):
        return None
    tags = _cluster_tags(sm, desc["ClusterArn"])
    stc, otc = int(spot["TargetCount"]), int(od["TargetCount"])
    if RETRY_AT in tags:
        if otc <= 0:
            _set_tags(sm, desc["ClusterArn"], {}, remove=[RETRY_AT])
            return None
        line = (f"workload={w.id} region={ep.region} SpotRetry(spot={stc} present, on_demand={otc}->{otc - 1}, "
                f"reason='the Spot node is up; one On-Demand node released')")
        if dry_run:
            log.info("%s (dry run)", line)
            return line
        _set_tags(sm, desc["ClusterArn"], {}, remove=[RETRY_AT])
        _scale_instance_group(ep, stc + otc - 1, sagemaker=sm, workload=w.id, on_demand=otc - 1)
        log.info(line)
        return line
    want_od, want_spot = e.split(stc + otc)
    if stc >= want_spot or otc <= want_od:
        return None
    last = tags.get(FALLBACK_AT)
    if not last or now - float(last) < e.spot_retry_minutes * 60:
        return None
    line = (f"workload={w.id} region={ep.region} SpotRetry(spot={stc}->{stc + 1}, "
            f"on_demand={otc} kept until it is up, reason='{e.spot_retry_minutes:g} min since the last fallback')")
    if dry_run:
        log.info("%s (dry run)", line)
        return line
    _set_tags(sm, desc["ClusterArn"], {FALLBACK_AT: str(int(now)), RETRY_AT: str(int(now))})
    _scale_instance_group(ep, stc + otc + 1, sagemaker=sm, workload=w.id, on_demand=otc)
    log.info(line)
    return line


def prepare_hyperpod(ep: Endpoint, sagemaker=None, dry_run: bool = False) -> list[str]:
    """Make a HyperPod cluster ready for the controller's groups: the GPU groups named in the config carry the
    sample's taint (new nodes come tainted; the model's config tolerates it), and the report says what else
    to check (pod room on the system nodes). Returns the lines of what changed or would change."""
    e = ep.eks
    sm = sagemaker or _session(e.role_arn).client("sagemaker", region_name=ep.region)
    desc = sm.describe_cluster(ClusterName=e.hyperpod_cluster)
    gpu_groups = {g for g in (e.hyperpod_instance_group, e.hyperpod_spot_instance_group) if g}
    out: list[str] = []
    groups, changed = [], False
    for g in desc["InstanceGroups"]:
        spec = _group_spec(g, int(g["TargetCount"]))
        if g["InstanceGroupName"] in gpu_groups:
            taints = list((spec.get("KubernetesConfig") or {}).get("Taints") or [])
            if not any(t.get("Key") == GPU_TAINT["Key"] for t in taints):
                taints.append(dict(GPU_TAINT))
                spec.setdefault("KubernetesConfig", {})["Taints"] = taints
                changed = True
                out.append(f"{e.hyperpod_cluster}/{g['InstanceGroupName']}: taint {GPU_TAINT['Key']}={GPU_TAINT['Value']}:"
                           f"{GPU_TAINT['Effect']} added (applies to nodes created from now on)")
            else:
                out.append(f"{e.hyperpod_cluster}/{g['InstanceGroupName']}: taint already set")
        groups.append(spec)
    missing = gpu_groups - {g["InstanceGroupName"] for g in desc["InstanceGroups"]}
    for g in sorted(missing):
        out.append(f"{e.hyperpod_cluster}: instance group '{g}' not found")
    if changed and not dry_run:
        sm.update_cluster(ClusterName=e.hyperpod_cluster, InstanceGroups=groups)
    return out


def hyperpod_group_advice(ep: Endpoint, sagemaker=None) -> list[str]:
    """Warnings about the instance groups the controller scales: a group of one instance type has one pool to
    draw on (round 20: 8 attempts over 30 minutes for a g5.xlarge in eu-north-1); a flexible group with
    InstanceRequirements.InstanceTypes in priority order falls back by itself. Spot groups must be Spot."""
    e = ep.eks
    out: list[str] = []
    sm = sagemaker or _session(e.role_arn).client("sagemaker", region_name=ep.region)
    desc = sm.describe_cluster(ClusterName=e.hyperpod_cluster)
    by_name = {g["InstanceGroupName"]: g for g in desc["InstanceGroups"]}
    if desc.get("NodeProvisioningMode") != "Continuous" and e.hyperpod_spot_instance_group:
        out.append(f"HyperPod cluster {e.hyperpod_cluster} is not in Continuous provisioning mode, which Spot groups need")
    for name, kind in ((e.hyperpod_instance_group, "On-Demand"), (e.hyperpod_spot_instance_group, "Spot")):
        g = by_name.get(name) if name else None
        if not g:
            continue
        cap = "Spot" if "Spot" in (g.get("CapacityRequirements") or {}) else "On-Demand"
        if cap != kind:
            out.append(f"instance group {name} is {cap} capacity but configured as the {kind} group")
        types = ((g.get("InstanceRequirements") or {}).get("DesiredInstanceTypes") or
                 (g.get("InstanceRequirements") or {}).get("InstanceTypes") or [])
        if not types and g.get("InstanceType"):
            out.append(f"instance group {name} has one instance type ({g['InstanceType']}); a flexible group "
                       "(InstanceRequirements.InstanceTypes in priority order) would fall back to another type when "
                       "that one is short")
    return out


def hyperpod_readiness(ep: Endpoint, c: "k8s.Cluster") -> list[str]:
    """Warnings about a HyperPod cluster's readiness for the controller's pre-warm: the model's
    InferenceEndpointConfig must tolerate the GPU taint when the groups carry it, and the nodes the
    helpers can use must have pod slots left (HyperPod nodes hold 14 pods on one ENI)."""
    e = ep.eks
    out: list[str] = []
    iec = c.get(HYPERPOD_API, HYPERPOD_KIND, e.namespace, e.deployment)
    if iec is not None:
        tol = ((iec.get("spec") or {}).get("kubernetes") or {}).get("tolerations") or []
        if not any(t.get("key") == GPU_TAINT["Key"] for t in tol):
            out.append(f"InferenceEndpointConfig {e.namespace}/{e.deployment} has no toleration for {GPU_TAINT['Key']}; "
                       "with the taint on the GPU groups (eks_access prepare-hyperpod) its pods would stay Pending. "
                       "Add {key: nvidia.com/gpu, operator: Exists, effect: NoSchedule} under spec.kubernetes.tolerations")
    try:
        nodes = c.list("v1", "Node", None)
        pods = c.list("v1", "Pod", None)
    except k8s.ApiError:
        return out
    per_node: dict[str, int] = {}
    for p in pods:
        n = (p.get("spec") or {}).get("nodeName")
        if n and (p.get("status") or {}).get("phase") in ("Running", "Pending"):
            per_node[n] = per_node.get(n, 0) + 1
    full = []
    for n in nodes:
        labels = (n.get("metadata") or {}).get("labels") or {}
        if labels.get(HP_GROUP_LABEL) in (e.hyperpod_instance_group, e.hyperpod_spot_instance_group):
            continue  # GPU nodes are the controller's; the question is where the helpers go
        cap = int(((n.get("status") or {}).get("allocatable") or {}).get("pods") or 0)
        used = per_node.get((n.get("metadata") or {}).get("name"), 0)
        if cap and used >= cap:
            full.append((n["metadata"]["name"], used, cap))
    if full and len(full) == sum(1 for n in nodes if ((n.get("metadata") or {}).get("labels") or {}).get(HP_GROUP_LABEL)
                                 not in (e.hyperpod_instance_group, e.hyperpod_spot_instance_group)):
        out.append(f"every non-GPU node is at its pod limit ({', '.join(f'{n} {u}/{cap}' for n, u, cap in full)}): the "
                   "cluster's helper pods will land on the next GPU node and fill it before the model pod; add a "
                   "system node (HyperPod nodes hold 14 pods each)")
    return out


def _group_spec(g: Mapping[str, Any], count: int) -> dict[str, Any]:
    """An instance group as DescribeCluster returns it, in the shape UpdateCluster accepts: the spec keys only,
    TargetCount as InstanceCount, KubernetesConfig's Current*/Desired* pairs folded back to Labels/Taints
    (round 24: a group with taints came back as {CurrentTaints, DesiredTaints, ...} and the release's
    UpdateCluster failed parameter validation), and a flexible group's InstanceRequirements folded back to
    {InstanceTypes} the same way."""
    spec = {k: g[k] for k in _GROUP_SPEC_KEYS if k in g}
    spec["InstanceCount"] = int(count)
    ir = spec.get("InstanceRequirements")
    if isinstance(ir, Mapping) and ("DesiredInstanceTypes" in ir or "CurrentInstanceTypes" in ir):
        # A flexible group (several instance types in priority order) is described with Current/Desired lists;
        # UpdateCluster wants {InstanceTypes: [...]}, and never InstanceType next to it.
        types = ir.get("DesiredInstanceTypes") or ir.get("CurrentInstanceTypes") or []
        spec["InstanceRequirements"] = {"InstanceTypes": list(types)}
        spec.pop("InstanceType", None)
    kc = spec.get("KubernetesConfig")
    if isinstance(kc, Mapping) and any(k in kc for k in ("DesiredLabels", "DesiredTaints", "CurrentLabels", "CurrentTaints")):
        folded: dict[str, Any] = {}
        labels = kc.get("DesiredLabels", kc.get("CurrentLabels"))
        taints = kc.get("DesiredTaints", kc.get("CurrentTaints"))
        if labels:
            folded["Labels"] = dict(labels)
        if taints:
            folded["Taints"] = [{k: t[k] for k in ("Key", "Value", "Effect") if k in t} for t in taints]
        if folded:
            spec["KubernetesConfig"] = folded
        else:
            spec.pop("KubernetesConfig")
    return spec


# DescribeCluster fields that UpdateCluster accepts back (TargetCount becomes InstanceCount above).
_GROUP_SPEC_KEYS = ("InstanceGroupName", "InstanceType", "InstanceRequirements", "LifeCycleConfig", "ExecutionRole",
                    "ThreadsPerCore", "InstanceStorageConfigs", "OnStartDeepHealthChecks", "TrainingPlanArn",
                    "OverrideVpcConfig", "ScheduledUpdateConfig", "AutoPatchConfig", "KubernetesConfig",
                    "CapacityRequirements", "NetworkInterface")

# The taint the sample puts on HyperPod GPU instance groups (KubernetesConfig.Taints) so the cluster's helper
# pods (KEDA, monitoring, CloudWatch controllers) do not fill a fresh GPU node's 14 pod slots before the model
# pod arrives (rounds 19 and 24). The key is nvidia.com/gpu on purpose: HyperPod's NVIDIA device plugin
# daemonset tolerates only that key (plus its health taint), and a GPU node it cannot run on advertises no
# GPU (round 25: a custom key left the model pod with "Insufficient nvidia.com/gpu"). vLLM pods already
# tolerate nvidia.com/gpu with operator Exists; the model's InferenceEndpointConfig says so in
# spec.kubernetes.tolerations.
GPU_TAINT = {"Key": "nvidia.com/gpu", "Value": "model", "Effect": "NoSchedule"}
HYPERPOD_API = "inference.sagemaker.aws.amazon.com/v1"
HYPERPOD_KIND = "InferenceEndpointConfig"  # the operator reconciles v1; it has the standard /scale subresource


def _hyperpod_scale(c: k8s.Cluster, e, replicas: int) -> None:
    """A HyperPod model is owned by its InferenceEndpointConfig (named like the Deployment the operator
    creates for it). Round 19 measured the operator (v3.x, December 2026): it applies `spec.replicas`
    only when it creates the Deployment ("No changes to InferenceEndpointConfig CR" on a later scale),
    and it does not revert a direct scale of its Deployment. So the Deployment is scaled directly, as
    on plain EKS, and the config's scale subresource is patched as well so the recorded intent matches
    (and an operator that does reconcile it agrees). If the config has an autoScalingSpec, KEDA is
    paused at the requested count (autoscaling.keda.sh/paused-replicas on the operator's ScaledObject)
    while a pre-warm holds, and released again on scale to 0."""
    c.scale(e.namespace, e.deployment, replicas)
    try:
        c.request("PATCH", k8s.resource_path(HYPERPOD_API, HYPERPOD_KIND, e.namespace, e.deployment, "scale"),
                  {"spec": {"replicas": int(replicas)}}, content_type="application/merge-patch+json")
    except k8s.ApiError as err:
        log.warning("inferenceendpointconfig %s/%s scale not recorded: %s", e.namespace, e.deployment, err)
    for so in c.list("keda.sh/v1alpha1", "ScaledObject", e.namespace):
        ref = (so.get("spec") or {}).get("scaleTargetRef") or {}
        if ref.get("name") == e.deployment:
            value = str(replicas) if replicas >= 1 else None
            c.merge_patch("keda.sh/v1alpha1", "ScaledObject", e.namespace, so["metadata"]["name"],
                          {"metadata": {"annotations": {"autoscaling.keda.sh/paused-replicas": value}}})


# ---------------------------------------------------------------------- on-demand Deployments

def render_manifest(w: Workload, ep: Endpoint, replicas: int = 1, name: str | None = None,
                    capacity_types: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """The blueprint template as Kubernetes objects, labelled as the controller's own. `name` renders the
    template under another Deployment name (the Spot twin); `capacity_types` pins its pods to nodes of those
    Karpenter capacity types (a required node affinity on karpenter.sh/capacity-type)."""
    b, e = w.eks_blueprint, ep.eks
    with open(b.path or b.manifest, encoding="utf-8") as f:
        text = f.read()
    text = text.replace("{name}", name or e.deployment).replace("{namespace}", e.namespace).replace("{region}", ep.region) \
               .replace("{replicas}", str(replicas)).replace("{workload}", w.id) \
               .replace("{model_version}", w.model_version or "")
    model_arg = b.model_arg(ep.region)
    if model_arg is not None:
        text = text.replace("{model}", model_arg)
    objs = _load_documents(text)
    if b.model_s3:
        for o in objs:
            if o.get("kind") == "Deployment":
                _add_s3_weights(o["spec"]["template"].setdefault("spec", {}), b.s3_source(ep.region), b.model_path)
    for o in objs:
        meta = o.setdefault("metadata", {})
        meta.setdefault("namespace", e.namespace) if o.get("kind") not in k8s._CLUSTER_SCOPED else None
        labels = meta.setdefault("labels", {})
        labels[LABEL_MANAGED], labels[LABEL_WORKLOAD] = MANAGED_VALUE, w.id
        if w.model_version:
            labels[LABEL_VERSION] = w.model_version
        if o.get("kind") == "Deployment":
            # The pods carry the labels too, so a pod-level query can find the controller's own.
            tmpl = o.setdefault("spec", {}).setdefault("template", {}).setdefault("metadata", {}).setdefault("labels", {})
            tmpl[LABEL_MANAGED], tmpl[LABEL_WORKLOAD] = MANAGED_VALUE, w.id
            o["spec"]["replicas"] = replicas
            if capacity_types:
                _pin_capacity(o["spec"]["template"].setdefault("spec", {}), capacity_types)
        if capacity_types and o.get("kind") == "Deployment":
            labels["xr.aws/capacity"] = "-".join(capacity_types)
    return objs


MODEL_VOLUME = "model-weights"
S3_SYNC_IMAGE = "public.ecr.aws/aws-cli/aws-cli:2.33.1"
# The CRT transfer client first (several times faster on a fast volume, round 29). When it fails it prints an
# empty line (seen with missing credentials), so the copy is run again with the default client: that one names
# the cause, and it finishes the copy when the failure was the CRT client's own. sync only fetches what is missing.
S3_SYNC_SCRIPT = (
    'sync() { aws s3 sync "$XR_MODEL_SOURCE" "$XR_MODEL_PATH" --no-progress --only-show-errors; }; '
    'aws configure set default.s3.preferred_transfer_client crt && sync && exit 0; '
    'echo "model-weights: the copy with the CRT transfer client failed, running it again with the default client" >&2; '
    'aws configure set default.s3.preferred_transfer_client classic; sync')


def _add_s3_weights(pod_spec: dict[str, Any], source: str, path: str) -> None:
    """Weights from S3: an init container copies the prefix into an emptyDir mounted at `path` in every
    container, so vLLM starts from a local directory and the image stays any vLLM image. GPU instances keep
    emptyDirs on their NVMe instance store (round 30); elsewhere the node volume sets the speed (docs/eks.md). The pod's service
    account needs s3:GetObject and s3:ListBucket on the bucket (EKS Pod Identity; infra/eks/serving grants it
    for the `model_buckets` context). Alternative without the copy: vLLM's Run:ai Model Streamer, `--model s3://…
    --load-format runai_streamer` (in vllm/vllm-openai since at least v0.34.0; older images need the `vllm[runai]`
    extra); then leave model_s3 unset
    and put the URL in `model`."""
    volumes = pod_spec.setdefault("volumes", [])
    if not any(v.get("name") == MODEL_VOLUME for v in volumes):
        volumes.append({"name": MODEL_VOLUME, "emptyDir": {}})
    mount = {"name": MODEL_VOLUME, "mountPath": path}
    for c in pod_spec.get("containers", []):
        mounts = c.setdefault("volumeMounts", [])
        if not any(m.get("mountPath") == path for m in mounts):
            mounts.append(dict(mount))
    inits = pod_spec.setdefault("initContainers", [])
    if not any(c.get("name") == "model-weights" for c in inits):
        inits.insert(0, {
            "name": "model-weights", "image": S3_SYNC_IMAGE,
            # The CLI's CRT transfer client: 15 GB in 14 s to memory and 20 s to a 1,000 MB/s volume, against 47 s
            # and 86 s with the default client and volume (round 29). Source and destination travel as environment
            # variables, not as shell text.
            "command": ["sh", "-c", S3_SYNC_SCRIPT],
            # HOME for the CLI's config file (the transfer-client setting); the files it copies are readable by any user.
            "env": [{"name": "XR_MODEL_SOURCE", "value": source}, {"name": "XR_MODEL_PATH", "value": path},
                    {"name": "HOME", "value": "/tmp"}],  # nosec B108 - /tmp is a per-pod emptyDir, not a shared host path
            # Not root, whatever the blueprint's pod does (PCSR review): the copy needs no privileges.
            "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
                                "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "volumeMounts": [dict(mount)],
            "resources": {"requests": {"cpu": "1", "memory": "1Gi"}}})


def _pin_capacity(pod_spec: dict[str, Any], capacity_types: tuple[str, ...]) -> None:
    """Required node affinity: karpenter.sh/capacity-type In capacity_types (a nodeSelector cannot say "one of").
    The blueprint's own nodeSelector (the NodePool) stays; that NodePool must allow these capacity types."""
    terms = pod_spec.setdefault("affinity", {}).setdefault("nodeAffinity", {}) \
                    .setdefault("requiredDuringSchedulingIgnoredDuringExecution", {}).setdefault("nodeSelectorTerms", [])
    expr = {"key": CAPACITY_TYPE_LABEL, "operator": "In", "values": list(capacity_types)}
    if not terms:
        terms.append({"matchExpressions": [expr]})
    else:
        for term in terms:  # every OR-ed term must also require the capacity type
            term.setdefault("matchExpressions", []).append(expr)


def _load_documents(text: str) -> list[dict[str, Any]]:
    """YAML (several documents) with PyYAML when available, else JSON (one object or a list)."""
    try:
        import yaml  # type: ignore
        loaded = [d for d in yaml.safe_load_all(text) if d]
    except ImportError:
        loaded = [json.loads(text)]
    docs: list[Any] = []
    for d in loaded:  # a JSON array (or a YAML list) holds several objects
        docs.extend(d if isinstance(d, list) else [d])
    for d in docs:
        if not isinstance(d, dict) or "kind" not in d or "apiVersion" not in d or "metadata" not in d:
            raise ValueError("every manifest document needs apiVersion, kind and metadata")
    return docs


def create_on_demand(w: Workload, ep: Endpoint) -> None:
    """Apply the blueprint. A Deployment under that name that is not this workload's is never adopted:
    server-side apply would otherwise take it over (SageMaker's CreateEndpoint fails on a taken name)."""
    c, e = cluster(ep), ep.eks
    existing = c.get("apps/v1", "Deployment", e.namespace, e.deployment)
    if existing is not None:
        labels = existing["metadata"].get("labels") or {}
        if labels.get(LABEL_MANAGED) != MANAGED_VALUE or labels.get(LABEL_WORKLOAD, w.id) != w.id:
            raise PermissionError(f"{e.namespace}/{e.deployment} in {ep.region} exists and is not managed by this workload")
    # With a Spot share, the configured Deployment is the On-Demand half: pinned to reserved/on-demand nodes,
    # otherwise Karpenter gives its pods the cheapest capacity the NodePool allows, which is Spot (round 24).
    for o in render_manifest(w, ep, replicas=1, capacity_types=("reserved", "on-demand") if e.spot_fraction else None):
        c.apply(o)
    if e.node_pool and w.eks_blueprint.node_pool_replicas:
        _scale_node_pool(c, e.node_pool, w.eks_blueprint.node_pool_replicas)
    log.info("workload=%s region=%s applied %s/%s", w.id, ep.region, e.namespace, e.deployment)


def delete_on_demand(w: Workload, ep: Endpoint) -> None:
    """Delete the blueprint's objects, but only if the Deployment carries the controller's labels for
    this workload: a Deployment with the same name someone else created is never touched."""
    c, e = cluster(ep), ep.eks
    dep = c.get("apps/v1", "Deployment", e.namespace, e.deployment)
    if dep is None:
        return
    labels = dep["metadata"].get("labels") or {}
    if labels.get(LABEL_MANAGED) != MANAGED_VALUE or labels.get(LABEL_WORKLOAD, w.id) != w.id:
        raise PermissionError(f"{e.namespace}/{e.deployment} in {ep.region} is not managed by this controller")
    for o in reversed(render_manifest(w, ep)):
        meta = o["metadata"]
        c.delete(o["apiVersion"], o["kind"], meta.get("namespace"), meta["name"])
    if e.spot_fraction and c.get("apps/v1", "Deployment", e.namespace, e.spot_name) is not None:
        for o in reversed(render_manifest(w, ep, name=e.spot_name, capacity_types=("spot",))):
            meta = o["metadata"]
            c.delete(o["apiVersion"], o["kind"], meta.get("namespace"), meta["name"])
    if e.node_pool and w.eks_blueprint.node_pool_replicas:
        _scale_node_pool(c, e.node_pool, 0)
    log.info("workload=%s region=%s deleted %s/%s", w.id, ep.region, e.namespace, e.deployment)


def target(ep: Endpoint) -> dict[str, Any]:
    """What routers need for this Region, stored in the routing item."""
    e = ep.eks
    return {"kind": "eks", "url": e.url, "auth": e.auth, "endpoint": ep.name}


def reset_cache() -> None:  # tests
    _clusters.clear()
    _sessions.clear()
