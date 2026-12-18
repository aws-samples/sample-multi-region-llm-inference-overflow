# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The test caller's check (infra/caller_eks.py): run where your callers run, print one JSON report.

1. netcheck: DNS, TCP and a signed (failing, unbilled) InvokeEndpoint per Region, and the table read.
2. XR_CHECK_COUNT router calls to the workload, with the body in XR_CHECK_BODY. These run the model.

Environment: XR_WORKLOAD, XR_TABLE, XR_TABLE_REGION, XR_CHECK_REGIONS (comma-separated), XR_ENDPOINT_URLS,
XR_CHECK_COUNT (default 20; 0 skips step 2), XR_CHECK_BODY, and XR_ASSUME_ROLE_ARN: for a caller in
another account, the inference account's invoker role. It is assumed from the pod's own credentials
(EKS Pod Identity) and refreshed by botocore, through a profile with credential_source = EcsContainer.
Exit code 0 when every check passed.
"""

import json
import os
import sys
import tempfile
import time
from collections import Counter


def session():
    import boto3
    role = os.environ.get("XR_ASSUME_ROLE_ARN", "")
    if not role:
        return boto3.Session()
    # The profile needs its own region: without one, botocore sends AssumeRole to the global
    # sts.amazonaws.com, which a VPC without internet cannot reach (its STS endpoint is Regional).
    region = os.environ.get("AWS_REGION") or os.environ["AWS_DEFAULT_REGION"]
    fd, path = tempfile.mkstemp(prefix="aws-config-")
    with os.fdopen(fd, "w") as f:
        f.write(f"[profile invoker]\nrole_arn = {role}\ncredential_source = EcsContainer\nregion = {region}\n"
                f"role_session_name = xr-router-check\nsts_regional_endpoints = regional\n")
    os.environ["AWS_CONFIG_FILE"] = path
    return boto3.Session(profile_name="invoker")


def main() -> int:
    from xr_overflow import netcheck
    from xr_overflow.router import NoRouteError, Router

    env = os.environ
    s = session()
    regions = [r for r in env["XR_CHECK_REGIONS"].split(",") if r]
    report = {"identity": s.client("sts").get_caller_identity()["Arn"],
              "netcheck": netcheck.run(regions, env["XR_TABLE"], env["XR_TABLE_REGION"], session=s)}
    ok = report["netcheck"]["ok"]
    count = int(env.get("XR_CHECK_COUNT", "20"))
    if count:
        body = env.get("XR_CHECK_BODY") or json.dumps({"messages": [{"role": "user", "content": "Say hi"}],
                                                        "max_tokens": 8})
        router = Router(env["XR_WORKLOAD"], table_name=env["XR_TABLE"], table_region=env["XR_TABLE_REGION"], session=s)
        served, errors, retried, ms = Counter(), Counter(), 0, []
        for _ in range(count):
            t0 = time.monotonic()
            try:
                res = router.invoke(body.encode())
                served[res.region] += 1
                retried += res.retried
                ms.append(round((time.monotonic() - t0) * 1000))
            except NoRouteError as e:
                errors[f"NoRouteError: {e}"[:120]] += 1
            except Exception as e:  # noqa: BLE001 - report every failure
                code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code") or type(e).__name__
                errors[f"{code}: {e}"[:160]] += 1
        ms.sort()
        report["router"] = {"served": dict(served), "retried": retried, "errors": dict(errors),
                            "p50_ms": ms[len(ms) // 2] if ms else None, "max_ms": ms[-1] if ms else None}
        ok = ok and not errors
    report["ok"] = ok
    print(json.dumps(report, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
