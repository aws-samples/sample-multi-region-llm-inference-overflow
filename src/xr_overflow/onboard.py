# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Interactive set-up: asks the questions that make a config.toml, then checks it.

    python -m xr_overflow.onboard [-o config.toml] [--no-discover]

With AWS credentials, it reads your home endpoint (endpoint config, model, inference component)
to propose answers: endpoint and component names, image, model data, execution role, instance
types, and the container's concurrency limit. Nothing is created or changed in your account.
Every answer can be typed by hand; press Enter to accept the value in brackets.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Callable

from .capacity import CONCURRENCY_ENV as _CONCURRENCY_ENV

_SECRET_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|CREDENTIAL|PRIVATE_KEY)", re.I)
from .config import _REGION_RE, ConfigError, parse_config

Ask = Callable[[str], str]
GPU_DEFAULT_TYPES = ["ml.g7.2xlarge", "ml.g7e.2xlarge", "ml.g6e.xlarge"]


# ---------------------------------------------------------------------------- prompts

class Prompter:
    def __init__(self, ask: Ask = input, out=sys.stdout):
        self.ask_raw, self.out = ask, out

    def say(self, text: str = "") -> None:
        print(text, file=self.out)

    def text(self, question: str, default: str | None = None, check: Callable[[str], str | None] | None = None,
             optional: bool = False) -> str:
        while True:
            hint = f" [{default}]" if default not in (None, "") else (" (optional)" if optional else "")
            value = self.ask_raw(f"{question}{hint}: ").strip()
            if not value and default not in (None, ""):
                value = default
            if not value and optional:
                return ""
            if not value:
                self.say("  An answer is required.")
                continue
            problem = check(value) if check else None
            if problem:
                self.say(f"  {problem}")
                continue
            return value

    def yes(self, question: str, default: bool = True) -> bool:
        while True:
            value = self.ask_raw(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
            if not value:
                return default
            if value in ("y", "yes", "n", "no"):
                return value.startswith("y")
            self.say("  Answer y or n.")

    def choice(self, question: str, options: list[tuple[str, str]], default: str) -> str:
        self.say(question)
        for key, label in options:
            self.say(f"  {key}) {label}")
        keys = [k for k, _ in options]
        return self.text("Choice", default, lambda v: None if v in keys else f"Pick one of {', '.join(keys)}")

    def number(self, question: str, default: float, minimum: float = 0, integer: bool = False) -> float:
        def check(v: str) -> str | None:
            try:
                n = int(v) if integer else float(v)
            except ValueError:
                return "Enter a number."
            return None if n >= minimum else f"Must be at least {minimum}."
        value = self.text(question, str(int(default) if integer else default), check)
        return int(value) if integer else float(value)

    def regions(self, question: str, default: list[str]) -> list[str]:
        def check(v: str) -> str | None:
            bad = [r for r in _split(v) if not _REGION_RE.match(r)]
            return f"Not Region names: {', '.join(bad)}" if bad else None
        return _split(self.text(question, ", ".join(default), check))


def _split(value: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,\s]+", value) if x.strip()]


def _name_check(max_len: int = 63) -> Callable[[str], str | None]:
    pattern = re.compile(r"^[a-zA-Z0-9](-*[a-zA-Z0-9]){0,%d}$" % (max_len - 1))
    return lambda v: None if pattern.match(v) else f"Use letters, digits and hyphens, at most {max_len} characters."


# ---------------------------------------------------------------------------- discovery (read-only)

class Discovery:
    """Reads the home endpoint to propose answers. Every method returns {} on any error."""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self._boto3 = None
        if enabled:
            try:
                import boto3
                self._boto3 = boto3
                boto3.client("sts").get_caller_identity()
            except Exception:  # noqa: BLE001 - no credentials: just ask
                self._boto3 = None

    @property
    def on(self) -> bool:
        return self._boto3 is not None

    def _sm(self, region: str):
        return self._boto3.client("sagemaker", region_name=region)

    def endpoints(self, region: str) -> list[str]:
        if not self.on:
            return []
        try:
            out, kw = [], {"MaxResults": 100, "StatusEquals": "InService"}
            while True:
                r = self._sm(region).list_endpoints(**kw)
                out += [e["EndpointName"] for e in r["Endpoints"]]
                if "NextToken" not in r:
                    return out
                kw["NextToken"] = r["NextToken"]
        except Exception:  # noqa: BLE001
            return []

    def components(self, region: str, endpoint: str) -> list[str]:
        if not self.on:
            return []
        try:
            r = self._sm(region).list_inference_components(EndpointNameEquals=endpoint, MaxResults=100)
            return [c["InferenceComponentName"] for c in r["InferenceComponents"]]
        except Exception:  # noqa: BLE001
            return []

    def describe_home(self, region: str, endpoint: str, component: str | None) -> dict[str, Any]:
        """Proposed blueprint values from the running home endpoint."""
        if not self.on:
            return {}
        sm, found = self._sm(region), {}
        try:
            ep = sm.describe_endpoint(EndpointName=endpoint)
            cfg = sm.describe_endpoint_config(EndpointConfigName=ep["EndpointConfigName"])
            pv = cfg["ProductionVariants"][0]
            found["variant"] = pv["VariantName"]
            if pv.get("InstancePools"):
                found["instance_types"] = [p["InstanceType"] for p in sorted(pv["InstancePools"],
                                                                            key=lambda p: p["Priority"])]
            elif pv.get("InstanceType"):
                found["instance_types"] = [pv["InstanceType"]]
            if pv.get("InferenceAmiVersion"):
                found["inference_ami_version"] = pv["InferenceAmiVersion"]
            model_name = pv.get("ModelName")
            container: dict[str, Any] = {}
            if component:
                spec = sm.describe_inference_component(InferenceComponentName=component).get("Specification", {})
                model_name = spec.get("ModelName") or model_name
                container = spec.get("Container") or {}
            if model_name:
                model = sm.describe_model(ModelName=model_name)
                container = {**(model.get("PrimaryContainer") or {}), **container}
                found["execution_role_arn"] = model.get("ExecutionRoleArn")
                vpc = model.get("VpcConfig") or {}
                if vpc.get("Subnets"):
                    found["vpc_home"] = {"subnets": list(vpc["Subnets"]),
                                         "security_group_ids": list(vpc.get("SecurityGroupIds") or [])}
                if model.get("EnableNetworkIsolation"):
                    found["network_isolation"] = True
            image = container.get("Image") or container.get("DeployedImage", {}).get("SpecifiedImage")
            if image:
                # The ECR registry account of AWS Deep Learning Containers differs in some Regions
                # (opt-in Regions among them); the validator reports a wrong one as "image not found".
                found["image"] = image.replace(f".dkr.ecr.{region}.", ".dkr.ecr.{region}.")
            env = container.get("Environment") or {}
            found["environment"] = dict(env)
            source = (container.get("ModelDataSource") or {}).get("S3DataSource") or {}
            data = source.get("S3Uri") or container.get("ModelDataUrl") or container.get("ArtifactUrl")
            if data:
                found["model_data_raw"] = data
                found["model_data"] = data.replace(region, "{region}") if region in data else data
            for key in _CONCURRENCY_ENV:
                if str(env.get(key, "")).isdigit():
                    found["per_copy_capacity"] = int(env[key])
                    break
        except Exception as e:  # noqa: BLE001
            found["error"] = str(e)[:200]
        return found


# ---------------------------------------------------------------------------- questions

def ask_workload(p: Prompter, d: Discovery, index: int, measure: Callable[..., Any] | None = None
                 ) -> dict[str, Any]:
    p.say(f"\n=== Workload {index} ===")
    p.say("A workload is one model served by one home endpoint, with its fallback Regions.")
    w: dict[str, Any] = {"id": p.text("Workload id (letters, digits, - and _)", None,
                                      lambda v: None if re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$", v)
                                      else "Use letters, digits, - and _, at most 64 characters.")}
    home = p.text("Home Region (where the endpoint normally serves)", "us-east-1",
                  lambda v: None if _REGION_RE.match(v) else "Not a Region name.")
    w["home"] = home
    p.say("\nResidency: the controller will only ever use Regions in this list, for this workload.")
    p.say("Include the home Region and every Region where requests may be served (data residency!).")
    allowed = p.regions("Allowed Regions", [home])
    if home not in allowed:
        allowed.insert(0, home)
    w["allowed_regions"] = allowed

    # Home endpoint
    p.say(f"\n--- Home endpoint in {home} ---")
    found_eps = d.endpoints(home)
    if found_eps:
        p.say("In-service endpoints found: " + ", ".join(found_eps[:20]) + (" ..." if len(found_eps) > 20 else ""))
    home_name = p.text("Home endpoint name", found_eps[0] if len(found_eps) == 1 else None, _name_check())
    comps = d.components(home, home_name)
    if comps:
        p.say("Inference components on it: " + ", ".join(comps))
    use_ic = p.yes("Does the home endpoint host the model in an inference component?", bool(comps))
    home_ep: dict[str, Any] = {"name": home_name, "min": 1}
    component = None
    if use_ic:
        component = p.text("Inference component name", comps[0] if len(comps) == 1 else None, _name_check())
        home_ep["inference_component"] = component
    found = d.describe_home(home, home_name, component)
    if found.get("error"):
        p.say(f"  (Could not read the endpoint to propose values: {found['error']})")
    elif found:
        p.say("  Read the home endpoint: proposals below come from it.")
    if not use_ic and found.get("variant") and found["variant"] != "AllTraffic":
        home_ep["variant"] = found["variant"]
    w["endpoints"] = {home: home_ep}

    v = p.text("Model version tag (fallbacks must carry xr:model-version=<value>)", None, optional=True)
    if v:
        w["model_version"] = v

    # Fallbacks
    p.say("\n--- Fallback Regions ---")
    p.say("For each allowed Region, choose how it can take overflow traffic:")
    p.say("  warm      an endpoint that always runs (>= 1 instance): spill at once, pays 24/7")
    p.say("  cold      an inference component at 0 copies that exists already: about 10-20 min to serve")
    p.say("  on-demand nothing exists until needed; the controller creates it: about 7-10 min to serve")
    for region in [r for r in allowed if r != home]:
        kind = p.choice(f"{region}:", [("1", "on-demand (recommended)"), ("2", "cold"), ("3", "warm"),
                                       ("4", "not used")], "1")
        if kind == "4":
            continue
        short = re.sub(r"[^a-z0-9]", "", region)
        if kind == "1":
            w["endpoints"][region] = {"name": p.text("  Name for the endpoint the controller will create",
                                                     f"{w['id'][:30]}-{short}-od".lower().replace("_", "-"),
                                                     _name_check(54)), "on_demand": True}
            if p.yes("  Use a different instance type list in this Region?", False):
                w["endpoints"][region]["instance_types"] = _types(p, "  Instance types", GPU_DEFAULT_TYPES)
        else:
            ep_name = p.text("  Existing endpoint name", None, _name_check())
            entry: dict[str, Any] = {"name": ep_name, "min": 0 if kind == "2" else 1}
            if kind == "2" or p.yes("  Does it host an inference component?", use_ic):
                entry["inference_component"] = p.text("  Inference component name", f"{ep_name}-ic", _name_check())
            w["endpoints"][region] = entry
    if len(w["endpoints"]) < 2:
        p.say("  At least one fallback is needed; the workload will fail validation without one.")

    if any(e.get("on_demand") for e in w["endpoints"].values()):
        w["blueprint"] = ask_blueprint(p, found, home,
                                       [r for r, e in w["endpoints"].items() if e.get("on_demand")])

    # Spill signals
    p.say("\n--- When to spill ---")
    p.say("Always on: stalled scale-out, insufficient-capacity and quota errors, and home down.")
    if p.yes("Add the saturation signal (recommended for LLM serving)?", True):
        sat = ask_capacity(p, w, found, home, home_ep, measure)
        if p.yes("  Tune thresholds (defaults: pre-warm 0.7, spill 0.9, close 0.6)?", False):
            sat["prewarm_at"] = p.number("  prewarm_at", 0.7, 0.01)
            sat["spill_at"] = p.number("  spill_at", 0.9, 0.01)
            sat["close_at"] = p.number("  close_at", 0.6, 0.01)
        w["saturation"] = sat
    if p.yes("Add a CloudWatch trigger metric (for example p90 latency)?", False):
        w["trigger"] = ask_trigger(p, w, home_ep)

    p.say("\n--- Timing ---")
    if p.yes("Keep the default timings (stall 4 min, cooldown 15 min, drain 5 min, home down 2 min)?", True):
        pass
    else:
        for key, default in (("stall_minutes", 4), ("cooldown_minutes", 15), ("drain_minutes", 5),
                             ("down_minutes", 2), ("hunt_parallelism", 2), ("hunt_timeout_minutes", 15)):
            w[key] = p.number(f"  {key}", default, 1 if key == "hunt_parallelism" else 0,
                              integer=key == "hunt_parallelism")
    if p.yes("Spill when the home Region cannot even be observed (API outage)? Off is safer.", False):
        w["unobservable_minutes"] = p.number("  Minutes unobservable before treating home as down", 5, 1)
    return w


def _instance_types(w: dict[str, Any], found: dict[str, Any]) -> list[str]:
    """Every instance type this workload may run on: home, blueprint, per-Region overrides."""
    seen: list[str] = []
    for t in [*(found.get("instance_types") or []), *(w.get("blueprint", {}).get("instance_types") or []),
              *(t for e in w["endpoints"].values() for t in e.get("instance_types") or [])]:
        if t not in seen:
            seen.append(t)
    return seen


def ask_capacity(p: Prompter, w: dict[str, Any], found: dict[str, Any], home: str, home_ep: dict[str, Any],
                 measure: Callable[..., Any] | None) -> dict[str, Any]:
    """per_copy_capacity (and per instance type): typed in if measured, or measured now (optional)."""
    limit = found.get("per_copy_capacity")
    types = _instance_types(w, found)
    p.say("  per_copy_capacity is the setting that depends most on the model: the concurrent requests")
    p.say("  one copy serves before latency degrades. It depends on the model, the container settings,")
    p.say("  the instance type and your prompt and output lengths.")
    if limit:
        p.say(f"  The container's concurrency limit is {limit} (from its environment): an upper bound.")
    measured: dict[str, int] = {}
    if p.yes("  Have you measured it already (for example with python -m xr_overflow.capacity)?", False):
        for t in types or ["(all instance types)"]:
            measured[t] = int(p.number(f"  Concurrent requests one copy serves well on {t}", limit or 32, 1,
                                       integer=True))
    elif measure is not None and p.yes("  Measure it now? This sends load to an endpoint you choose for about "
                                       "10-15 minutes; use a test endpoint, not production.", False):
        region = p.text("  Region of the test endpoint", home,
                        lambda v: None if _REGION_RE.match(v) else "Not a Region name.")
        endpoint = p.text("  Test endpoint name", home_ep["name"] if region == home else None, _name_check())
        component = p.text("  Its inference component (empty for none)",
                           home_ep.get("inference_component") if endpoint == home_ep["name"] else None,
                           optional=True) or None
        body = p.text("  File with a representative request (JSON, or JSONL with several)", None, optional=True)
        result = measure(region, endpoint, component, body)
        if result and result.get("per_copy_capacity"):
            itype = result.get("instance_type") or "(measured type)"
            if "," in itype:  # an Instance Pool reports every type; the measurement is for the one running
                p.say(f"  The test endpoint uses an Instance Pool ({itype}); say which type served the test.")
                itype = p.text("  Instance type that served the measurement", itype.split(",")[0].strip())
            measured[itype] = int(p.number(f"  Concurrent requests one copy serves well on {itype}",
                                           result["per_copy_capacity"], 1, integer=True))
            for t in [t for t in types if t != itype]:
                measured[t] = int(p.number(f"  ... and on {t} (measure it separately for a real number)",
                                           measured[itype], 1, integer=True))
        else:
            p.say("  No measurement; enter a value by hand.")
    if not measured:
        p.say("  Not measured: using the container limit for now. Measure it before production:")
        p.say("    python -m xr_overflow.capacity --region <r> --endpoint <test endpoint> --body <request.json>")
        cap = int(p.number("  Concurrent requests one copy serves well (vLLM: max-num-seqs)", limit or 32, 1,
                           integer=True))
        return {"per_copy_capacity": cap}
    values = list(measured.values())
    base = max(set(values), key=values.count)  # the most common value; the others go by type
    sat: dict[str, Any] = {"per_copy_capacity": base}
    by_type = {t: v for t, v in measured.items() if v != base and t.startswith("ml.")}
    if by_type:
        sat["per_copy_capacity_by_type"] = by_type
    return sat


def ask_blueprint(p: Prompter, found: dict[str, Any], home: str,
                  on_demand_regions: list[str] | None = None) -> dict[str, Any]:
    p.say("\n--- Blueprint for on-demand endpoints ---")
    p.say("Write {region} where the value depends on the Region; SageMaker needs the image and the")
    p.say("model files in the same Region as the endpoint.")
    b: dict[str, Any] = {}
    b["image"] = p.text("Container image URI", found.get("image"),
                        lambda v: None if "{region}" in v or not re.search(r"\.dkr\.ecr\.", v)
                        else "Use {region} in the ECR host, for example 123456789012.dkr.ecr.{region}.amazonaws.com/...")
    b["execution_role_arn"] = p.text("Execution role ARN (pulls the image, reads the model)",
                                     found.get("execution_role_arn"),
                                     lambda v: None if re.match(r"^arn:aws[a-z-]*:iam::\d{12}:role/", v)
                                     else "Not an IAM role ARN.")
    raw = found.get("model_data_raw", "")
    if raw.endswith(".tar.gz"):
        p.say(f"  The home model is a tarball ({raw}); the blueprint needs uncompressed files under a prefix.")
    data = p.text("S3 prefix with uncompressed model files, ending in /", found.get("model_data")
                  if str(found.get("model_data", "")).endswith("/") else None,
                  lambda v: None if v.startswith("s3://") and v.endswith("/") else "Use s3://bucket/prefix/",
                  optional=True)
    if data:
        b["model_data"] = data
        if "{region}" not in data:
            p.say("  Note: without {region}, every Region reads this one bucket (cross-Region S3 reads).")
    b["instance_types"] = _types(p, "Instance types, in priority order (max 5)", found.get("instance_types")
                                 or GPU_DEFAULT_TYPES)
    if found.get("inference_ami_version") or p.yes("Does the image need a specific inference AMI (CUDA 13)?", False):
        b["inference_ami_version"] = p.text("Inference AMI version", found.get("inference_ami_version")
                                            or "al2023-ami-sagemaker-inference-gpu-4-1")
    env = dict(found.get("environment") or {})
    secret_like = sorted(k for k in env if _SECRET_RE.search(k))
    for k in secret_like:
        env.pop(k)  # never written to config.toml: it is bundled into the Lambda asset
    if secret_like:
        p.say("  Dropped from the home container environment (secret-looking names, keep them out of "
              "config.toml and read them from Secrets Manager in the container): " + ", ".join(secret_like))
    if env:
        p.say("  Other home container environment variables: " + ", ".join(sorted(env)))
        p.say("  config.toml is bundled into the controller Lambda; only copy values that are not secrets.")
        if not p.yes("  Copy them into the on-demand blueprint?", False):
            env = {}
    if env:
        b["environment"] = env
    b["max_instances"] = p.number("Most instances an overflow endpoint may scale to", 2, 1, integer=True)
    _ask_network(p, found, b, on_demand_regions or [])
    return b


def _ask_network(p: Prompter, found: dict[str, Any], b: dict[str, Any], regions: list[str]) -> None:
    """VpcConfig per on-demand Region (a VPC belongs to one Region) and network isolation."""
    home_vpc = found.get("vpc_home")
    if home_vpc:
        p.say(f"  The home model runs in a VPC (subnets {', '.join(home_vpc['subnets'])}). Those subnets exist only")
        p.say("  in the home Region: each on-demand Region needs its own subnets and security groups.")
    if regions and p.yes("Should on-demand endpoints run their containers in a VPC?", bool(home_vpc)):
        vpc: dict[str, Any] = {}
        for r in regions:
            p.say(f"  {r}: at least two subnets in different Availability Zones, with a route to S3")
            p.say("  (an S3 VPC endpoint, or a NAT gateway).")
            vpc[r] = {
                "subnets": _ids(p, f"  {r} subnet IDs, comma-separated", "subnet-", 2, 16),
                "security_group_ids": _ids(p, f"  {r} security group IDs, comma-separated", "sg-", 1, 5)}
        b["vpc"] = vpc
        p.say("  The execution role then needs ec2:CreateNetworkInterface and related permissions; the")
        p.say("  account check (scripts/check.sh) verifies them.")
    if p.yes("Network isolation (the container gets no network access at all)?",
             bool(found.get("network_isolation"))):
        b["network_isolation"] = True


def _ids(p: Prompter, question: str, prefix: str, lo: int, hi: int) -> list[str]:
    def check(v: str) -> str | None:
        ids = [x.strip() for x in v.split(",") if x.strip()]
        if not lo <= len(ids) <= hi or not all(re.match(rf"^{prefix}[0-9a-f]{{8,17}}$", x) for x in ids):
            return f"Give {lo} to {hi} IDs starting with {prefix}, separated by commas."
        return None
    return [x.strip() for x in p.text(question, None, check).split(",") if x.strip()]


def ask_trigger(p: Prompter, w: dict[str, Any], home_ep: dict[str, Any]) -> dict[str, Any]:
    if home_ep.get("inference_component"):
        dims = {"InferenceComponentName": home_ep["inference_component"]}
    else:
        dims = {"EndpointName": home_ep["name"], "VariantName": home_ep.get("variant", "AllTraffic")}
    kind = p.choice("Which metric?", [("1", "ModelLatency p90 (SageMaker, microseconds)"),
                                      ("2", "Router RequestLatency p90 (needs Router metrics_namespace)"),
                                      ("3", "another CloudWatch metric")], "1")
    if kind == "1":
        seconds = p.number("  Spill when p90 model latency exceeds (seconds)", 10, 0.1)
        return {"namespace": "AWS/SageMaker", "metric": "ModelLatency", "dimensions": dims, "stat": "p90",
                "period": 60, "threshold": seconds * 1_000_000, "comparison": ">="}
    if kind == "2":
        seconds = p.number("  Spill when p90 latency seen by callers exceeds (seconds)", 10, 0.1)
        region = p.text("  Region where routers publish metrics", w["home"],
                        lambda v: None if _REGION_RE.match(v) else "Not a Region name.")
        return {"namespace": "XrOverflow/Router", "metric": "RequestLatency", "stat": "p90", "period": 60,
                "dimensions": {"Workload": w["id"], "Region": w["home"]}, "threshold": seconds,
                "comparison": ">=", "region": region}
    t: dict[str, Any] = {"namespace": p.text("  Namespace"), "metric": p.text("  Metric name"),
                         "stat": p.text("  Statistic", "Average"), "period": 60}
    t["dimensions"] = {}
    while p.yes("  Add a dimension?", not t["dimensions"]):
        t["dimensions"][p.text("    Name")] = p.text("    Value")
    t["threshold"] = p.number("  Threshold", 0, -1e18)
    t["comparison"] = p.text("  Comparison (>, >=, <, <=)", ">=",
                             lambda v: None if v in (">", ">=", "<", "<=") else "Use >, >=, < or <=.")
    return t


def _types(p: Prompter, question: str, default: list[str]) -> list[str]:
    def check(v: str) -> str | None:
        types = _split(v)
        if not 1 <= len(types) <= 5:
            return "Give 1 to 5 instance types."
        bad = [t for t in types if not re.match(r"^ml\.[a-z0-9-]+\.[a-z0-9]+$", t)]
        return f"Not ml.* instance types: {', '.join(bad)}" if bad else None
    return _split(p.text(question, ", ".join(default), check))


# ---------------------------------------------------------------------------- TOML output

def to_toml(config: dict[str, Any]) -> str:
    lines = ["# Written by python -m xr_overflow.onboard. See README.md for every key.", ""]
    if config.get("defaults"):
        lines.append("[defaults]")
        lines += [f"{k} = {_val(v)}" for k, v in config["defaults"].items()]
        lines.append("")
    if config.get("limits"):
        lines.append("[limits]")
        lines += [f"{k} = {_val(v)}" for k, v in config["limits"].items()]
        lines.append("")
    for n in config.get("caller_networks") or []:
        lines.append("[[caller_networks]]")
        lines += [f"{k} = {_val(v)}" for k, v in n.items() if not isinstance(v, dict)]
        for k, v in n.items():
            if isinstance(v, dict):
                _table(lines, f"caller_networks.{k}", v)
        lines.append("")
    for w in config["workloads"]:
        lines.append("[[workloads]]")
        tables = {}
        for k, v in w.items():
            if isinstance(v, dict) and k != "dimensions":
                tables[k] = v
            else:
                lines.append(f"{k} = {_val(v)}")
        for name in ("saturation", "trigger", "blueprint"):
            if name in tables:
                _table(lines, f"workloads.{name}", tables[name])
        for region, ep in tables.get("endpoints", {}).items():
            _table(lines, f"workloads.endpoints.{region}", ep)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _table(lines: list[str], name: str, data: dict[str, Any]) -> None:
    lines += ["", f"[{name}]"]
    nested = {k: v for k, v in data.items() if isinstance(v, dict) and k != "dimensions"}
    lines += [f"{_key(k)} = {_val(v)}" for k, v in data.items() if k not in nested]
    for k, v in nested.items():
        _table(lines, f"{name}.{k}", v)


def _val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_val(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_val(x)}" for k, x in v.items()) + " }"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _key(k: str) -> str:
    return k if re.match(r"^[A-Za-z0-9_-]+$", k) else _val(k)


# ---------------------------------------------------------------------------- main

def _measure_with_probe(out) -> Callable[..., Any]:
    """Runs xr_overflow.capacity from onboarding; returns {per_copy_capacity, instance_type} or None."""
    def run_probe(region: str, endpoint: str, component: str | None, body: str) -> dict[str, Any] | None:
        from . import capacity
        try:
            result = capacity.measure(region, endpoint, component, capacity.load_bodies(body) if body else None,
                                      None, 60, 1.5, 0.01, out=out, check_metric=False)
        except Exception as e:  # noqa: BLE001
            print(f"  Measurement failed: {str(e)[:200]}", file=out)
            return None
        if result is None:
            return None
        rec, report = result
        capacity.print_result(rec, report, out)
        return {"per_copy_capacity": rec.per_copy_capacity, "instance_type": report.get("instance_type")}
    return run_probe


def run(ask: Ask = input, out=sys.stdout, discover: bool = True) -> dict[str, Any]:
    p = Prompter(ask, out)
    d = Discovery(discover)
    p.say("Multi-Region overflow set-up. Nothing is created or changed in your account.")
    p.say("Reading your account to propose answers." if d.on else
          "No AWS credentials found (or --no-discover): every answer is typed by hand.")
    config: dict[str, Any] = {"workloads": []}
    while True:
        config["workloads"].append(ask_workload(p, d, len(config["workloads"]) + 1,
                                                _measure_with_probe(out) if d.on else None))
        if not p.yes("\nAdd another workload?", False):
            break
    p.say("\n--- Limit ---")
    p.say("A cap on instances the controller may run at once across all workloads (on-demand endpoints and")
    p.say("pre-warmed cold fallbacks), as a guard against a wrong config or runaway costs. SageMaker quotas")
    p.say("still apply below it.")
    if p.yes("Set max_total_instances?", True):
        suggest = 0
        for w in config["workloads"]:
            n_od = sum(1 for e in w["endpoints"].values() if e.get("on_demand"))
            per = int(w.get("blueprint", {}).get("max_instances", 2))
            suggest += min(n_od, int(w.get("max_overflow_regions", 1)) + 1) * per + \
                sum(1 for e in w["endpoints"].values() if e.get("min") == 0)
        config["limits"] = {"max_total_instances": int(p.number("  max_total_instances", max(suggest, 1), 1,
                                                                integer=True))}
    nets = ask_caller_networks(p, config["workloads"])
    if nets:
        config["caller_networks"] = nets
    return config


def ask_caller_networks(p: Prompter, workloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """[[caller_networks]]: callers in a VPC without internet access must reach every Region's API."""
    regions = sorted({r for w in workloads for r in w["endpoints"]})
    p.say("\n--- Callers' network ---")
    p.say("The router calls each Region's SageMaker Runtime API directly. A caller with internet access or a")
    p.say("NAT gateway reaches every Region as is. A caller in a VPC without a route to the internet (for")
    p.say("example an EKS cluster that only uses interface endpoints) reaches only its own Region.")
    nets: list[dict[str, Any]] = []
    while p.yes("Do callers run in a VPC without internet access?" if not nets else "Add another caller network?",
                False):
        n: dict[str, Any] = {"id": p.text("  Name for this caller network (letters, digits, -)", "eks" if not nets else None,
                                          lambda v: None if re.match(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,30}$", v)
                                          else "Letters, digits and -, at most 31 characters.")}
        n["region"] = p.text("  Region of the callers' VPC", workloads[0]["home"],
                             lambda v: None if _REGION_RE.match(v) else "Not a Region name.")
        n["cidrs"] = _split(p.text("  The callers' VPC CIDRs, comma-separated", None, _check_cidrs))
        mode = p.choice("  How should they reach the other Regions?", [
            ("1", "private: an interface endpoint per Region, attached to your Transit Gateway (no internet path)"),
            ("2", "nat: through your NAT gateway, with a firewall allow list of the SageMaker host names")], "1")
        n["mode"] = "private" if mode == "1" else "nat"
        if n["mode"] == "private":
            others = [r for r in regions if r != n["region"]]
            p.say(f"  Endpoints will be created in: {', '.join(others)}. Each needs your Transit Gateway in that")
            p.say("  Region, already routed to the callers' VPC (peered with its Transit Gateway if the Regions differ).")
            n["transit_gateways"] = {r: p.text(f"  Transit Gateway ID in {r}", None,
                                               lambda v: None if re.match(r"^tgw-[0-9a-f]{8,17}$", v) else "Use tgw-...")
                                     for r in others}
            p.say("  Each endpoint VPC gets 10.255.<n>.0/24 unless that overlaps; set endpoint_vpc_cidrs to choose.")
        else:
            extra = p.text("  Other host names to allow, comma-separated (for example sts.<region>.amazonaws.com)", None,
                           optional=True)
            if extra:
                n["extra_domains"] = _split(extra)
        nets.append(n)
        p.say("  Deploy with: cd infra && cdk deploy -c caller_network=true " +
              ("'XrOverflowNet-" + n["id"] + "-*'" if n["mode"] == "private" else "XrOverflowEgress-" + n["id"]))
        p.say("  Then run python -m xr_overflow.netcheck from inside the callers' VPC.")
    return nets


def _check_cidrs(v: str) -> str | None:
    import ipaddress
    for c in _split(v):
        try:
            net = ipaddress.ip_network(c, strict=True)
        except ValueError:
            return f"'{c}' is not a CIDR."
        if net.version != 4 or not net.is_private:  # nosemgrep: is-function-without-parentheses - ipaddress's is_private is a property
            return f"'{c}' must be a private IPv4 range."
    return None if _split(v) else "Give at least one CIDR."


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Create config.toml by answering questions.")
    ap.add_argument("-o", "--output", default="config.toml")
    ap.add_argument("--no-discover", action="store_true", help="do not read the account to propose answers")
    a = ap.parse_args(argv)
    out = Path(a.output)
    if out.exists() and input(f"{out} exists. Overwrite? [y/N]: ").strip().lower() not in ("y", "yes"):
        print("Nothing written.")
        return 1
    config = run(discover=not a.no_discover)
    text = to_toml(config)
    try:
        import tomllib
        parse_config(tomllib.loads(text), {})
    except ConfigError as e:
        print(f"\nThe answers do not make a valid config yet:\n{e}\n")
        bad = out.with_suffix(out.suffix + ".draft")
        bad.write_text(text)
        print(f"Saved as {bad}; fix it by hand or run onboarding again.")
        return 1
    out.write_text(text)
    print(f"\nWrote {out}. Next steps (README, 'Get started: set up, test, then go to production'):")
    print(f"  1. scripts/check.sh {out}                      offline checks + account checks")
    print(f"  2. python -m xr_overflow.plan {out}            what the controller would decide now")
    print(f"  3. python -m xr_overflow.drill {out} ...       bring up one fallback, invoke it, remove it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
