// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// In-cluster router check, TypeScript port: same env and JSON report as drive.py.
import { Router } from "/app/ts/dist/src/router.js";

const env = process.env;
const r = new Router({ workloadId: env.XR_WORKLOAD, tableName: env.XR_TABLE, tableRegion: env.XR_TABLE_REGION,
  caFile: env.XR_CA_FILE || undefined, maxInFlight: env.XR_MAX_IN_FLIGHT ? Number(env.XR_MAX_IN_FLIGHT) : undefined,
  metricsNamespace: env.XR_METRICS_NAMESPACE || undefined, logger: () => {} });
const body = new TextEncoder().encode(env.XR_BODY || '{"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}');
const sbody = new TextEncoder().encode(env.XR_STREAM_BODY || new TextDecoder().decode(body).replace('"max_tokens"', '"stream": true, "max_tokens"'));
const stats = { lang: "typescript", by_region: {}, retried: 0, errors: {}, lat: [] };
const rps = Number(env.XR_RPS || 5), secs = Number(env.XR_SECONDS || 60);
const pending = [];
const end = Date.now() + secs * 1000;
let next = Date.now();
while (Date.now() < end) {
  const t0 = Date.now();
  pending.push(r.invoke(body).then((res) => { stats.by_region[res.region] = (stats.by_region[res.region] ?? 0) + 1; if (res.retried) stats.retried++; stats.lat.push(Date.now() - t0); })
    .catch((e) => { const k = `${e.name}:${e.OriginalStatusCode ?? e.$metadata?.httpStatusCode ?? ""}`; stats.errors[k] = (stats.errors[k] ?? 0) + 1; }));
  next += 1000 / rps;
  await new Promise((res) => setTimeout(res, Math.max(0, next - Date.now())));
}
await Promise.all(pending);
const lat = stats.lat.sort((a, b) => a - b); delete stats.lat;
stats.p50_ms = lat[Math.floor(lat.length / 2)] ?? null; stats.p90_ms = lat[Math.floor(lat.length * 0.9)] ?? null;
try {
  const s = await r.invokeStream(sbody);
  let n = 0, done = false;
  for await (const c of s.chunks) { n++; if (new TextDecoder().decode(c).includes("[DONE]")) done = true; }
  stats.stream = { region: s.region, chunks: n, done };
  const s2 = await r.invokeStream(sbody);
  for await (const _ of s2.chunks) { break; }
  await s2.close();
  stats.early_close_ok = true;
} catch (e) { stats.stream_error = `${e.name}: ${String(e.message).slice(0, 200)}`; }
await r.close();
console.log(JSON.stringify(stats));
process.exit(Object.keys(stats.errors).length === 0 && !stats.stream_error ? 0 : 1);
