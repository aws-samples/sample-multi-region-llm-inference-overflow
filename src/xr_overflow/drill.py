# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Rehearse one fallback end to end, in a non-production account: bring it up, call it, remove it.

    python -m xr_overflow.drill config.toml --workload W --region R [--body request.json] [--keep]

Uses the controller's own code to create an on-demand endpoint (or pre-warm a cold one), waits
until it serves, sends one request, prints the timings, then deletes it (or scales it back to
zero). It proves the blueprint, image, model files, quotas, execution role and your request format
work in that Region before you rely on them.

This launches an instance (usually a GPU one) and costs money while it runs (minutes). Stop the deployed
controller first, or it may delete the drill endpoint as unused.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from .config import load_config
from .controller import SetMinCapacity

DEFAULT_BODY = {"messages": [{"role": "user", "content": "Reply with one word: hello"}], "max_tokens": 8}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("config")
    ap.add_argument("--workload", required=True)
    ap.add_argument("--region", required=True, help="the fallback Region to rehearse")
    ap.add_argument("--body", help="JSON request file (default: a short chat completion)")
    ap.add_argument("--content-type", default="application/json")
    ap.add_argument("--timeout-minutes", type=float, default=45)
    ap.add_argument("--keep", action="store_true", help="leave the fallback running at the end")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("--ca-file", help="EKS endpoints: extra CA bundle to trust for the test request (private certificates)")
    a = ap.parse_args(argv)

    from . import aws  # needs boto3
    cfg = load_config(a.config)
    w = next((x for x in cfg.workloads if x.id == a.workload), None)
    if w is None:
        sys.exit(f"no workload '{a.workload}' in {a.config}")
    ep = w.endpoints.get(a.region)
    if ep is None or a.region == w.home:
        sys.exit(f"{a.region} is not a fallback of {w.id}")
    if ep.warm:
        sys.exit(f"{a.region} is a warm fallback: it already serves; nothing to rehearse")
    body = json.load(open(a.body, encoding="utf-8")) if a.body else DEFAULT_BODY
    account = aws.boto3.client("sts").get_caller_identity()["Account"]
    if ep.kind == "eks":
        return _drill_eks(a, w, ep, body, account)
    kind = "create on-demand endpoint" if ep.on_demand else f"pre-warm inference component {ep.inference_component}"
    print(f"Account {account}, workload {w.id}, Region {a.region}: {kind} '{ep.name}'.")
    print("This launches an instance (usually a GPU one) and costs money while it runs. Use a non-production account.")
    if not a.yes and input("Type the workload id to continue: ").strip() != w.id:
        print("Stopped. Nothing was changed.")
        return 1

    sm, t0 = aws.client("sagemaker", a.region), time.time()
    marks: dict[str, float] = {}
    # Everything that could make the drill touch an endpoint it did not create is checked BEFORE the
    # try/finally below, so the clean-up can only ever act on what the drill itself started.
    before = aws._observe_on_demand(w, ep) if ep.on_demand else aws._observe_one(w, ep, time.time())
    if not before.ok:
        sys.exit(f"cannot observe {ep.name} in {a.region} (AccessDenied, throttling or a network problem); "
                 "fix that first, nothing was changed")
    if ep.on_demand and before.exists:
        sys.exit(f"endpoint {ep.name} already exists in {a.region}; the drill never deletes an endpoint it did "
                 "not create. Delete it yourself or pick another Region")
    if not ep.on_demand:
        if before.serving or before.desired >= 1:
            sys.exit(f"{ep.inference_component} in {a.region} already has copies (desired {before.desired}); "
                     "it may be serving a spill right now. Nothing was changed")
        target = aws.client("application-autoscaling", a.region).describe_scalable_targets(
            ServiceNamespace="sagemaker", ResourceIds=[ep.resource_id], ScalableDimension=ep.dimension
        ).get("ScalableTargets", [])
        if not target:
            sys.exit(f"{ep.inference_component} in {a.region} has no scalable target registered; "
                     "register autoscaling on it first (the controller needs it too)")
        max_capacity = target[0]["MaxCapacity"]
    created = False
    try:
        if ep.on_demand:
            aws.create_on_demand(w, ep)
        else:
            aws.client("application-autoscaling", a.region).register_scalable_target(
                ServiceNamespace="sagemaker", ResourceId=ep.resource_id, ScalableDimension=ep.dimension,
                MinCapacity=1, MaxCapacity=max(1, max_capacity))
        created = True
        marks["requested"] = 0.0
        status = None
        while time.time() - t0 < a.timeout_minutes * 60:
            o = aws._observe_on_demand(w, ep) if ep.on_demand else aws._observe_one(w, ep, time.time())
            now_status = "serving" if o.serving else ("failed" if o.failed else "starting")
            if now_status != status:
                status = now_status
                print(f"  {time.time() - t0:6.0f} s  {status}" + (f" ({o.instance_type})" if o.instance_type else ""))
            if o.failed:
                print("  The endpoint failed:", sm.describe_endpoint(EndpointName=ep.name).get("FailureReason"))
                return 2
            if o.serving:
                marks["serving"] = time.time() - t0
                break
            time.sleep(15)  # nosemgrep: arbitrary-sleep - poll interval while the endpoint is created
        else:
            print(f"  Not serving after {a.timeout_minutes} min.")
            return 2
        args = {"EndpointName": ep.name, "ContentType": a.content_type, "Body": json.dumps(body)}
        if ep.inference_component:
            args["InferenceComponentName"] = ep.inference_component
        t1 = time.time()
        r = aws.boto3.client("sagemaker-runtime", region_name=a.region).invoke_endpoint(**args)
        answer = r["Body"].read()[:300]
        marks["first_request_seconds"] = time.time() - t1
        print(f"  request OK in {marks['first_request_seconds']:.2f} s: {answer!r}")
        print(f"\nRESULT {a.region}: serving {marks['serving']:.0f} s after the request "
              f"({marks['serving'] / 60:.1f} min). Expect a similar delay in a real spill.")
        return 0
    finally:
        if not created:
            print("  Nothing was started, nothing to clean up.")
        elif a.keep:
            print(f"  --keep: {ep.name} is still running in {a.region}. Remove it when done.")
        else:
            print("  Cleaning up...")
            try:
                if ep.on_demand:
                    for _ in range(240):  # an endpoint that is still Creating cannot be deleted
                        try:
                            aws.delete_on_demand(ep, w.id)  # refuses an endpoint without our tags
                            break
                        except Exception as e:  # noqa: BLE001
                            if "in-progress" not in str(e):
                                raise
                            time.sleep(15)  # nosemgrep: arbitrary-sleep - wait for the endpoint to leave Creating before deleting it
                    print(f"  deleted endpoint {ep.name}. Its model and endpoint config are kept for reuse by the "
                          "controller; delete them by hand if you do not deploy it.")
                else:
                    aws.client("application-autoscaling", a.region).register_scalable_target(
                        ServiceNamespace="sagemaker", ResourceId=ep.resource_id, ScalableDimension=ep.dimension,
                        MinCapacity=ep.min, MaxCapacity=max(1, max_capacity))
                    try:
                        sm.update_inference_component_runtime_config(
                            InferenceComponentName=ep.inference_component, DesiredRuntimeConfig={"CopyCount": 0})
                    except Exception as e:  # noqa: BLE001
                        print(f"  copies not reset yet ({str(e)[:100]}); set CopyCount 0 when it is InService")
                    print(f"  scaled {ep.inference_component} back to {ep.min}")
            except Exception as e:  # noqa: BLE001
                print(f"  CLEAN-UP FAILED, remove {ep.name} in {a.region} by hand: {e}")


def _drill_eks(a, w, ep, body, account: str) -> int:
    """The same rehearsal for an EKS fallback: apply the blueprint (on_demand) or scale the Deployment
    to 1 (cold), wait for a ready replica, POST one request to the Region's URL, then undo."""
    from . import eks
    from .http_transport import HttpTarget
    e = ep.eks
    what = "apply the eks_blueprint Deployment" if ep.on_demand else "scale the Deployment to 1 replica"
    print(f"Account {account}, workload {w.id}, Region {a.region}, cluster {e.cluster}: {what} '{e.namespace}/{e.deployment}'.")
    print("This launches a node (usually a GPU one) and costs money while it runs. Disable the controller's rule first.")
    if not a.yes and input("Type the workload id to continue: ").strip() != w.id:
        print("Stopped. Nothing was changed.")
        return 1
    t0 = time.time()
    before = eks.observe(w, ep, t0)
    if not before.ok:
        sys.exit(f"cannot observe {e.namespace}/{e.deployment} in {e.cluster} (access entry? network?); nothing was changed")
    if ep.on_demand and before.exists:
        sys.exit(f"Deployment {e.namespace}/{e.deployment} already exists in {e.cluster}; the drill never deletes what it "
                 "did not create. Delete it yourself or pick another Region")
    if not ep.on_demand and (before.serving or before.desired >= 1):
        sys.exit(f"{e.namespace}/{e.deployment} in {e.cluster} already has replicas (desired {before.desired}); it may be "
                 "serving a spill right now. Nothing was changed")
    started = False
    try:
        if ep.on_demand:
            eks.create_on_demand(w, ep)
        else:
            eks.apply(w, ep, SetMinCapacity(a.region, 1, "drill"))
        started = True
        print(f"  {0:6.0f} s  requested")
        status = None
        while time.time() - t0 < a.timeout_minutes * 60:
            o = eks.observe(w, ep, time.time())
            now_status = "serving" if o.serving else ("failed" if o.failed else "capacity shortage" if o.ice_failure
                                                        else "starting")
            if now_status != status:
                status = now_status
                print(f"  {time.time() - t0:6.0f} s  {status}" + (f" ({o.instance_type})" if o.instance_type else "")
                      + (f": {o.failure_reason}" if o.failure_reason and status != "serving" else ""))
            if o.failed:
                return 2
            if o.serving:
                serving = time.time() - t0
                break
            time.sleep(15)  # nosemgrep: arbitrary-sleep - poll interval while the endpoint is created
        else:
            print(f"  Not serving after {a.timeout_minutes} min.")
            return 2
        t1 = time.time()
        _, headers, data = HttpTarget(e.url, a.region, e.auth, ca_file=a.ca_file).post(json.dumps(body).encode(), a.content_type)
        print(f"  request OK in {time.time() - t1:.2f} s: {data[:300]!r}")
        print(f"\nRESULT {a.region}: serving {serving:.0f} s after the request ({serving / 60:.1f} min). "
              "Expect a similar delay in a real spill.")
        return 0
    finally:
        if not started:
            print("  Nothing was started, nothing to clean up.")
        elif a.keep:
            print(f"  --keep: {e.namespace}/{e.deployment} is still running in {e.cluster}. Remove it when done.")
        else:
            print("  Cleaning up...")
            try:
                if ep.on_demand:
                    eks.delete_on_demand(w, ep)  # refuses a Deployment without our labels
                    print(f"  deleted {e.namespace}/{e.deployment}")
                else:
                    eks.apply(w, ep, SetMinCapacity(a.region, ep.min, "drill done"))
                    print(f"  scaled {e.namespace}/{e.deployment} back to {ep.min}")
            except Exception as err:  # noqa: BLE001
                print(f"  CLEAN-UP FAILED, remove {e.namespace}/{e.deployment} in {e.cluster} by hand: {err}")


if __name__ == "__main__":
    sys.exit(main())
