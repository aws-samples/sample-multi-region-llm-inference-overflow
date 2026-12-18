# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Load and validate the controller configuration (TOML, stdlib only).

Precedence for every tunable, lowest to highest:

    built-in DEFAULTS  <  [defaults] table in the file  <  XR_DEFAULT_<KEY> env vars  <  workload value

So operators can retune every workload at once (file or env) without editing each
workload, and a single workload can still pin its own value.
"""

from __future__ import annotations

import json
import os
import re
import ipaddress
import tomllib
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

DEFAULTS: Mapping[str, Any] = MappingProxyType({
    "stall_minutes": 4.0,          # home Desired > Current for this long opens spill
    "hunt_parallelism": 2,         # cold Regions pre-warmed at the same time
    "hunt_timeout_minutes": 15.0,  # abandon a hunting batch after this and try the next
    "ramp": [0.2, 0.5],            # overflow share; one step per poll while home stays stalled
    "cooldown_minutes": 15.0,      # minimum time spill stays open
    "clean_windows": 2,            # consecutive healthy home polls required before closing
    "drain_minutes": 5.0,          # overflow keeps its capacity this long after its weight drops to 0
    "ice_lookback_minutes": 5.0,   # failed scaling activities younger than this count as capacity errors
    "down_minutes": 2.0,           # home that served before has no running capacity this long: spill 100%
    "unobservable_minutes": 5.0,   # home that cannot be observed this long counts as down (0 = never)
    "max_overflow_regions": 1,     # with saturation: Regions that may serve overflow at the same time
    "grow_timeout_minutes": 20.0,  # give up adding an instance to an overflow endpoint after this
})

_REGION_RE = re.compile(r"^[a-z]{2}(-gov)?-[a-z]+-\d$")
_NAME_RE = re.compile(r"^[a-zA-Z0-9](-*[a-zA-Z0-9]){0,62}$")  # SageMaker resource names
_ON_DEMAND_NAME_RE = re.compile(r"^[a-zA-Z0-9](-*[a-zA-Z0-9]){0,53}$")  # leaves room for "-<digest>"
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_ROLE_RE = re.compile(r"^arn:aws[a-z-]*:iam::\d{12}:role/[\w+=,.@/-]+$")
_SUBNET_RE = re.compile(r"^subnet-[0-9a-f]{8,17}$")
_SG_RE = re.compile(r"^sg-[0-9a-f]{8,17}$")
_INSTANCE_RE = re.compile(r"^ml\.[a-z0-9-]+\.[a-z0-9]+$")
_WORKLOAD_KEYS = {"id", "home", "allowed_regions", "endpoints", "model_version", "blueprint", "eks_blueprint",
                  "trigger", "saturation", "health", *DEFAULTS}
_ENDPOINT_KEYS = {"name", "variant", "inference_component", "min", "on_demand", "instance_types", "kind",
                  "ml_reservation_arn"}
# kind = "eks": a vLLM (or any OpenAI-compatible) Deployment on an EKS cluster in that Region.
_EKS_ENDPOINT_KEYS = {"kind", "cluster", "namespace", "deployment", "url", "auth", "min", "on_demand",
                      "node_pool", "role_arn", "hyperpod", "hyperpod_cluster", "hyperpod_instance_group",
                      "spot_fraction", "spot_deployment", "spot_fallback_minutes", "spot_retry_minutes", "hyperpod_spot_instance_group",
                      "capacity_reservation"}
_ML_RESERVATION_RE = re.compile(r"^arn:aws[a-z-]*:sagemaker:[a-z0-9-]+:\d{12}:[a-z0-9-]{1,14}/.+$")
_CAPACITY_RESERVATION_RE = re.compile(r"^cr-[0-9a-f]{8,17}$")
_HP_GROUP_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
_EKS_BLUEPRINT_KEYS = {"manifest", "max_replicas", "startup_timeout_seconds", "node_pool_replicas",
                       "model", "model_s3", "model_path"}
_S3_URL_RE = re.compile(r"^s3://[a-z0-9][a-z0-9.{}-]{1,61}[a-z0-9}](/.*)?$")
_K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")  # DNS-1123 label
_EKS_AUTH_RE = re.compile(r"^(none|mtls|sigv4:[a-z0-9-]+)$")
_BLUEPRINT_KEYS = {"image", "execution_role_arn", "model_data", "environment", "instance_types",
                   "inference_ami_version", "provision_timeout_seconds", "startup_timeout_seconds",
                   "max_instances", "scaling_metric", "scaling_target", "network_isolation", "vpc"}
_TRIGGER_KEYS = {"namespace", "metric", "dimensions", "stat", "period", "threshold", "comparison", "region"}
_HEALTH_KEYS = {"error_rate", "minutes", "min_requests", "latency_seconds", "source", "namespace", "probe_share", "region"}
_SATURATION_KEYS = {"per_copy_capacity", "per_copy_capacity_by_type", "prewarm_at", "spill_at", "close_at", "window_seconds", "max_share",
                    "max_step"}
_COMPARISONS = {">": float.__gt__, ">=": float.__ge__, "<": float.__lt__, "<=": float.__le__}
MANAGED_TAG = ("xr:managed-by", "xr-overflow")  # set on every endpoint the controller creates


class ConfigError(ValueError):
    """Raised with every problem found, so one run shows all mistakes."""


@dataclass(frozen=True)
class Blueprint:
    """How to build an on-demand endpoint. `{region}` in image/model_data is substituted."""
    image: str
    execution_role_arn: str
    model_data: str | None
    environment: Mapping[str, str]
    instance_types: tuple[str, ...]          # priority order; more than one -> Instance Pools
    inference_ami_version: str | None
    provision_timeout_seconds: int
    startup_timeout_seconds: int
    max_instances: int
    scaling_metric: str | None               # predefined target-tracking metric, optional
    scaling_target: float | None
    # CreateModel VpcConfig per on-demand Region (a VPC belongs to one Region). Empty: no VPC.
    vpc: Mapping[str, "Vpc"] = field(default_factory=lambda: MappingProxyType({}))
    network_isolation: bool = False          # CreateModel EnableNetworkIsolation


@dataclass(frozen=True)
class EksEndpoint:
    """A Deployment on an EKS cluster that serves the model over HTTP (OpenAI-compatible, SSE)."""
    cluster: str                             # EKS cluster name, in the endpoint's Region
    namespace: str
    deployment: str                          # Deployment name; for on_demand: the name to create
    url: str                                 # what routers POST to (https://host[/path]); the entry point
    auth: str                                # "sigv4:<signing service>" (vpc-lattice-svcs, execute-api), "mtls", "none"
    node_pool: str | None = None             # static NodePool scaled 0/1 with the Deployment (warm node)
    role_arn: str | None = None              # assumed to reach a cluster in another account
    hyperpod: bool = False                   # SageMaker HyperPod cluster: capacity via the HyperPod inference objects
    hyperpod_cluster: str | None = None      # HyperPod cluster name, when the controller scales an instance group
    hyperpod_instance_group: str | None = None  # the group scaled 0/1 with the model (a node for the next pod)
    # Spot: the share of the Region's copies that run on Spot capacity. On EKS a second Deployment
    # (`spot_deployment`) pinned to Spot nodes takes floor(copies * spot_fraction); on HyperPod a second
    # instance group with CapacityRequirements Spot (`hyperpod_spot_instance_group`) takes that share of
    # the nodes. Spot copies still Pending after `spot_fallback_minutes` are moved to On-Demand.
    spot_fraction: float = 0.0
    spot_deployment: str | None = None       # EKS: defaults to "<deployment>-spot"
    spot_fallback_minutes: float = 4.0
    # After a fallback, one copy is moved back to Spot every spot_retry_minutes while the Region holds fewer
    # Spot copies than its share (0 = never retry: On-Demand until the next count change).
    spot_retry_minutes: float = 30.0
    hyperpod_spot_instance_group: str | None = None
    # Documentation of where the On-Demand copies come from: an EC2 capacity reservation the cluster's
    # NodeClass selects (nodes labelled capacity-type reserved). The controller only reports it.
    capacity_reservation: str | None = None

    @property
    def sigv4_service(self) -> str | None:
        return self.auth[6:] if self.auth.startswith("sigv4:") else None

    @property
    def spot_name(self) -> str:
        return self.spot_deployment or f"{self.deployment}-spot"

    def split(self, copies: int) -> tuple[int, int]:
        """(on_demand, spot) copies for a total: Spot gets floor(copies * spot_fraction), so the first copy
        and any odd one are On-Demand; with spot_fraction 1.0 every copy is Spot."""
        spot = int(copies * self.spot_fraction + 1e-9) if self.spot_fraction > 0 else 0
        return copies - spot, spot


@dataclass(frozen=True)
class EksBlueprint:
    """How to build an on-demand Deployment: a manifest template applied to the Region's cluster."""
    manifest: str                            # path to a YAML template ({name}, {namespace}, {region}, {replicas}, {workload})
    max_replicas: int
    startup_timeout_seconds: int
    node_pool_replicas: int                  # static NodePool replicas requested while the Deployment runs (0 = none)
    path: str = ""                           # `manifest` resolved against the config file's directory (what is opened)
    # Where the weights come from, filled into the template's {model}: a Hugging Face id (`model`), or an S3
    # prefix (`model_s3`, may contain {region}) that an init container copies to `model_path` before vLLM starts.
    model: str | None = None
    model_s3: str | None = None
    model_path: str = "/models"

    def model_arg(self, region: str) -> str | None:
        """What `--model` gets: the local path with S3 weights, the Hugging Face id otherwise, None if unset."""
        if self.model_s3:
            return self.model_path
        return self.model

    def s3_source(self, region: str) -> str | None:
        return self.model_s3.replace("{region}", region) if self.model_s3 else None


@dataclass(frozen=True)
class Vpc:
    """Subnets and security groups the model containers of one Region's on-demand endpoint use."""
    subnets: tuple[str, ...]
    security_group_ids: tuple[str, ...]


@dataclass(frozen=True)
class Trigger:
    """Optional CloudWatch metric on the home Region; breaching it counts as a stall."""
    namespace: str
    metric: str
    dimensions: Mapping[str, str]
    stat: str
    period: int
    threshold: float
    comparison: str
    region: str | None = None  # where the metric lives; default the home Region

    def breached(self, value: float) -> bool:
        return _COMPARISONS[self.comparison](float(value), float(self.threshold))


@dataclass(frozen=True)
class Health:
    """Optional: the home is *unhealthy* (up, but failing) when its error rate over `minutes` is at least
    `error_rate` with at least `min_requests` requests, or its median latency is above `latency_seconds`.
    An unhealthy home opens a spill like a stall does and hands the overflow all traffic but `probe_share`,
    which keeps the metric fed so recovery can be seen. Source "sagemaker" reads Invocation5XXErrors,
    Invocations and ModelLatency of the home endpoint (AWS/SageMaker); "router" reads the routers' Errors,
    Requests and RequestLatency (dimensions Workload, Region) in `namespace`, for any kind of home."""
    error_rate: float
    minutes: int = 3
    min_requests: int = 20
    latency_seconds: float | None = None
    source: str = "sagemaker"        # "sagemaker" | "router"
    namespace: str | None = None     # router source: the routers' metrics namespace
    probe_share: float = 0.05
    region: str | None = None        # where the metrics live; default the home Region


@dataclass(frozen=True)
class Saturation:
    """Demand vs capacity, from SageMaker's 10-second concurrency metrics.

    Utilization = concurrent requests / (copies x per_copy_capacity). The controller pre-warms
    a fallback at prewarm_at, moves traffic above spill_at, and closes below close_at.
    """
    per_copy_capacity: float        # concurrent requests one copy (or instance) serves well
    prewarm_at: float = 0.7
    spill_at: float = 0.9
    close_at: float = 0.6
    window_seconds: int = 60        # average of the 10 s Maximum datapoints over this window
    max_share: float = 1.0          # most traffic the overflow may get while home serves
    max_step: float = 0.3           # most the overflow share may change per poll
    # Measured capacity for instance types that differ from per_copy_capacity (python -m
    # xr_overflow.capacity). A type not listed uses per_copy_capacity.
    by_type: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    def capacity_of(self, instance_type: str | None) -> float:
        return float(self.by_type.get(instance_type or "", self.per_copy_capacity))


@dataclass(frozen=True)
class Endpoint:
    region: str
    name: str
    variant: str | None
    inference_component: str | None
    min: int
    on_demand: bool = False                  # created when hunted, deleted when released
    instance_types: tuple[str, ...] = ()     # on-demand only; overrides the blueprint's list
    kind: str = "sagemaker"                  # "sagemaker" or "eks"
    eks: EksEndpoint | None = None           # kind == "eks" only
    # SageMaker on-demand endpoint: an ML capacity reservation (a SageMaker Capacity Reservation's or a
    # training plan's ML reservation ARN) the instances are launched into, and nowhere else.
    ml_reservation_arn: str | None = None

    @property
    def warm(self) -> bool:
        """Warm endpoints always keep capacity; the controller never scales them."""
        return self.min >= 1 and not self.on_demand

    @property
    def resource_id(self) -> str:
        if self.inference_component:
            return f"inference-component/{self.inference_component}"
        return f"endpoint/{self.name}/variant/{self.variant}"

    @property
    def dimension(self) -> str:
        if self.inference_component:
            return "sagemaker:inference-component:DesiredCopyCount"
        return "sagemaker:variant:DesiredInstanceCount"


@dataclass(frozen=True)
class Workload:
    id: str
    home: str
    allowed_regions: tuple[str, ...]
    endpoints: Mapping[str, Endpoint]  # region -> endpoint; order = fallback preference
    model_version: str | None
    settings: Mapping[str, Any]
    blueprint: Blueprint | None = None
    trigger: Trigger | None = None
    saturation: Saturation | None = None
    eks_blueprint: EksBlueprint | None = None
    health: Health | None = None

    @property
    def fallbacks(self) -> list[str]:
        return [r for r in self.endpoints if r != self.home]


@dataclass(frozen=True)
class CallerNetwork:
    """How callers in one private VPC (for example an EKS cluster with no internet path) reach every
    Region's SageMaker Runtime API. Deployed with -c caller_network=true (infra/caller_network.py).

    private: per Region, a VPC with a sagemaker.runtime interface endpoint attached to your Transit
             Gateway in that Region; callers use the endpoint's own DNS name (no Route 53 zone).
    nat:     an AWS Network Firewall rule group allowing outbound HTTPS only to those Regions' APIs,
             for the firewall in front of your NAT gateway.
    """
    id: str
    region: str                                  # where the callers' VPC is
    mode: str                                    # "private" or "nat"
    cidrs: tuple[str, ...]                       # the callers' VPC CIDRs
    regions: tuple[str, ...]                     # Regions to reach (private: endpoints are created there)
    transit_gateways: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    endpoint_vpc_cidrs: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    extra_domains: tuple[str, ...] = ()          # nat: other hostnames to allow (e.g. sts.<region>.amazonaws.com)


@dataclass(frozen=True)
class ControllerNetwork:
    """A controller Lambda with no internet path ([controller_network], -c private_controller=true).

    The stack puts the Lambda in its own VPC in `region` (the controller's Region) with interface
    endpoints for the services it calls, and, per other workload Region, a VPC with those endpoints
    attached to your Transit Gateway there. The controller uses each endpoint's own DNS name, so no
    Route 53 zone is needed. See infra/controller_network.py.
    """
    region: str                                  # the controller's Region (the stack's)
    cidr: str                                    # the controller's VPC
    transit_gateways: Mapping[str, str]          # your TGW per Region: the controller's and every other one
    endpoint_vpc_cidrs: Mapping[str, str]        # per other Region


# What the controller calls in every workload Region: boto3 name -> interface endpoint service.
CONTROLLER_SERVICES = MappingProxyType({"sagemaker": "sagemaker.api",
                                        "application-autoscaling": "application-autoscaling",
                                        "cloudwatch": "monitoring", "service-quotas": "servicequotas"})


@dataclass(frozen=True)
class Config:
    defaults: Mapping[str, Any]
    workloads: tuple[Workload, ...]
    # [limits] max_total_instances: most instances (or copies) the controller may have running at
    # once across every workload of this config: on-demand endpoints and pre-warmed cold fallbacks.
    # Home and warm endpoints are not counted (the controller never scales them). None = no cap.
    max_total_instances: int | None = None
    caller_networks: tuple[CallerNetwork, ...] = ()
    controller_network: ControllerNetwork | None = None


def load_config(path: str, env: Mapping[str, str] | None = None) -> Config:
    """Relative paths in the file (the EKS blueprint manifest) are relative to the file, not to the cwd."""
    with open(path, "rb") as f:
        return parse_config(tomllib.load(f), os.environ if env is None else env, base_dir=os.path.dirname(os.path.abspath(path)))


def _is_int(v: Any) -> bool:
    """TOML `true` is a bool, and bool is a subclass of int: do not accept it where a count is meant."""
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def parse_config(raw: Mapping[str, Any], env: Mapping[str, str], base_dir: str = "") -> Config:
    errors: list[str] = []
    defaults = dict(DEFAULTS)

    file_defaults = raw.get("defaults", {})
    for key in sorted(set(file_defaults) - set(DEFAULTS)):
        errors.append(f"[defaults] unknown key '{key}'")
    defaults.update({k: v for k, v in file_defaults.items() if k in DEFAULTS})

    for key in DEFAULTS:
        value = env.get(f"XR_DEFAULT_{key.upper()}")
        if value is not None:
            try:
                defaults[key] = json.loads(value)
            except json.JSONDecodeError:
                errors.append(f"XR_DEFAULT_{key.upper()} is not valid JSON: {value!r}")

    errors += [f"[defaults] {e}" for e in _check_settings(defaults)]

    workloads, seen = [], set()
    od_names: dict[tuple[str, str], str] = {}  # (Region, on-demand endpoint name) -> workload id
    for i, w in enumerate(raw.get("workloads", [])):
        wid = w.get("id", f"#{i}")
        if wid in seen:
            errors.append(f"workload '{wid}': duplicate id")
        seen.add(wid)
        workload, werrors = _parse_workload(w, defaults, base_dir)
        errors += [f"workload '{wid}': {e}" for e in werrors]
        if workload:
            workloads.append(workload)
            for r, ep in workload.endpoints.items():
                if ep.on_demand:
                    other = od_names.setdefault((r, ep.name), wid)
                    if other != wid:
                        # Each workload garbage-collects the on-demand endpoints it owns; a shared name
                        # would let one workload delete the other's endpoint.
                        errors.append(f"workload '{wid}': on_demand endpoint '{ep.name}' in {r} is also used "
                                      f"by workload '{other}'; on-demand names must be unique per Region")

    if not raw.get("workloads"):
        errors.append("no [[workloads]] defined")
    limits = raw.get("limits", {})
    if not isinstance(limits, Mapping):
        errors.append("[limits] must be a table")
        limits = {}
    errors += [f"[limits] unknown key '{k}'" for k in sorted(set(limits) - {"max_total_instances"})]
    cap = limits.get("max_total_instances")
    if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or cap < 1):
        errors.append("[limits] max_total_instances must be an integer >= 1")
    unknown = sorted(set(raw) - {"defaults", "workloads", "limits", "caller_networks", "controller_network"})
    errors += [f"unknown top-level key '{k}'" for k in unknown]
    nets, nerrors = _parse_caller_networks(raw.get("caller_networks", []), workloads)
    errors += nerrors
    ctl, cerrors = _parse_controller_network(raw.get("controller_network"), workloads)
    errors += cerrors
    if errors:
        raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(errors))
    return Config(MappingProxyType(defaults), tuple(workloads), cap, nets, ctl)


def _private_cidr(c: Any, where: str, lo: int, hi: int, errors: list[str]):
    try:
        net = ipaddress.ip_network(str(c), strict=True)
    except ValueError:
        errors.append(f"{where} '{c}' is not a CIDR")
        return None
    if net.version != 4 or not net.is_private or not lo <= net.prefixlen <= hi:  # nosemgrep: is-function-without-parentheses - ipaddress's is_private is a property
        errors.append(f"{where} '{c}' must be a private IPv4 CIDR from /{lo} to /{hi} (two subnets)")
        return None
    return net


def _parse_controller_network(raw: Any, workloads: list[Workload]) -> tuple[ControllerNetwork | None, list[str]]:
    if raw is None:
        return None, []
    where = "[controller_network]"
    if not isinstance(raw, Mapping):
        return None, [f"{where} must be a table"]
    e = [f"{where}: unknown key '{k}'" for k in sorted(set(raw) - {"region", "cidr", "transit_gateways",
                                                                    "endpoint_vpc_cidrs"})]
    region = raw.get("region", "")
    if not isinstance(region, str) or not _REGION_RE.match(region):
        e.append(f"{where}: region must be the controller's Region (where the stack is deployed)")
    remote = sorted({r for w in workloads if w for r in w.endpoints} - {region})
    own = _private_cidr(raw.get("cidr", "10.254.255.0/24"), f"{where} cidr", 16, 26, e)
    tgws, vpc_cidrs = raw.get("transit_gateways", {}), raw.get("endpoint_vpc_cidrs", {})
    if not isinstance(tgws, Mapping) or not isinstance(vpc_cidrs, Mapping):
        return None, e + [f"{where}: transit_gateways and endpoint_vpc_cidrs must be tables of Region = value"]
    for r in ([region] if remote else []) + remote:
        if not _TGW_RE.match(str(tgws.get(r, ""))):
            e.append(f"{where}: transit_gateways.{r} must be the ID (tgw-...) of your Transit Gateway in {r}"
                     + (" (the controller's VPC attaches to it)" if r == region else
                        ", routed to the controller's Region"))
    e += [f"{where}: endpoint_vpc_cidrs.{r}: not a workload Region other than the controller's"
          for r in sorted(set(vpc_cidrs) - set(remote))]
    used, resolved = [own] if own else [], {}
    for k, r in enumerate(remote):
        net = _private_cidr(vpc_cidrs.get(r, f"10.254.{k}.0/24"), f"{where} endpoint_vpc_cidrs.{r}", 16, 26, e)
        if net is None:
            continue
        for u in used:
            if net.overlaps(u):
                e.append(f"{where}: endpoint_vpc_cidrs.{r} {net} overlaps {u}; set it to a free range")
        used.append(net)
        resolved[r] = str(net)
    if e:
        return None, e
    return ControllerNetwork(region, str(own), MappingProxyType({r: str(tgws[r]) for r in [region] + remote
                                                                 if r in tgws}),
                             MappingProxyType(resolved)), []


_NET_KEYS = {"id", "region", "mode", "cidrs", "regions", "transit_gateways", "endpoint_vpc_cidrs", "extra_domains"}
_TGW_RE = re.compile(r"^tgw-[0-9a-f]{8,17}$")
_DOMAIN_RE = re.compile(r"^(\.?[a-z0-9-]+)(\.[a-z0-9-]+)+$")


def _parse_caller_networks(raw: Any, workloads: list[Workload]) -> tuple[tuple[CallerNetwork, ...], list[str]]:
    if not isinstance(raw, list):
        return (), ["caller_networks must be an array of tables ([[caller_networks]])"]
    all_regions = sorted({r for w in workloads if w for r in w.endpoints})
    out, errors, seen = [], [], set()
    for i, n in enumerate(raw):
        nid = str(n.get("id", f"#{i}")) if isinstance(n, Mapping) else f"#{i}"
        where = f"caller_networks '{nid}'"
        if not isinstance(n, Mapping):
            errors.append(f"{where} must be a table")
            continue
        e = [f"{where}: unknown key '{k}'" for k in sorted(set(n) - _NET_KEYS)]
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,30}$", nid):
            e.append(f"{where}: id must be letters, digits and -, at most 31 characters (it names the stacks)")
        if nid in seen:
            e.append(f"{where}: duplicate id")
        seen.add(nid)
        region, mode = n.get("region", ""), n.get("mode", "")
        if not isinstance(region, str) or not _REGION_RE.match(region):
            e.append(f"{where}: region must be the Region of the callers' VPC")
        if mode not in ("private", "nat"):
            e.append(f"{where}: mode must be 'private' or 'nat'")
        cidrs = n.get("cidrs", [])
        nets = []
        if not isinstance(cidrs, list) or not cidrs:
            e.append(f"{where}: cidrs must list the callers' VPC CIDRs")
            cidrs = []
        for c in cidrs:
            try:
                net = ipaddress.ip_network(str(c), strict=True)
            except ValueError:
                e.append(f"{where}: '{c}' is not a CIDR")
                continue
            if net.version != 4 or net.prefixlen < 8 or not net.is_private:  # nosemgrep: is-function-without-parentheses - ipaddress's is_private is a property
                # Ingress to the endpoints is opened to these: never 0.0.0.0/0 or a public range.
                e.append(f"{where}: '{c}' must be a private IPv4 CIDR of /8 or narrower")
                continue
            nets.append(net)
        regions = n.get("regions")
        if regions is None:  # default: every Region of every workload, except the callers' own
            regions = [r for r in all_regions if r != region] if mode == "private" else all_regions
        if not isinstance(regions, list) or not all(isinstance(r, str) and _REGION_RE.match(r) for r in regions):
            e.append(f"{where}: regions must be a list of Region names")
            regions = []
        for r in sorted(set(regions) - set(all_regions)):
            e.append(f"{where}: Region {r} is not a Region of any workload")
        tgws = n.get("transit_gateways", {})
        vpc_cidrs = n.get("endpoint_vpc_cidrs", {})
        if not isinstance(tgws, Mapping) or not isinstance(vpc_cidrs, Mapping):
            e.append(f"{where}: transit_gateways and endpoint_vpc_cidrs must be tables of Region = value")
            tgws, vpc_cidrs = {}, {}
        if mode == "private":
            for r in sorted(set(vpc_cidrs) - set(regions)):
                e.append(f"{where}: endpoint_vpc_cidrs.{r} is not one of this network's regions")
            for r in sorted(set(tgws) - set(regions)):
                e.append(f"{where}: transit_gateways.{r} is not one of this network's regions")
            for r in regions:
                if not _TGW_RE.match(str(tgws.get(r, ""))):
                    e.append(f"{where}: transit_gateways.{r} must be the ID (tgw-...) of your Transit Gateway in "
                             f"{r}, already routed to the callers' VPC")
            used = list(nets)
            resolved = {}
            for k, r in enumerate(regions):
                c = vpc_cidrs.get(r, f"10.255.{k}.0/24")
                try:
                    net = ipaddress.ip_network(str(c), strict=True)
                except ValueError:
                    e.append(f"{where}: endpoint_vpc_cidrs.{r} '{c}' is not a CIDR")
                    continue
                if not 16 <= net.prefixlen <= 26:
                    e.append(f"{where}: endpoint_vpc_cidrs.{r} must be /16 to /26 (two subnets)")
                for u in used:
                    if net.overlaps(u):
                        e.append(f"{where}: endpoint_vpc_cidrs.{r} {net} overlaps {u}; set "
                                 f"endpoint_vpc_cidrs.{r} to a free range")
                used.append(net)
                resolved[r] = str(net)
            vpc_cidrs = resolved
        elif tgws or vpc_cidrs:
            e.append(f"{where}: transit_gateways and endpoint_vpc_cidrs apply to mode = 'private' only")
        extra = n.get("extra_domains", [])
        if not isinstance(extra, list) or not all(isinstance(d, str) and _DOMAIN_RE.match(d) for d in extra):
            e.append(f"{where}: extra_domains must list host names")
            extra = []
        if mode == "private" and extra:
            e.append(f"{where}: extra_domains applies to mode = 'nat' only")
        errors += e
        if not e:
            out.append(CallerNetwork(nid, region, mode, tuple(str(x) for x in nets), tuple(regions),
                                     MappingProxyType({r: str(tgws[r]) for r in regions} if mode == "private" else {}),
                                     MappingProxyType(dict(vpc_cidrs)), tuple(extra)))
    return tuple(out), errors


def _parse_workload(w: Mapping[str, Any], defaults: Mapping[str, Any], base_dir: str = "") -> tuple[Workload | None, list[str]]:
    errors = [f"unknown key '{k}'" for k in sorted(set(w) - _WORKLOAD_KEYS)]
    wid, home = w.get("id", ""), w.get("home", "")
    allowed = tuple(w.get("allowed_regions", ()))

    if not _ID_RE.match(str(wid)):
        errors.append("id must match " + _ID_RE.pattern)
    errors += [f"allowed_regions: '{r}' is not a Region name" for r in allowed if not _REGION_RE.match(r)]
    if home not in allowed:
        errors.append(f"home '{home}' is not in allowed_regions")

    endpoints: dict[str, Endpoint] = {}
    for region, ep in w.get("endpoints", {}).items():
        # Residency guard: a workload can never reference a Region outside its allowed set.
        if region not in allowed:
            errors.append(f"endpoint Region '{region}' is not in allowed_regions")
            continue
        if ep.get("kind", "sagemaker") == "eks":
            endpoint, eerrors = _parse_eks_endpoint(region, ep, home)
            errors += eerrors
            if endpoint:
                endpoints[region] = endpoint
            continue
        if ep.get("kind", "sagemaker") != "sagemaker":
            errors.append(f"endpoints.{region}.kind must be 'sagemaker' or 'eks'")
            continue
        errors += [f"endpoints.{region}: unknown key '{k}'" for k in sorted(set(ep) - _ENDPOINT_KEYS)]
        if ep.get("on_demand"):
            endpoint, eerrors = _parse_on_demand(region, ep, home)
            errors += eerrors
            if endpoint:
                endpoints[region] = endpoint
            continue
        for only_od in ("instance_types", "ml_reservation_arn"):
            if only_od in ep:
                errors.append(f"endpoints.{region}: {only_od} is only for on_demand endpoints")
        ic, variant = ep.get("inference_component"), ep.get("variant")
        if ic and variant:
            errors.append(f"endpoints.{region}: set either variant or inference_component, not both")
        variant = None if ic else (variant or "AllTraffic")
        minimum = ep.get("min", 0 if ic else 1)
        for label, value in (("name", ep.get("name", "")), ("inference_component", ic), ("variant", variant)):
            if value is not None and not _NAME_RE.match(str(value)):
                errors.append(f"endpoints.{region}.{label} '{value}' is not a valid SageMaker name")
        if not _is_int(minimum) or minimum < 0:
            errors.append(f"endpoints.{region}.min must be an integer >= 0")
        elif minimum == 0 and not ic:
            errors.append(f"endpoints.{region}: min = 0 (scale to zero) needs an inference_component endpoint")
        endpoints[region] = Endpoint(region, ep.get("name", ""), variant, ic, minimum)

    if home not in endpoints:
        errors.append(f"no endpoint defined for home '{home}'")
    if len(endpoints) < 2:
        errors.append("needs the home endpoint plus at least one fallback")

    blueprint = trigger = None
    if "blueprint" in w:
        blueprint, berrors = _parse_blueprint(w["blueprint"])
        errors += [f"blueprint: {e}" for e in berrors]
    sm_on_demand = any(isinstance(e, Mapping) and e.get("on_demand") and e.get("kind", "sagemaker") == "sagemaker"
                       for e in w.get("endpoints", {}).values())
    eks_on_demand = any(isinstance(e, Mapping) and e.get("on_demand") and e.get("kind") == "eks"
                        for e in w.get("endpoints", {}).values())
    if sm_on_demand and "blueprint" not in w:
        errors.append("on_demand SageMaker endpoints need a [workloads.blueprint]")
    eks_blueprint = None
    if "eks_blueprint" in w:
        eks_blueprint, berrors = _parse_eks_blueprint(w["eks_blueprint"], base_dir)
        errors += [f"eks_blueprint: {e}" for e in berrors]
    if eks_on_demand and "eks_blueprint" not in w:
        errors.append("on_demand EKS endpoints need a [workloads.eks_blueprint]")
    if blueprint is not None and blueprint.vpc:
        on_demand = {r for r, e in endpoints.items() if e.on_demand}
        for r in sorted(set(blueprint.vpc) - on_demand):
            errors.append(f"blueprint.vpc.{r}: not an on_demand Region of this workload")
        # A VPC belongs to one Region. Once one Region has a VPC, every on-demand Region needs its own,
        # so no endpoint is ever created outside a VPC by omission.
        for r in sorted(on_demand - set(blueprint.vpc)):
            errors.append(f"blueprint.vpc.{r} is missing: with a VPC, every on_demand Region needs its "
                          "own subnets and security groups")
    if "trigger" in w:
        trigger, terrors = _parse_trigger(w["trigger"])
        errors += [f"trigger: {e}" for e in terrors]
    saturation = None
    if "saturation" in w:
        saturation, serrors = _parse_saturation(w["saturation"])
        errors += [f"saturation: {e}" for e in serrors]
    health = None
    if "health" in w:
        health, herrors = _parse_health(w["health"], endpoints.get(home))
        errors += [f"health: {e}" for e in herrors]

    settings = {**defaults, **{k: w[k] for k in DEFAULTS if k in w}}
    errors += _check_settings(settings)
    if settings.get("max_overflow_regions", 1) > 1 and saturation is None:
        errors.append("max_overflow_regions > 1 needs [workloads.saturation]: without a saturation signal the "
                      "controller never adds a second overflow Region")
    if home in endpoints and endpoints[home].min == 0:
        errors.append(f"endpoints.{home}: the home endpoint must keep min >= 1; a home at 0 copies counts as down "
                      "and sends all traffic to the overflow")
    if errors:
        return None, errors
    return Workload(wid, home, allowed, MappingProxyType(endpoints), w.get("model_version"),
                    MappingProxyType(settings), blueprint, trigger, saturation, eks_blueprint, health), []


def _parse_health(h: Mapping[str, Any], home: Endpoint | None) -> tuple[Health | None, list[str]]:
    errors = [f"unknown key '{k}'" for k in sorted(set(h) - _HEALTH_KEYS)]
    rate = h.get("error_rate")
    if not _is_number(rate) or not 0 < rate <= 1:
        errors.append("error_rate is required and must be a number in (0, 1]")
    minutes = h.get("minutes", 3)
    if not _is_int(minutes) or minutes < 1:
        errors.append("minutes must be an integer >= 1")
    min_requests = h.get("min_requests", 20)
    if not _is_int(min_requests) or min_requests < 1:
        errors.append("min_requests must be an integer >= 1")
    latency = h.get("latency_seconds")
    if latency is not None and (not _is_number(latency) or latency <= 0):
        errors.append("latency_seconds must be a number > 0")
    source = h.get("source", "sagemaker")
    if source not in ("sagemaker", "router"):
        errors.append("source must be 'sagemaker' or 'router'")
    namespace = h.get("namespace")
    if source == "router" and not (isinstance(namespace, str) and namespace):
        errors.append("source 'router' needs namespace (the routers' metrics_namespace)")
    if source == "sagemaker" and home is not None and home.kind != "sagemaker":
        errors.append("source 'sagemaker' needs a SageMaker home endpoint; use source = 'router' for an EKS home")
    probe = h.get("probe_share", 0.05)
    if not _is_number(probe) or not 0 <= probe < 1:
        errors.append("probe_share must be a number in [0, 1)")
    region = h.get("region")
    if region is not None and not (isinstance(region, str) and _REGION_RE.match(region)):
        errors.append(f"region '{region}' is not a Region name")
    if errors:
        return None, errors
    return Health(float(rate), int(minutes), int(min_requests), None if latency is None else float(latency),
                  source, namespace, float(probe), region), []


def _parse_eks_endpoint(region: str, ep: Mapping[str, Any], home: str) -> tuple[Endpoint | None, list[str]]:
    errors = [f"endpoints.{region}: unknown key '{k}'" for k in sorted(set(ep) - _EKS_ENDPOINT_KEYS)]
    on_demand = ep.get("on_demand", False)
    if on_demand is not False and on_demand is not True:
        errors.append(f"endpoints.{region}.on_demand must be true or false")
    if on_demand and region == home:
        errors.append(f"endpoints.{region}: the home endpoint cannot be on_demand")
    for key in ("cluster", "deployment", "url", "auth"):
        if not isinstance(ep.get(key), str) or not ep.get(key):
            errors.append(f"endpoints.{region}.{key} is required for kind = 'eks'")
    namespace = ep.get("namespace", "default")
    for label, value in (("namespace", namespace), ("deployment", ep.get("deployment", "")),
                         ("node_pool", ep.get("node_pool"))):
        if value is not None and not _K8S_NAME_RE.match(str(value)):
            errors.append(f"endpoints.{region}.{label} '{value}' is not a Kubernetes name (DNS-1123 label)")
    cluster = str(ep.get("cluster", ""))
    if cluster and not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}$", cluster):
        errors.append(f"endpoints.{region}.cluster '{cluster}' is not an EKS cluster name")
    url = str(ep.get("url", ""))
    if url and not url.startswith("https://"):
        errors.append(f"endpoints.{region}.url must start with https://")
    auth = str(ep.get("auth", ""))
    if auth and not _EKS_AUTH_RE.match(auth):
        errors.append(f"endpoints.{region}.auth must be 'none', 'mtls' or 'sigv4:<service>' (e.g. sigv4:vpc-lattice-svcs)")
    role = ep.get("role_arn")
    if role is not None and not (isinstance(role, str) and _ROLE_RE.match(role)):
        errors.append(f"endpoints.{region}.role_arn must be an IAM role ARN")
    hyperpod = ep.get("hyperpod", False)
    if hyperpod is not False and hyperpod is not True:
        errors.append(f"endpoints.{region}.hyperpod must be true or false")
    hp_cluster, hp_group = ep.get("hyperpod_cluster"), ep.get("hyperpod_instance_group")
    if (hp_cluster is None) != (hp_group is None):
        errors.append(f"endpoints.{region}: hyperpod_cluster and hyperpod_instance_group go together")
    for label, value in (("hyperpod_cluster", hp_cluster), ("hyperpod_instance_group", hp_group)):
        if value is not None and not (isinstance(value, str) and _HP_GROUP_RE.match(value)):
            errors.append(f"endpoints.{region}.{label} '{value}' is not a HyperPod name")
    if hp_group is not None and not hyperpod:
        errors.append(f"endpoints.{region}: hyperpod_instance_group needs hyperpod = true")
    fraction = ep.get("spot_fraction", 0.0)
    if not isinstance(fraction, (int, float)) or isinstance(fraction, bool) or not 0 <= fraction <= 1:
        errors.append(f"endpoints.{region}.spot_fraction must be a number between 0 and 1")
    fallback = ep.get("spot_fallback_minutes", 4.0)
    if not isinstance(fallback, (int, float)) or isinstance(fallback, bool) or fallback < 0.5:
        errors.append(f"endpoints.{region}.spot_fallback_minutes must be a number >= 0.5")
    retry = ep.get("spot_retry_minutes", 30.0)
    if not isinstance(retry, (int, float)) or isinstance(retry, bool) or retry < 0:
        errors.append(f"endpoints.{region}.spot_retry_minutes must be a number >= 0 (0 = never retry)")
    if retry and fallback and retry < fallback:
        errors.append(f"endpoints.{region}.spot_retry_minutes must be at least spot_fallback_minutes")
    spot_dep, hp_spot = ep.get("spot_deployment"), ep.get("hyperpod_spot_instance_group")
    if spot_dep is not None and not (isinstance(spot_dep, str) and _K8S_NAME_RE.match(spot_dep)):
        errors.append(f"endpoints.{region}.spot_deployment '{spot_dep}' is not a Kubernetes name (DNS-1123 label)")
    if hp_spot is not None and not (isinstance(hp_spot, str) and _HP_GROUP_RE.match(hp_spot)):
        errors.append(f"endpoints.{region}.hyperpod_spot_instance_group '{hp_spot}' is not a HyperPod name")
    if hp_spot is not None and hp_group is None:
        errors.append(f"endpoints.{region}: hyperpod_spot_instance_group needs hyperpod_instance_group (the On-Demand group)")
    if hp_spot is not None and hp_spot == hp_group:
        errors.append(f"endpoints.{region}: hyperpod_spot_instance_group must differ from hyperpod_instance_group")
    if fraction and hyperpod and hp_spot is None:
        errors.append(f"endpoints.{region}: spot_fraction on HyperPod needs hyperpod_spot_instance_group")
    if fraction and not hyperpod and spot_dep == ep.get("deployment"):
        errors.append(f"endpoints.{region}: spot_deployment must differ from deployment")
    if hp_spot is not None and not fraction:
        errors.append(f"endpoints.{region}: hyperpod_spot_instance_group needs spot_fraction > 0")
    reservation = ep.get("capacity_reservation")
    if reservation is not None and not (isinstance(reservation, str) and _CAPACITY_RESERVATION_RE.match(reservation)):
        errors.append(f"endpoints.{region}.capacity_reservation must be an EC2 capacity reservation id (cr-...)")
    if reservation is not None and hyperpod:
        errors.append(f"endpoints.{region}: capacity_reservation is for EKS nodes; HyperPod draws on SageMaker "
                      "capacity reservations, which SageMaker associates with the cluster")
    minimum = 0 if on_demand else ep.get("min", 1)
    if "min" in ep and on_demand:
        errors.append(f"endpoints.{region}: 'min' does not apply to on_demand endpoints")
    if not _is_int(minimum) or minimum < 0:
        errors.append(f"endpoints.{region}.min must be an integer >= 0")
    if errors:
        return None, errors
    eks = EksEndpoint(cluster=cluster, namespace=str(namespace), deployment=str(ep["deployment"]), url=url,
                      auth=auth, node_pool=ep.get("node_pool"), role_arn=role, hyperpod=bool(hyperpod),
                      hyperpod_cluster=hp_cluster, hyperpod_instance_group=hp_group,
                      spot_fraction=float(fraction), spot_deployment=spot_dep, spot_fallback_minutes=float(fallback),
                      spot_retry_minutes=float(retry),
                      hyperpod_spot_instance_group=hp_spot, capacity_reservation=reservation)
    return Endpoint(region, str(ep["deployment"]), None, None, minimum, on_demand=bool(on_demand),
                    kind="eks", eks=eks), []


def _parse_eks_blueprint(b: Mapping[str, Any], base_dir: str = "") -> tuple[EksBlueprint | None, list[str]]:
    errors = [f"unknown key '{k}'" for k in sorted(set(b) - _EKS_BLUEPRINT_KEYS)]
    manifest = b.get("manifest", "")
    if not isinstance(manifest, str) or not manifest.endswith((".yaml", ".yml")):
        errors.append("manifest must be the path of a YAML template")
    elif ".." in manifest.replace("\\", "/").split("/") or (base_dir and os.path.isabs(manifest)):
        # The controller bundle keeps the manifest under the same relative path as in the config directory;
        # a path that leaves it (../x.yaml, /abs/x.yaml) cannot be found at run time (round 23).
        errors.append("manifest must be a relative path inside the config file's directory (it is bundled "
                      "with the controller under the same relative path)")
    ints = {"max_replicas": (2, 1, 64), "startup_timeout_seconds": (900, 60, 3600), "node_pool_replicas": (0, 0, 64)}
    values = {}
    for key, (default, lo, hi) in ints.items():
        v = b.get(key, default)
        if not _is_int(v) or not lo <= v <= hi:
            errors.append(f"{key} must be an integer between {lo} and {hi}")
        values[key] = v
    model, model_s3, model_path = b.get("model"), b.get("model_s3"), b.get("model_path", "/models")
    if model is not None and not (isinstance(model, str) and model):
        errors.append("model must be a Hugging Face model id (or a local path inside the image)")
    if model_s3 is not None and not (isinstance(model_s3, str) and _S3_URL_RE.match(model_s3)):
        errors.append("model_s3 must be an s3://bucket/prefix URL ({region} allowed in the bucket name)")
    if model is not None and model_s3 is not None:
        errors.append("set model (Hugging Face) or model_s3 (S3 weights), not both")
    if not (isinstance(model_path, str) and model_path.startswith("/") and ".." not in model_path):
        errors.append("model_path must be an absolute path inside the container")
    if errors:
        return None, errors
    return EksBlueprint(manifest, values["max_replicas"], values["startup_timeout_seconds"],
                        values["node_pool_replicas"], path=os.path.join(base_dir, manifest),
                        model=model, model_s3=model_s3, model_path=model_path), []


def _parse_saturation(t: Mapping[str, Any]) -> tuple[Saturation | None, list[str]]:
    errors = [f"unknown key '{k}'" for k in sorted(set(t) - _SATURATION_KEYS)]
    cap = t.get("per_copy_capacity")
    if not isinstance(cap, (int, float)) or cap <= 0:
        errors.append("per_copy_capacity is required and must be > 0 (for vLLM, about max-num-seqs)")
    values = {k: t.get(k, getattr(Saturation, k)) for k in ("prewarm_at", "spill_at", "close_at", "max_share",
                                                            "max_step")}
    for k, v in values.items():
        if not isinstance(v, (int, float)) or not 0 < v <= 1.5:
            errors.append(f"{k} must be a number in (0, 1.5]")
    if not errors and not values["close_at"] < values["prewarm_at"] <= values["spill_at"]:
        errors.append("need close_at < prewarm_at <= spill_at (the gap stops flapping)")
    if not errors and values["max_share"] > 1:
        errors.append("max_share must be <= 1")
    by_type = t.get("per_copy_capacity_by_type", {})
    if not isinstance(by_type, Mapping):
        errors.append("per_copy_capacity_by_type must be a table of instance type = capacity")
        by_type = {}
    for k, v in by_type.items():
        if not re.match(r"^ml\.[a-z0-9-]+\.[a-z0-9]+$", str(k)):
            errors.append(f"per_copy_capacity_by_type: '{k}' is not an ml.* instance type")
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
            errors.append(f"per_copy_capacity_by_type: {k} must be a number > 0")
    window = t.get("window_seconds", Saturation.window_seconds)
    if not _is_int(window) or not 10 <= window <= 600:
        errors.append("window_seconds must be an integer in [10, 600]")
    if errors:
        return None, errors
    return Saturation(float(cap), *(float(values[k]) for k in ("prewarm_at", "spill_at", "close_at")),
                      window, float(values["max_share"]), float(values["max_step"]),
                      MappingProxyType({str(k): float(v) for k, v in by_type.items()})), []


def _parse_on_demand(region: str, ep: Mapping[str, Any], home: str) -> tuple[Endpoint | None, list[str]]:
    errors = []
    name = str(ep.get("name", ""))
    if region == home:
        errors.append(f"endpoints.{region}: the home endpoint cannot be on_demand")
    if ep.get("on_demand") is not True:
        errors.append(f"endpoints.{region}.on_demand must be true or absent")
    for key in ("variant", "inference_component", "min"):
        if key in ep:
            errors.append(f"endpoints.{region}: '{key}' does not apply to on_demand endpoints")
    if not _ON_DEMAND_NAME_RE.match(name):
        errors.append(f"endpoints.{region}.name '{name}' must be a SageMaker name of at most 54 characters")
    types = tuple(ep.get("instance_types", ()))
    errors += [f"endpoints.{region}.{e}" for e in _check_instance_types(types, required=False)]
    reservation = ep.get("ml_reservation_arn")
    if reservation is not None and not (isinstance(reservation, str) and _ML_RESERVATION_RE.match(reservation)):
        errors.append(f"endpoints.{region}.ml_reservation_arn must be a SageMaker ML capacity reservation ARN")
    if reservation is not None and len(types) > 1:
        errors.append(f"endpoints.{region}: ml_reservation_arn reserves one instance type; list one in instance_types")
    if errors:
        return None, errors
    return Endpoint(region, name, "AllTraffic", None, 0, on_demand=True, instance_types=types,
                    ml_reservation_arn=reservation), []


def _parse_blueprint(b: Mapping[str, Any]) -> tuple[Blueprint | None, list[str]]:
    errors = [f"unknown key '{k}'" for k in sorted(set(b) - _BLUEPRINT_KEYS)]
    image, role, data = b.get("image", ""), b.get("execution_role_arn", ""), b.get("model_data")
    if not isinstance(image, str) or not image:
        errors.append("image is required")
    if not isinstance(role, str) or not _ROLE_RE.match(role):
        errors.append("execution_role_arn must be an IAM role ARN")
    if data is not None and not (isinstance(data, str) and data.startswith("s3://") and data.endswith("/")):
        errors.append("model_data must be an S3 prefix ending in '/' (uncompressed model files)")
    env = b.get("environment", {})
    if not isinstance(env, Mapping) or not all(isinstance(v, str) for v in env.values()):
        errors.append("environment values must be strings")
    types = tuple(b.get("instance_types", ()))
    errors += _check_instance_types(types, required=True)
    ints = {"provision_timeout_seconds": (600, 300, 3600), "startup_timeout_seconds": (1200, 60, 3600),
            "max_instances": (2, 1, 100)}
    values = {}
    for key, (default, lo, hi) in ints.items():
        values[key] = b.get(key, default)
        if not _is_int(values[key]) or not lo <= values[key] <= hi:
            errors.append(f"{key} must be an integer in [{lo}, {hi}]")
    metric, target = b.get("scaling_metric"), b.get("scaling_target")
    if (metric is None) != (target is None):
        errors.append("set scaling_metric and scaling_target together")
    if target is not None and (not isinstance(target, (int, float)) or target <= 0):
        errors.append("scaling_target must be a number > 0")
    isolation = b.get("network_isolation", False)
    if not isinstance(isolation, bool):
        errors.append("network_isolation must be true or false")
    vpc, verrors = _parse_vpc(b.get("vpc", {}))
    errors += verrors
    if errors:
        return None, errors
    return Blueprint(image, role, data, MappingProxyType(dict(env)), types, b.get("inference_ami_version"),
                     values["provision_timeout_seconds"], values["startup_timeout_seconds"],
                     values["max_instances"], metric, None if target is None else float(target),
                     MappingProxyType(vpc), isolation), []


def _parse_vpc(v: Any) -> tuple[dict[str, Vpc], list[str]]:
    """[workloads.blueprint.vpc.<region>] subnets = [...], security_group_ids = [...]."""
    if not isinstance(v, Mapping):
        return {}, ["vpc must be a table of Region = { subnets, security_group_ids }"]
    out, errors = {}, []
    for region, c in v.items():
        where = f"vpc.{region}"
        if not _REGION_RE.match(str(region)):
            errors.append(f"{where}: '{region}' is not a Region name")
            continue
        if not isinstance(c, Mapping):
            errors.append(f"{where} must be a table with subnets and security_group_ids")
            continue
        errors += [f"{where}: unknown key '{k}'" for k in sorted(set(c) - {"subnets", "security_group_ids"})]
        subnets, groups = c.get("subnets", []), c.get("security_group_ids", [])
        if not isinstance(subnets, list) or not 2 <= len(subnets) <= 16 or not all(
                isinstance(x, str) and _SUBNET_RE.match(x) for x in subnets):
            errors.append(f"{where}.subnets must list 2 to 16 subnet IDs (subnet-...), in different "
                          "Availability Zones")
        elif len(set(subnets)) != len(subnets):
            errors.append(f"{where}.subnets has duplicates")
        if not isinstance(groups, list) or not 1 <= len(groups) <= 5 or not all(
                isinstance(x, str) and _SG_RE.match(x) for x in groups):
            errors.append(f"{where}.security_group_ids must list 1 to 5 security group IDs (sg-...)")
        if not any(e.startswith(where) for e in errors):
            out[str(region)] = Vpc(tuple(subnets), tuple(groups))
    return out, errors


def _parse_trigger(t: Mapping[str, Any]) -> tuple[Trigger | None, list[str]]:
    errors = [f"unknown key '{k}'" for k in sorted(set(t) - _TRIGGER_KEYS)]
    for key in ("namespace", "metric"):
        if not isinstance(t.get(key), str) or not t.get(key):
            errors.append(f"{key} is required")
    dims = t.get("dimensions", {})
    if not isinstance(dims, Mapping) or not all(isinstance(v, str) for v in dims.values()):
        errors.append("dimensions must be a table of strings")
    period = t.get("period", 60)
    if period not in (1, 5, 10, 30) and not (_is_int(period) and period >= 60 and period % 60 == 0):
        errors.append("period must be 1, 5, 10, 30 or a multiple of 60")
    if not isinstance(t.get("threshold"), (int, float)):
        errors.append("threshold is required and must be a number")
    comparison = t.get("comparison", ">=")
    if comparison not in _COMPARISONS:
        errors.append(f"comparison must be one of {sorted(_COMPARISONS)}")
    region = t.get("region")
    if region is not None and not (isinstance(region, str) and _REGION_RE.match(region)):
        errors.append(f"region '{region}' is not a Region name")
    if errors:
        return None, errors
    return Trigger(t["namespace"], t["metric"], MappingProxyType(dict(dims)), t.get("stat", "Average"),
                   period, float(t["threshold"]), comparison, region), []


def _check_instance_types(types: tuple, required: bool) -> list[str]:
    if not types:
        return ["instance_types is required"] if required else []
    if len(types) > 5:
        return ["instance_types allows at most 5 entries (Instance Pools limit)"]
    bad = [t for t in types if not (isinstance(t, str) and _INSTANCE_RE.match(t))]
    errors = [f"instance_types: '{t}' is not an ml.* instance type" for t in bad]
    if len(set(types)) != len(types):
        errors.append("instance_types has duplicates")
    return errors


def _check_settings(s: Mapping[str, Any]) -> list[str]:
    errors = []
    for key in ("stall_minutes", "hunt_timeout_minutes", "cooldown_minutes", "drain_minutes", "ice_lookback_minutes",
                "down_minutes", "unobservable_minutes", "grow_timeout_minutes"):
        if not _is_number(s[key]) or s[key] < 0:
            errors.append(f"{key} must be a number >= 0")
    for key in ("hunt_parallelism", "clean_windows", "max_overflow_regions"):
        if not _is_int(s[key]) or s[key] < 1:
            errors.append(f"{key} must be an integer >= 1")
    ramp = s["ramp"]
    if (not isinstance(ramp, list) or not ramp
            or not all(_is_number(x) and 0 < x <= 1 for x in ramp)
            or ramp != sorted(ramp)):
        errors.append("ramp must be a non-empty ascending list of shares in (0, 1]")
    return errors
