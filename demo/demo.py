# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Demo quickstart.

  python demo/demo.py up   [--gpu] [--fallbacks on-demand,cold,warm] [--dashboard] [--profile P]
  python demo/demo.py run  [--gpu] [--profile P]
  python demo/demo.py status
  python demo/demo.py down

`up` deploys a demo workload (XrOverflow-demo-workload-<region> stacks) and the controller (XrOverflow-demo-controller, live,
demo-scoped). `run` finds the home Region and the profile by itself (the routing table, config.demo.toml;
--gpu overrides) and sends load above the home endpoint's capacity through the router. `down` deletes
everything (needs no config file or flags from `up`), including endpoints the controller created. Billed while it runs: see `status`.

Needs Node.js (the CDK CLI runs through npx). Set XR_DEMO_CDK to use your own CDK CLI command.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError, WaiterError

DEMO = Path(__file__).resolve().parent
ROOT = DEMO.parent
INFRA = ROOT / "infra"
sys.path[:0] = [str(ROOT / "src"), str(DEMO)]

from config_gen import render_config  # noqa: E402
from constants import ROLE_NAME, STACK_ID, TABLE, TAG, WORKLOAD_ID, workload_stack  # noqa: E402
from layout import DEFAULT_REGIONS, Slot, names, plan_layout  # noqa: E402
from profiles import PROFILES  # noqa: E402

CONFIG = "config.demo.toml"
HOME_REGIONS = ["us-east-1"] + DEFAULT_REGIONS  # every Region the demo supports; `down` scans all of them
DEFAULT_CDK = ["npx", "-y", "aws-cdk@latest"]  # the CLI must be at least as new as the aws-cdk-lib in use, which is not capped


def cdk_command() -> list[str]:
    override = shlex.split(os.environ.get("XR_DEMO_CDK", ""))
    return override or list(DEFAULT_CDK)


CDK = cdk_command()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python demo/demo.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["up", "run", "status", "down"])
    p.add_argument("--home-region", default="us-east-1", choices=HOME_REGIONS,
                   help="Region of the controller (default: %(default)s)")
    p.add_argument("--fallbacks", default="on-demand", help="comma-separated: on-demand, cold, warm")
    p.add_argument("--gpu", action="store_true", help="vLLM on a GPU Instance Pool instead of CPU")
    p.add_argument("--dashboard", action="store_true", help="also host the dashboard (Cognito sign-in)")
    p.add_argument("--profile", help="AWS profile (default: your current credentials)")
    p.add_argument("--yes", action="store_true", help="do not ask before creating billed resources")
    return p


def _profile(a) -> str:
    return "gpu" if a.gpu else "cpu"


def cdk_commands(a, slots: list[Slot], account: str) -> dict[str, list[list[str]]]:
    layout = json.dumps([[s.region, s.kind] for s in slots])
    app = f"{shlex.quote(sys.executable)} app.py"
    demo_app = app
    demo_ctx = ["-c", f"demo_layout={layout}", "-c", f"demo_profile={_profile(a)}"]
    ctl = ["-c", f"config={CONFIG}", "-c", f"stack_id={STACK_ID}", "-c", f"table_name={TABLE}",
           "-c", "table_removal=destroy", "-c", "dry_run=false"]
    if a.dashboard:
        # the default Cognito domain prefix is shared with a real dashboard in the account: keep the demo apart
        ctl += ["-c", "dashboard=true", "-c", f"dashboard_domain_prefix=xr-overflow-demo-{account}"]
    base = CDK + (["--profile", a.profile] if a.profile else [])
    return {
        "demo_deploy": [base + ["deploy", "--all", "--require-approval", "never", "--app", demo_app] + demo_ctx],
        "controller_deploy": [base + ["deploy", STACK_ID, "--require-approval", "never", "--app", app] + ctl],
    }


def _run(cmd: list[str], region: str, cwd: Path) -> None:
    # The CDK CLI sets CDK_DEFAULT_REGION for the app from AWS_REGION, else from the profile; pin it, so the
    # controller stack lands in the home Region whatever the profile's default Region is.
    env = dict(os.environ, AWS_REGION=region, AWS_DEFAULT_REGION=region)
    print("$", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def _who() -> tuple[str, str]:
    import boto3
    ident = boto3.client("sts").get_caller_identity()
    return ident["Account"], ident["Arn"]


def _preflight(a, need_cdk: bool = True) -> tuple[str, str]:
    if need_cdk and not shutil.which(CDK[0]):
        sys.exit(f"`{CDK[0]}` was not found on PATH. Install Node.js (https://nodejs.org) to run the CDK CLI, "
                 f"or set XR_DEMO_CDK to your own CDK command.")
    try:
        account, arn = _who()
    except Exception as e:  # noqa: BLE001
        sys.exit(f"No usable AWS credentials ({type(e).__name__}: {e}). Pass --profile <name>, or set AWS_PROFILE "
                 f"or the AWS_* credential variables.")
    if not a.profile and not os.environ.get("AWS_PROFILE"):
        print(f"Using the ambient credentials (no --profile or AWS_PROFILE): {arn}")
    return account, arn


def up(a, slots: list[Slot]) -> int:
    import boto3
    account, arn = _preflight(a)
    prof = PROFILES[_profile(a)]
    built = [s for s in slots if s.kind != "on-demand"]
    print(f"Account {account} as {arn}\nProfile {prof.name}: {', '.join(prof.instance_types)}")
    for s in slots:
        print(f"  {s.region:12} {s.kind}")
    print(f"Running cost while idle: about ${prof.hourly_usd * len([s for s in built if s.kind != 'cold']):.2f}/h; "
          f"during a spill add about ${prof.hourly_usd:.2f}/h per overflow instance. Remove it all with `down`.")
    if not a.yes and input("Create these resources? Type yes: ").strip() != "yes":
        return 1
    cmds = cdk_commands(a, slots, account)
    role_arn = f"arn:aws:iam::{account}:role/{ROLE_NAME}"
    # the config needs only the account, the slots and the profile: write it first, so a failed deploy leaves it
    (ROOT / CONFIG).write_text(render_config(slots, prof, role_arn))
    print(f"wrote {CONFIG}")

    def scale_cold() -> None:
        for s in slots:  # cold fallbacks start at one copy (an endpoint cannot start empty); take it to zero
            if s.kind == "cold":
                boto3.client("sagemaker", region_name=s.region).update_inference_component_runtime_config(
                    InferenceComponentName=names(s.region)["ic"], DesiredRuntimeConfig={"CopyCount": 0})

    steps = [("demo deploy", lambda: _run(cmds["demo_deploy"][0], a.home_region, DEMO)),
             ("scaling cold fallbacks to zero", scale_cold),
             ("controller deploy", lambda: _run(cmds["controller_deploy"][0], a.home_region, INFRA))]
    for name, fn in steps:
        try:
            fn()
        except (subprocess.CalledProcessError, ClientError, BotoCoreError, KeyboardInterrupt) as e:
            print(f"{name} failed: {e}. Remove what was created with: "
                  "python demo/demo.py down [--profile P]", file=sys.stderr)
            return 1
    print("\nNext: python demo/demo.py run" + (f" --profile {a.profile}" if a.profile else ""))
    print(f"Local dashboard: PYTHONPATH=src python -m xr_overflow.ui {CONFIG} --table {TABLE} "
          f"--table-region {a.home_region}\n  (its decisions panel needs --log-group <name>: the controller's group "
          f"starts with {STACK_ID}-ControllerLogs; find it with `aws logs describe-log-groups "
          f"--log-group-name-prefix {STACK_ID}-ControllerLogs --region {a.home_region}`)")
    return 0


def _find_controller(regions: list[str]) -> tuple[str, dict] | None:
    """(Region, routing item) of the controller; the Region is wherever `up` used as home.

    The item is empty when the table exists but the controller has not written its first state
    yet (its first tick runs about a minute after deploy). A Region with state wins."""
    from xr_overflow.aws import StateStore
    starting = None
    for r in regions:
        try:
            item = StateStore(TABLE, r).load_item(WORKLOAD_ID)
        except ClientError as e:
            if _code(e) != "ResourceNotFoundException":
                raise
            continue
        if item:
            return r, item
        starting = starting or (r, {})
    return starting


def _run_profile(a) -> str:
    """cpu or gpu: --gpu wins, else the blueprint of the config `up` wrote (GPU instance types mean gpu)."""
    if a.gpu:
        return "gpu"
    try:
        import tomllib
        types = tomllib.loads((ROOT / CONFIG).read_text())["workloads"][0]["blueprint"]["instance_types"]
    except (OSError, KeyError, IndexError, ValueError):
        return "cpu"
    return "gpu" if set(types) & set(PROFILES["gpu"].instance_types) else "cpu"


def run(a, slots: list[Slot]) -> int:
    import boto3
    from xr_overflow.aws import StateStore
    from xr_overflow.router import Router
    from load import run_load, schedule
    _preflight(a, need_cdk=False)
    found = _find_controller(_regions(a))
    if not found:
        print("nothing deployed: run `python demo/demo.py up` first", file=sys.stderr)
        return 1
    if not found[1]:
        print(f"the controller in {found[0]} has not written its first state yet: "
              "wait a minute and retry", file=sys.stderr)
        return 1
    home = found[0]
    prof = PROFILES[_run_profile(a)]
    print(f"Home Region {home}, profile {prof.name}")
    store = StateStore(TABLE, home)
    router = Router(WORKLOAD_ID, table_name=TABLE, table_region=home,
                    max_in_flight=int(prof.per_copy_capacity * 1.5), session=boto3.Session())
    body = json.dumps(prof.body).encode()
    capacity_rps = prof.per_copy_capacity / prof.request_seconds  # what one copy serves, from measurements
    t0, seen, warned = time.time(), {}, []

    def item_or_empty() -> dict:
        try:
            return store.load_item(WORKLOAD_ID) or {}
        except Exception as e:  # noqa: BLE001  e.g. the table is missing: report once, keep sending load
            if not warned:
                warned.append(1)
                print(f"warning: cannot read the controller state ({type(e).__name__}: {e}); continuing", flush=True)
            return {}

    def send():
        r = router.invoke(body, content_type=prof.content_type)
        return r.region, r.reason, r.retried

    def on_window(s: dict) -> None:
        item = item_or_empty()
        seen.setdefault(item.get("phase", "?"), time.time() - t0)
        print(format_window(time.time() - t0, item, s), flush=True)

    def until(step, elapsed: float) -> bool:
        if step.name not in ("overload", "recover"):
            return False  # nothing to read
        phase = item_or_empty().get("phase", "?")
        return step_finished(step.name, elapsed, time.time() - t0, phase, seen)

    records = run_load(send, schedule(capacity_rps), on_window, until)
    print("\nSummary: phases first seen at " + ", ".join(f"{k} {v:.0f}s" for k, v in seen.items()))
    print("\n".join(step_summary(records, home, [s.name for s in schedule(capacity_rps)])))
    return 0


PEAK_SECONDS = 300  # the peak runs at least this long, and until the spill has served this long


def step_finished(step: str, in_step: float, since_start: float, phase: str, seen: dict[str, float]) -> bool:
    """Whether a load step can end early. The spill often starts during the ramp, so the peak is
    timed from its own start as well as from SPILLING."""
    if step == "overload":
        return in_step >= PEAK_SECONDS and "SPILLING" in seen and since_start - seen["SPILLING"] >= PEAK_SECONDS
    if step == "recover":
        return phase == "CLOSED" and "DRAINING" in seen
    return False


def step_summary(records: list[dict], home: str, order: list[str]) -> list[str]:
    """One line per step that sent requests: requests, errors, and how many the overflow served."""
    lines = []
    for name in order:
        rs = [r for r in records if r["step"] == name]
        if rs:
            lines.append(f"{name:10} {len(rs)} requests, {sum(not r['ok'] for r in rs)} errors, "
                         f"{sum(1 for r in rs if r.get('ok') and r['region'] != home)} served by the overflow")
    return lines


def format_window(elapsed: float, item: dict, s: dict) -> str:
    """One line per load window: load step, controller phase and weights, outcomes, and error codes."""
    weights = {k: round(float(v), 2) for k, v in (item.get("weights") or {}).items() if float(v) > 0}
    share = " ".join(f"{k}={v:.0%}" for k, v in sorted(s["share"].items()))
    codes = s.get("error_codes") or {}
    errors = ("  errors: " + " ".join(f"{k}={v}" for k, v in sorted(codes.items()))) if codes else ""
    return (f"t={elapsed:5.0f}s {s.get('step', ''):10} {item.get('phase', '?'):9} weights={weights} "
            f"ok={s['ok']:3d} err={s['errors']:3d} p50={s['p50']:.2f}s  served: {share}{errors}  "
            f"{item.get('reason', '')}")


def _regions(a) -> list[str]:
    """Every Region the demo can use, whatever flags `up` was given."""
    return list(HOME_REGIONS)


def _code(e: Exception) -> str:
    return (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")


def status(a, slots: list[Slot] | None = None, preflight: bool = True) -> int:
    import boto3
    if preflight:
        _preflight(a, need_cdk=False)
    found = _find_controller(_regions(a))
    if not found:
        print("controller: not deployed")
    elif not found[1]:
        print(f"controller: starting (no state written yet) in {found[0]}")
    else:
        print(f"controller: {found[1].get('phase', '?')}  {found[1].get('reason', '')}")
    for r in _regions(a):
        sm = boto3.client("sagemaker", region_name=r)
        for page in sm.get_paginator("list_endpoints").paginate(NameContains="xr-demo"):
            for e in page["Endpoints"]:
                print(f"  {r:12} {e['EndpointName']:28} {e['EndpointStatus']}")
    return 0


def _delete_leftovers(sm, region: str) -> None:
    from teardown import _ignore_missing, leftover_models_and_configs
    models, configs = leftover_models_and_configs(sm)
    for c in configs:
        print(f"deleting endpoint config {c} in {region}")
        _ignore_missing(sm.delete_endpoint_config, EndpointConfigName=c)
    for m in models:
        print(f"deleting model {m} in {region}")
        _ignore_missing(sm.delete_model, ModelName=m)


def _describe_stack(cf, name: str) -> dict | None:
    try:
        stacks = cf.describe_stacks(StackName=name)["Stacks"]
    except ClientError as e:
        if _code(e) == "ValidationError" and "does not exist" in str(e):
            return None
        raise
    return stacks[0] if stacks else None


def _delete_stack(cf, name: str, region: str, require_tag: bool) -> bool:
    stack = _describe_stack(cf, name)
    if stack is None:
        return False
    if require_tag and {"Key": TAG[0], "Value": TAG[1]} not in stack.get("Tags", []):
        print(f"skipping stack {name} in {region}: not tagged {TAG[0]}={TAG[1]}", file=sys.stderr)
        return False
    print(f"deleting stack {name} in {region} (waiting)", flush=True)
    cf.delete_stack(StackName=name)
    try:
        cf.get_waiter("stack_delete_complete").wait(StackName=name)
    except WaiterError:
        print(f"stack {name} in {region} could not be deleted: {_delete_failure_reason(cf, name)}\n"
              "Re-run `python demo/demo.py down` to retry.", file=sys.stderr)
        raise
    return True


def _delete_failure_reason(cf, name: str) -> str:
    try:
        stack = _describe_stack(cf, name) or {}
        if stack.get("StackStatusReason"):
            return f"{stack.get('StackStatus', '')} {stack['StackStatusReason']}".strip()
        for ev in cf.describe_stack_events(StackName=name).get("StackEvents", []):
            if ev.get("ResourceStatus") == "DELETE_FAILED":
                return f"{ev.get('LogicalResourceId')}: {ev.get('ResourceStatusReason', 'no reason given')}"
    except Exception as e:  # noqa: BLE001  the diagnosis must not hide the original failure
        return f"(could not read the reason: {e})"
    return "no reason reported"


# Log groups SageMaker creates itself (not CloudFormation) for the demo's endpoints and components.
LOG_GROUP_PREFIXES = (f"/aws/sagemaker/Endpoints/{WORKLOAD_ID}-", f"/aws/sagemaker/InferenceComponents/{WORKLOAD_ID}-")


def _delete_log_groups(logs, region: str) -> None:
    """Delete every demo log group; one failure does not skip the others (raised at the end)."""
    failed: list[str] = []
    for prefix in LOG_GROUP_PREFIXES:
        for page in logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=prefix):
            for g in page["logGroups"]:
                name = g["logGroupName"]
                print(f"deleting log group {name} in {region}")
                try:
                    logs.delete_log_group(logGroupName=name)
                except ClientError as e:
                    if _code(e) != "ResourceNotFoundException":
                        failed.append(f"{name} ({_code(e)})")
    if failed:
        raise RuntimeError("could not delete " + ", ".join(failed))


def down(a, slots: list[Slot] | None = None) -> int:
    """Delete everything the demo can have billed. Needs no config file and no flags from `up`."""
    import boto3
    from teardown import controller_endpoints, delete_endpoint
    _preflight(a, need_cdk=False)
    regions = _regions(a)
    failures: list[str] = []

    def step(what: str, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001  keep going: one failure must not leave the rest billed
            failures.append(f"{what}: {type(e).__name__}: {e}")
            print(f"{what} failed: {e}", file=sys.stderr)

    # the controller first, so it cannot recreate endpoints while they are deleted; find it in any Region
    controller_regions: list[str] = []

    def controller(r: str) -> None:
        if _delete_stack(boto3.client("cloudformation", region_name=r), STACK_ID, r, require_tag=False):
            controller_regions.append(r)
    for r in regions:
        step(f"controller stack {STACK_ID} in {r}", lambda r=r: controller(r))
    home = controller_regions[0] if controller_regions else a.home_region
    for r in regions:
        sm = boto3.client("sagemaker", region_name=r)

        def endpoints(sm=sm, r=r) -> None:
            for name in controller_endpoints(sm):
                print(f"deleting {name} in {r} (created by the controller)")
                delete_endpoint(sm, name)
            _delete_leftovers(sm, r)
        step(f"endpoints in {r}", endpoints)
    # fallback Regions before home: the home stack owns the role the others reference
    for r in [x for x in regions if x != home] + [home]:
        step(f"demo stack in {r}",
             lambda r=r: _delete_stack(boto3.client("cloudformation", region_name=r), workload_stack(r), r,
                                       require_tag=True))
    for r in regions:
        step(f"SageMaker log groups in {r}", lambda r=r: _delete_log_groups(boto3.client("logs", region_name=r), r))
    print("\nWhat remains:")
    step("final status", lambda: status(a, preflight=False))
    print("If you used --dashboard: the API access log group is retained by design; "
          "delete it in the CloudWatch Logs console.")
    if failures:
        print("\nSome steps failed; run `down` again:\n  " + "\n  ".join(failures), file=sys.stderr)
        return 1
    return 0


COMMANDS = {"up": up, "run": run, "status": status, "down": down}


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if a.profile:
        os.environ["AWS_PROFILE"] = a.profile  # boto3 in this process uses the same credentials as cdk
    slots = plan_layout(a.home_region, [f.strip() for f in a.fallbacks.split(",") if f.strip()])
    return COMMANDS[a.command](a, slots)


if __name__ == "__main__":
    sys.exit(main())
