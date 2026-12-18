# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""In-cluster router check, Python: XR_RPS requests per second for XR_SECONDS through the Router, then one
stream and one early-closed stream. Prints one JSON line. Env: XR_WORKLOAD, XR_TABLE, XR_TABLE_REGION,
XR_RPS, XR_SECONDS, XR_BODY, XR_STREAM_BODY, XR_CA_FILE, XR_MAX_IN_FLIGHT."""
import json
import os
import sys
import threading
import time

from xr_overflow.router import Router

r = Router(os.environ["XR_WORKLOAD"], os.environ["XR_TABLE"], os.environ["XR_TABLE_REGION"],
           ca_file=os.environ.get("XR_CA_FILE") or None,
           max_in_flight=int(os.environ["XR_MAX_IN_FLIGHT"]) if os.environ.get("XR_MAX_IN_FLIGHT") else None,
           metrics_namespace=os.environ.get("XR_METRICS_NAMESPACE") or None)
body = os.environ.get("XR_BODY", '{"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}').encode()
sbody = os.environ.get("XR_STREAM_BODY", body.decode().replace('"max_tokens"', '"stream": true, "max_tokens"')).encode()
stats, lock = {"lang": "python", "by_region": {}, "retried": 0, "errors": {}, "latency_ms": []}, threading.Lock()


def one():
    t0 = time.monotonic()
    try:
        res = r.invoke(body)
        with lock:
            stats["by_region"][res.region] = stats["by_region"].get(res.region, 0) + 1
            stats["retried"] += 1 if res.retried else 0
            stats["latency_ms"].append(round((time.monotonic() - t0) * 1000))
    except Exception as e:  # noqa: BLE001
        k = f"{type(e).__name__}:{getattr(e, 'status', '')}"
        with lock:
            stats["errors"][k] = stats["errors"].get(k, 0) + 1


rps, secs = float(os.environ.get("XR_RPS", "5")), float(os.environ.get("XR_SECONDS", "60"))
end, gap, nxt = time.time() + secs, 1.0 / rps, time.time()
threads = []
while time.time() < end:
    t = threading.Thread(target=one, daemon=True); t.start(); threads.append(t)
    nxt += gap
    time.sleep(max(0, nxt - time.time()))
for t in threads:
    t.join(timeout=180)
lat = sorted(stats.pop("latency_ms"))
stats["p50_ms"] = lat[len(lat) // 2] if lat else None
stats["p90_ms"] = lat[int(len(lat) * 0.9)] if lat else None
try:
    region, s = r.invoke_stream(sbody)
    chunks = list(s)
    stats["stream"] = {"region": region, "chunks": len(chunks), "done": any(b"[DONE]" in c for c in chunks)}
    region, s2 = r.invoke_stream(sbody)
    next(s2); s2.close()
    stats["early_close_in_flight"] = {k: v.in_flight for k, v in r._health.items()}
except Exception as e:  # noqa: BLE001
    stats["stream_error"] = f"{type(e).__name__}: {str(e)[:200]}"
stats["circuits"] = {k: {"failures": v.failures, "open": v.open_until > time.time()} for k, v in r._health.items()}
r.close()
print(json.dumps(stats))
sys.exit(0 if not stats["errors"] and "stream_error" not in stats else 1)
