# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Measure per_copy_capacity: how many concurrent requests one copy serves before latency degrades.

    python -m xr_overflow.capacity --region us-east-1 --endpoint my-test-endpoint \\
        [--inference-component my-ic] --body request.json [--levels 1,2,4,8,16,24,32,48,64]

Optional. If you already know the number for your model, instance type and traffic, put it in
[workloads.saturation] directly (onboarding asks for it).

It sends closed-loop load to ONE endpoint: at each level, N workers each send the next request as
soon as the previous one returns, for --stage-seconds. Use a test endpoint with the same model,
container settings and instance type as production, not one that serves production traffic.
The result is only as good as the request body: use requests like your real ones (prompt and
output length change the answer). --body may be one JSON request or a JSONL file of several.

The recommended capacity is the highest level where the latency stays within --latency-factor x
the single-request latency and the error rate within --max-error-rate, divided by the copies (or
instances) serving. Latency is checked two ways: the p90 of the requests, and the closed-loop mean
level / throughput (Little's law), which also counts requests a busy container left waiting. Nothing is created or changed in the account.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

# Environment variables that hold a container's concurrency limit, by serving framework.
CONCURRENCY_ENV = ("SM_VLLM_MAX_NUM_SEQS", "OPTION_MAX_ROLLING_BATCH_SIZE", "MAX_CONCURRENT_REQUESTS",
                   "SM_SGLANG_MAX_RUNNING_REQUESTS")
DEFAULT_LEVELS = (1, 2, 4, 8, 16, 24, 32, 48, 64)


@dataclass
class Stage:
    level: int
    seconds: float
    ok: int = 0
    errors: int = 0
    latencies: list[float] = field(default_factory=list, repr=False)
    error_kinds: dict[str, int] = field(default_factory=dict)

    @property
    def throughput(self) -> float:
        return self.ok / self.seconds if self.seconds else 0.0

    @property
    def mean_latency(self) -> float | None:
        """Little's law for a closed loop: level / throughput. Unlike the samples, it includes the
        wait of requests that a busy container left queued for most of the stage."""
        return self.level / self.throughput if self.throughput else None

    @property
    def error_rate(self) -> float:
        n = self.ok + self.errors
        return self.errors / n if n else 1.0

    def pct(self, q: float) -> float | None:
        if not self.latencies:
            return None
        xs = sorted(self.latencies)
        return xs[min(len(xs) - 1, int(q * len(xs)))]

    def summary(self) -> dict[str, Any]:
        return {"level": self.level, "requests": self.ok, "errors": self.errors,
                "throughput_rps": round(self.throughput, 3), "p50_s": _r(self.pct(0.5)), "p90_s": _r(self.pct(0.9)),
                "mean_latency_s": _r(self.mean_latency),
                "error_kinds": self.error_kinds}


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 3)


@dataclass
class Recommendation:
    per_copy_capacity: int | None
    endpoint_level: int | None       # highest level that met both limits, for the whole endpoint
    copies: int
    baseline_p90_s: float | None
    baseline_mean_s: float | None
    plateau_level: int | None        # first level whose throughput gained < 5% over the level before
    reason: str


def recommend(stages: Sequence[Stage], copies: int, latency_factor: float = 1.5,
              max_error_rate: float = 0.01) -> Recommendation:
    """The knee: highest level within the latency and error limits, per copy.

    Both the p90 of the samples and the closed-loop mean latency (level / throughput) must stay
    within latency_factor of their values at the lowest level."""
    copies = max(1, copies)
    measured = [s for s in stages if s.ok]
    if not measured:
        return Recommendation(None, None, copies, None, None, None, "no successful requests")
    base, base_mean = measured[0].pct(0.9), measured[0].mean_latency
    good = None
    for s in measured:
        if (s.error_rate > max_error_rate or s.pct(0.9) > latency_factor * base
                or s.mean_latency > latency_factor * base_mean):
            break
        good = s
    plateau = None
    for prev, s in zip(measured, measured[1:]):
        if s.throughput < 1.05 * prev.throughput:
            plateau = s.level
            break
    if good is None:
        return Recommendation(None, None, copies, _r(base), _r(base_mean), plateau,
                              "even the lowest level failed the limits")
    reason = (f"latency within {latency_factor}x of the single-request level (p90 {base:.2f} s) and errors "
              f"<= {max_error_rate:.0%} up to {good.level} concurrent requests")
    if good is measured[-1]:
        reason += "; the highest level tested still passed: test higher levels to find the limit"
    return Recommendation(max(1, good.level // copies), good.level, copies, _r(base), _r(base_mean), plateau,
                          reason)


def run_stages(invoke: Callable[[bytes], None], bodies: Sequence[bytes], levels: Sequence[int],
               stage_seconds: float, out=sys.stdout, stop_error_rate: float = 0.2,
               stop_factor: float = 10.0, clock: Callable[[], float] = time.monotonic) -> list[Stage]:
    """Closed-loop load, one stage per level. Stops early once a stage is clearly past the limit."""
    stages: list[Stage] = []
    base_p90 = base_mean = None
    for level in levels:
        stage = Stage(level, stage_seconds)
        lock, end = threading.Lock(), clock() + stage_seconds
        counter = [0]

        def worker() -> None:
            while clock() < end:
                with lock:
                    body = bodies[counter[0] % len(bodies)]
                    counter[0] += 1
                t0 = clock()
                try:
                    invoke(body)
                    dt = clock() - t0
                    with lock:
                        stage.ok += 1
                        stage.latencies.append(dt)
                except Exception as e:  # noqa: BLE001 - every failure counts against the level
                    kind = getattr(e, "response", {}).get("Error", {}).get("Code") or type(e).__name__
                    with lock:
                        stage.errors += 1
                        stage.error_kinds[kind] = stage.error_kinds.get(kind, 0) + 1
                    time.sleep(0.5)  # nosemgrep: arbitrary-sleep - back-off after a failed request, so errors do not spin the worker

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(level)]
        t0 = clock()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stage.seconds = max(clock() - t0, 1e-9)  # includes the requests still finishing
        stages.append(stage)
        s = stage.summary()
        print(f"  {level:>4} concurrent: {s['throughput_rps']:>7} req/s  p50 {s['p50_s']} s  p90 {s['p90_s']} s"
              f"  mean {s['mean_latency_s']} s  errors {stage.errors}", file=out, flush=True)
        if base_p90 is None and stage.ok:
            base_p90, base_mean = stage.pct(0.9), stage.mean_latency
        if stage.error_rate > stop_error_rate or (base_p90 and stage.mean_latency and
                                                  stage.mean_latency > stop_factor * base_mean):
            print("  stopping: this level is well past the limit", file=out)
            break
    return stages


# ---------------------------------------------------------------------------- AWS side

def describe(sm, endpoint: str, component: str | None) -> dict[str, Any]:
    """Status, instance type(s), copies and the container's concurrency limit."""
    d = sm.describe_endpoint(EndpointName=endpoint)
    pv = d["ProductionVariants"][0]
    pools = [p["InstanceType"] for p in pv.get("InstancePools") or [] if p.get("CurrentInstanceCount")]
    info: dict[str, Any] = {"status": d["EndpointStatus"], "variant": pv["VariantName"],
                            "instance_type": pv.get("CurrentInstanceType") or pv.get("InstanceType")
                            or ",".join(pools) or None, "copies": pv.get("CurrentInstanceCount") or 0}
    env: dict[str, str] = {}
    try:
        cfg = sm.describe_endpoint_config(EndpointConfigName=d["EndpointConfigName"])
        cv = next(v for v in cfg["ProductionVariants"] if v["VariantName"] == pv["VariantName"])
        if not info["instance_type"]:  # DescribeEndpoint omits a single-type variant's type
            info["instance_type"] = cv.get("InstanceType") or ",".join(
                p["InstanceType"] for p in cv.get("InstancePools") or []) or None
    except Exception:  # noqa: BLE001 - only used for the report
        cv = {}
    try:
        if component:
            ic = sm.describe_inference_component(InferenceComponentName=component)
            info["status"] = ic["InferenceComponentStatus"]
            info["copies"] = (ic.get("RuntimeConfig") or {}).get("CurrentCopyCount") or 0
            spec = ic.get("Specification") or {}
            env = dict((spec.get("Container") or {}).get("Environment") or {})
            if spec.get("ModelName"):
                env = {**(sm.describe_model(ModelName=spec["ModelName"]).get("PrimaryContainer") or {})
                       .get("Environment", {}), **env}
        elif cv.get("ModelName"):
            env = dict((sm.describe_model(ModelName=cv["ModelName"]).get("PrimaryContainer") or {})
                       .get("Environment") or {})
    except Exception as e:  # noqa: BLE001 - the limit is only a hint
        info["environment_error"] = str(e)[:200]
    info["environment"] = env
    info["container_limit"] = next((int(env[k]) for k in CONCURRENCY_ENV if str(env.get(k, "")).isdigit()), None)
    return info


def default_body(env: dict[str, str]) -> bytes:
    """A chat request for OpenAI-compatible containers. Prefer your own requests (--body)."""
    body: dict[str, Any] = {"messages": [{"role": "user", "content":
                                          "Write a detailed, multi-paragraph story about a lighthouse keeper."}],
                            "max_tokens": 256, "temperature": 0.7}
    name = env.get("SM_VLLM_SERVED_MODEL_NAME") or env.get("SM_SGLANG_SERVED_MODEL_NAME")
    if name:
        body["model"] = name
    return json.dumps(body).encode()


def load_bodies(path: str) -> list[bytes]:
    text = Path(path).read_text()
    try:
        return [json.dumps(json.loads(text)).encode()]
    except json.JSONDecodeError:
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return [json.dumps(json.loads(ln)).encode() for ln in lines]


def concurrency_metric(region: str, endpoint: str, variant: str, component: str | None,
                       start: float, end: float) -> float | None:
    """Highest 10 s Maximum of SageMaker's concurrency metric during the run (per copy or model)."""
    import boto3
    from datetime import datetime, timezone
    cw = boto3.client("cloudwatch", region_name=region)
    if component:
        name, dims = "ConcurrentRequestsPerCopy", [{"Name": "InferenceComponentName", "Value": component}]
    else:
        name, dims = "ConcurrentRequestsPerModel", [{"Name": "EndpointName", "Value": endpoint},
                                                     {"Name": "VariantName", "Value": variant}]
    r = cw.get_metric_data(MetricDataQueries=[{"Id": "c", "MetricStat": {
        "Metric": {"Namespace": "AWS/SageMaker", "MetricName": name, "Dimensions": dims},
        "Period": 10, "Stat": "Maximum"}}],
        StartTime=datetime.fromtimestamp(start, timezone.utc), EndTime=datetime.fromtimestamp(end, timezone.utc))
    values = r["MetricDataResults"][0].get("Values") or []
    return max(values) if values else None


def measure(region: str, endpoint: str, component: str | None, bodies: list[bytes] | None,
            levels: Sequence[int] | None, stage_seconds: float, latency_factor: float, max_error_rate: float,
            out=sys.stdout, confirm: Callable[[str], bool] | None = None, check_metric: bool = True
            ) -> tuple[Recommendation, dict[str, Any]] | None:
    import boto3
    from botocore.config import Config
    sm = boto3.client("sagemaker", region_name=region)
    info = describe(sm, endpoint, component)
    if info["status"] != "InService":
        print(f"{endpoint} is {info['status']}; it must be InService.", file=out)
        return None
    limit = info["container_limit"]
    if not levels:
        top = 2 * limit if limit else 64
        levels = sorted({lv for lv in (*DEFAULT_LEVELS, limit or 0, top) if 0 < lv <= top})
    if bodies is None:
        bodies = [default_body(info["environment"])]
        print("No --body given: using a generic 256-token chat request. Your own requests give a better answer.",
              file=out)
    minutes = len(levels) * stage_seconds / 60
    print(f"{endpoint} ({region}): {info['instance_type']}, {info['copies']} "
          f"{'copies' if component else 'instances'}, container limit {limit or 'unknown'}.", file=out)
    question = (f"Send up to {max(levels)} concurrent requests to {endpoint} for about {minutes:.0f} minutes? "
                "Use a test endpoint, not one serving production traffic.")
    if confirm is not None and not confirm(question):
        print("Nothing sent.", file=out)
        return None
    runtime = boto3.client("sagemaker-runtime", region_name=region, config=Config(
        retries={"mode": "standard", "total_max_attempts": 1}, read_timeout=300, connect_timeout=10,
        max_pool_connections=max(levels) + 4))
    kw = {"EndpointName": endpoint, "ContentType": "application/json"}
    if component:
        kw["InferenceComponentName"] = component

    def invoke(body: bytes) -> None:
        runtime.invoke_endpoint(Body=body, **kw)["Body"].read()

    print("Warm-up request ...", file=out, flush=True)
    invoke(bodies[0])
    t_start = time.time()
    stages = run_stages(invoke, bodies, levels, stage_seconds, out)
    t_end = time.time()
    after = describe(sm, endpoint, component)
    rec = recommend(stages, info["copies"], latency_factor, max_error_rate)
    report: dict[str, Any] = {"region": region, "endpoint": endpoint, "inference_component": component,
                              "instance_type": info["instance_type"], "copies": info["copies"],
                              "container_limit": limit, "stages": [s.summary() for s in stages],
                              "recommendation": asdict(rec)}
    if after["copies"] != info["copies"]:
        report["warning"] = (f"copies changed during the run ({info['copies']} -> {after['copies']}), probably "
                             "autoscaling: repeat with scaling held at one copy")
    if check_metric:
        print("Waiting 3 minutes for SageMaker's concurrency metric ...", file=out, flush=True)
        time.sleep(180)  # nosemgrep: arbitrary-sleep - SageMaker publishes the concurrency metric a few minutes late
        try:
            report["metric_max_concurrency"] = concurrency_metric(region, endpoint, info["variant"], component,
                                                                  t_start, t_end)
        except Exception as e:  # noqa: BLE001
            report["metric_max_concurrency"] = f"unavailable: {str(e)[:120]}"
    return rec, report


def print_result(rec: Recommendation, report: dict[str, Any], out=sys.stdout) -> None:
    print("", file=out)
    if report.get("warning"):
        print(f"WARNING: {report['warning']}", file=out)
    if rec.per_copy_capacity is None:
        print(f"No recommendation: {rec.reason}.", file=out)
        return
    print(f"Recommended per_copy_capacity: {rec.per_copy_capacity}  ({rec.reason}; "
          f"{rec.copies} {'copy' if rec.copies == 1 else 'copies'} serving)", file=out)
    if rec.plateau_level:
        print(f"Throughput stopped rising at {rec.plateau_level} concurrent requests.", file=out)
    limit = report.get("container_limit")
    if limit and rec.per_copy_capacity > limit:
        print(f"Note: above the container limit {limit}; requests above it wait in the container.", file=out)
    m = report.get("metric_max_concurrency")
    if isinstance(m, (int, float)):
        print(f"SageMaker's concurrency metric peaked at {m:g} per copy (highest level sent: "
              f"{report['stages'][-1]['level']} for {rec.copies} copies).", file=out)
    itype = report.get("instance_type")
    print("\nFor config.toml:\n  [workloads.saturation]", file=out)
    print(f"  per_copy_capacity = {rec.per_copy_capacity}", file=out)
    if itype and "," not in itype:
        print(f"  # or, when other instance types differ:\n  # per_copy_capacity_by_type = "
              f"{{ \"{itype}\" = {rec.per_copy_capacity} }}", file=out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure per_copy_capacity on a test endpoint.")
    ap.add_argument("--region", required=True)
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--inference-component")
    ap.add_argument("--body", help="JSON request, or JSONL file with several (sent round-robin)")
    ap.add_argument("--levels", help="comma-separated concurrency levels (default: 1 ... 2x container limit)")
    ap.add_argument("--stage-seconds", type=float, default=60)
    ap.add_argument("--latency-factor", type=float, default=1.5)
    ap.add_argument("--max-error-rate", type=float, default=0.01)
    ap.add_argument("--no-metric", action="store_true", help="skip the CloudWatch cross-check (saves 3 minutes)")
    ap.add_argument("--yes", action="store_true", help="do not ask before sending load")
    ap.add_argument("--out", help="write the full report as JSON")
    a = ap.parse_args(argv)
    levels = [int(x) for x in a.levels.split(",")] if a.levels else None
    if levels and (min(levels) < 1 or levels != sorted(levels)):
        ap.error("--levels must be increasing and >= 1")
    confirm = None if a.yes else (lambda q: input(f"{q} [y/N]: ").strip().lower() in ("y", "yes"))
    result = measure(a.region, a.endpoint, a.inference_component, load_bodies(a.body) if a.body else None,
                     levels, a.stage_seconds, a.latency_factor, a.max_error_rate, confirm=confirm,
                     check_metric=not a.no_metric)
    if result is None:
        return 1
    rec, report = result
    print_result(rec, report)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2, default=str))
        print(f"\nReport written to {a.out}")
    return 0 if rec.per_copy_capacity else 1


if __name__ == "__main__":
    sys.exit(main())
