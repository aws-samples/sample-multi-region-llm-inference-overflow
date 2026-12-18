# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Can this machine reach every Region's SageMaker Runtime API the way the router will? Read-only.

Run it where your callers run (a pod in the cluster, a task, an instance in the same subnets):

    python -m xr_overflow.netcheck --regions eu-central-1,eu-north-1 [--table xr-overflow-state --table-region R]

The router's own settings apply: XR_ENDPOINT_URLS (per-Region interface endpoint URLs) and the
default AWS credentials. Per Region it reports:

  dns      the host name the router will use, and its addresses (private or public)
  tcp      a TCP connection to port 443 (3 s timeout)
  api      one signed InvokeEndpoint for an endpoint that does not exist. "reached" means the API
           answered (ValidationError: no such endpoint, or AccessDenied: no permission): the path and
           TLS work. Nothing runs, nothing is billed.

Exit code 0 when every Region is reached. Also a Lambda handler: xr_overflow.netcheck.lambda_handler
with {"regions": [...], "table": ..., "table_region": ...}.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import sys
from typing import Any, Callable
from urllib.parse import urlparse

from .router import _endpoint_urls_from_env

PROBE_ENDPOINT = "xr-netcheck-no-such-endpoint"
REACHED = {"ValidationError", "AccessDeniedException", "AccessDenied", "UnrecognizedClientException"}


def host_for(region: str, urls: dict[str, str]) -> str:
    return urlparse(urls[region]).hostname if region in urls else f"runtime.sagemaker.{region}.amazonaws.com"


def check_region(region: str, urls: dict[str, str], client: Callable[[str, str | None], Any],
                 resolve=socket.getaddrinfo, connect=socket.create_connection) -> dict[str, Any]:
    host = host_for(region, urls)
    r: dict[str, Any] = {"region": region, "host": host, "via": "endpoint URL" if region in urls else "standard name"}
    try:
        addrs = sorted({a[4][0] for a in resolve(host, 443, proto=socket.IPPROTO_TCP)})
        r["addresses"] = addrs
        r["private"] = all(ipaddress.ip_address(a).is_private for a in addrs)  # nosemgrep: is-function-without-parentheses - ipaddress's is_private is a property
    except OSError as e:
        r.update(dns=f"failed: {e}", ok=False)
        return r
    try:
        connect((host, 443), timeout=3).close()
        r["tcp"] = "ok"
    except OSError as e:
        r.update(tcp=f"failed: {e}", ok=False)
        return r
    try:
        client(region, urls.get(region)).invoke_endpoint(EndpointName=PROBE_ENDPOINT, Body=b"{}",
                                                         ContentType="application/json")
        r["api"] = "reached (unexpected success)"
        r["ok"] = True
    except Exception as e:  # noqa: BLE001 - the error tells us how far the call got
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code")
        r["api"] = f"reached ({code})" if code in REACHED else f"failed: {code or type(e).__name__}: {str(e)[:160]}"
        r["ok"] = code in REACHED
    return r


def check_table(table: str, region: str, ddb) -> dict[str, Any]:
    try:
        ddb.get_item(TableName=table, Key={"workload_id": {"S": "xr-netcheck"}})
        return {"table": table, "region": region, "ok": True}
    except Exception as e:  # noqa: BLE001
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code") or type(e).__name__
        return {"table": table, "region": region, "ok": False, "error": f"{code}: {str(e)[:160]}"}


def run(regions: list[str], table: str | None = None, table_region: str | None = None,
        urls: dict[str, str] | None = None, session=None) -> dict[str, Any]:
    import boto3
    from botocore.config import Config as BotoConfig
    s = session or boto3
    cfg = BotoConfig(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1})
    urls = _endpoint_urls_from_env() if urls is None else urls

    def client(region, url):
        return s.client("sagemaker-runtime", region_name=region, config=cfg, **({"endpoint_url": url} if url else {}))
    out: dict[str, Any] = {"regions": [check_region(r, urls, client) for r in regions]}
    if table:
        out["state_table"] = check_table(table, table_region, s.client("dynamodb", region_name=table_region, config=cfg))
    out["ok"] = all(r["ok"] for r in out["regions"]) and out.get("state_table", {"ok": True})["ok"]
    return out


def lambda_handler(event, context):
    return run(list(event["regions"]), event.get("table"), event.get("table_region"), event.get("endpoint_urls"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--regions", required=True, help="comma-separated Regions of the workload")
    ap.add_argument("--table", help="state table name (checks the router's GetItem path)")
    ap.add_argument("--table-region", help="the table replica the router reads")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    out = run([r.strip() for r in a.regions.split(",") if r.strip()], a.table, a.table_region)
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        for r in out["regions"]:
            addrs = ", ".join(r.get("addresses", [])) or "-"
            kind = "" if "private" not in r else (" (private)" if r["private"] else " (public)")
            print(f"{'OK  ' if r['ok'] else 'FAIL'} {r['region']:15} {r['host']} -> {addrs}{kind}; "
                  f"tcp {r.get('tcp', '-')}; api {r.get('api', r.get('dns', '-'))}")
        if "state_table" in out:
            t = out["state_table"]
            print(f"{'OK  ' if t['ok'] else 'FAIL'} table {t['table']} in {t['region']}{'' if t['ok'] else ': ' + t['error']}")
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
