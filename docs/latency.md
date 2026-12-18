# Latency: plain SDK and this sample's router

Measured in the sandbox on 19 November 2026 (round 14 of the [test report](test-report.md)). Two
ways to call a SageMaker real-time endpoint, from the same caller, to the same endpoints:

- **Plain SDK:** `InvokeEndpoint` straight to the endpoint's Region.
- **This sample's router** (`xr_overflow.router`, and the [TypeScript](../clients/typescript) and
  [Java](../clients/java) ports): a library in the caller's process. It picks the Region and then
  makes the same `InvokeEndpoint` call. No extra network hop.

All numbers are milliseconds per request, from the caller's clock: p50 / p90 / p99.

## Summary

- **This sample's router adds nothing measurable.** For 1 KB sequential requests its p50 was within
  ±1.3 ms of the plain SDK in the same, near and far Region, from both callers, and within ±2.4 ms in
  the TypeScript and Java ports. With 256 KB–1 MB bodies and at concurrency 8–32 the two paths
  differed by more, in both directions (noise of the network and the test endpoint, not a trend). Its own CPU time per request is 5.3 µs in Python, 0.9 µs in TypeScript and
  0.3 µs in Java. Every 10 s it reads the routing item from DynamoDB (2.7 ms, on one request).
- **Distance dominates.** Calling another Region costs its network round trip: from eu-west-1, about
  +21 ms to eu-central-1 and +68 ms to us-east-1 per request. Every path pays it equally.
- **End to end with a real model** (Qwen2.5-7B, 64 output tokens, about 1.3 s): this sample's router
  is within ±5 ms of the plain SDK. Time to first token through this sample's router equals the
  plain SDK.
- **Failures:** a Region that refuses connections costs this sample's router nothing extra. One
  whose address doesn't answer costs 2 s per request until the circuit opens after 3 requests (this
  round's fix 28 halved it from 4 s).

![Where the time goes](latency-components.png)

## Setup

| Item | Value |
|---|---|
| Endpoints | Echo container (PyTorch CPU DLC, returns a 40-byte JSON) on `ml.m5.large` in **eu-west-1** (same Region as the callers), **eu-central-1** (near) and **us-east-1** (far). For the end-to-end test: Qwen2.5-7B-Instruct on `ml.g7.2xlarge` (vLLM DLC) in eu-central-1 and us-east-1 |
| Callers | **Lambda** in eu-west-1 (Python 3.12, 1769 MB, no VPC, boto3 1.44.6), and a **workstation in Ireland** whose path to AWS crosses an office network. Both are near eu-west-1 |
| This sample's router | Routing item 100% to the target Region, table in eu-west-1. Defaults otherwise |
| Method | 300 rounds; in each round every path × Region once, in random order (so drifts in the network hit all paths alike); 5 warm-up rounds dropped; connections kept alive, as a long-running service would. Sequential calls unless stated |
| Not tested | Private networking (interface endpoints over Transit Gateway: round 12 measured p50 78 ms cross-Region from EKS, 100% to the other Region), callers outside AWS Europe |

## 1. Per request, by path and Region (1 KB, warm, sequential)

| Caller | Endpoint Region | Plain SDK | This sample's router | Router − plain (p50) |
|---|---|---|---|---|
| Lambda in eu-west-1 | eu-west-1 (same Region) | 9.1 / 12.1 / 28.7 | 9.5 / 14.2 / 23.1 | +0.4 |
| Lambda in eu-west-1 | eu-central-1 (near) | 30.5 / 33.6 / 36.9 | 29.8 / 34.2 / 38.9 | -0.7 |
| Lambda in eu-west-1 | us-east-1 (far) | 76.8 / 80.4 / 86.8 | 77.2 / 80.9 / 85.5 | +0.4 |
| Workstation in Ireland | eu-west-1 (same Region) | 8.2 / 9.7 / 18.7 | 8.8 / 10.2 / 17.8 | +0.6 |
| Workstation in Ireland | eu-central-1 (near) | 34.9 / 36.4 / 39.6 | 33.6 / 34.9 / 39.0 | -1.3 |
| Workstation in Ireland | us-east-1 (far) | 76.3 / 77.7 / 97.5 | 75.8 / 77.5 / 83.8 | -0.5 |

5,400 requests, 0 errors. The same comparison from the ports, workstation caller, p50: TypeScript plain
7.0 / router 6.7 (same Region), 33.0 / 31.2 (near), 73.8 / 76.2 (far); Java 6.9 / 7.0, 33.6 / 32.0,
74.8 / 74.8.

## 2. By component

| Component | Value | How measured |
|---|---|---|
| This sample's router, CPU per request (pick, circuit, in-flight count) | Python 5.3 µs, TypeScript 0.9 µs, Java 0.3 µs | offline, against a client that returns at once, minus the same plain call (AMD EPYC 9R14) |
| Routing item refresh (DynamoDB `GetItem`, same Region) | 2.7 ms (Lambda), 2.9 ms (workstation) | once per 10 s per process, on one request |
| SageMaker front end (`OverheadLatency`) | p50 3.4–3.9 ms | CloudWatch, per endpoint |
| Container (`ModelLatency`, echo) | p50 2.2–2.8 ms | CloudWatch |
| TCP connect to SageMaker Runtime, from eu-west-1 | same Region 1.6, eu-central-1 21.4, us-east-1 68.8 | Lambda; workstation 2.5 / 28.8 / 71.6 |
| TLS handshake (only on a new connection) | same Region 3.0, eu-central-1 42.3, us-east-1 138.1 | Lambda; two round trips |

So a warm same-Region call to the echo model is about 9 ms: ~3 ms network and signing, ~3.5 ms
SageMaker's front end, ~2.5 ms container. Calling another Region adds its round trip.

**First request of a new client (cold), p50, Lambda:**

| Path | Create client | First request, same Region | near | far | Second request, same Region |
|---|---|---|---|---|---|
| Plain SDK | 4.9 | 48.6 | 130.3 | 319.4 | 7.6 |
| This sample's router (adds the first table read) | 5.9 | 78.6 | 160.4 | 351.8 | 7.9 |

The first cross-Region request pays a new TLS connection to that Region (two round trips). Create
the router once per process, as [migrating.md](migrating.md) says.

## 3. Request size (p50)

| Caller | Body | Endpoint Region | Plain SDK | This sample's router |
|---|---|---|---|---|
| Lambda in eu-west-1 | 256 KB | eu-west-1 | 13.9 | 14.3 |
| Lambda in eu-west-1 | 256 KB | eu-central-1 | 115.4 | 113.4 |
| Lambda in eu-west-1 | 256 KB | us-east-1 | 287.6 | 288.7 |
| Lambda in eu-west-1 | 1 MB | eu-west-1 | 27.0 | 26.6 |
| Lambda in eu-west-1 | 1 MB | eu-central-1 | 166.5 | 166.2 |
| Lambda in eu-west-1 | 1 MB | us-east-1 | 437.8 | 433.5 |

Large requests to another Region take several round trips (TCP slow start), so 1 MB to us-east-1
costs about 0.4 s whichever path you use. 40 rounds per cell, 0 errors.

## 4. Concurrency (same Region, 1 KB)

| Caller | Concurrency | Path | p50 | p90 | p99 | Requests/s |
|---|---|---|---|---|---|---|
| Lambda in eu-west-1 | 1 | Plain SDK | 7.3 | 9.4 | 14.4 | 128.3 |
| Lambda in eu-west-1 | 1 | This sample's router | 7.1 | 9.5 | 17.9 | 126.0 |
| Lambda in eu-west-1 | 8 | Plain SDK | 22.0 | 34.4 | 52.2 | 330.3 |
| Lambda in eu-west-1 | 8 | This sample's router | 23.2 | 37.0 | 50.1 | 317.0 |
| Lambda in eu-west-1 | 32 | Plain SDK | 120.1 | 186.2 | 504.1 | 213.0 |
| Lambda in eu-west-1 | 32 | This sample's router | 133.3 | 186.9 | 514.6 | 209.9 |

At concurrency 32 the single `ml.m5.large` echo endpoint and the caller's 10-connection pool
(botocore's default) are the bottleneck for both paths. This measures the test rig, not the
router; with a GPU model the container's queue dominates long before this. Workstation results
are in the raw results, not published, and show the same pattern.

## 5. End to end with a real model

Qwen2.5-7B-Instruct on `ml.g7.2xlarge`, 64 output tokens, temperature 0, the same prompt. Callers in
eu-west-1, endpoints in eu-central-1 (near) and us-east-1 (far). 40 rounds, 0 errors.

| Caller | Endpoint Region | Path | Total | First byte (streaming) |
|---|---|---|---|---|
| Lambda in eu-west-1 | eu-central-1 | Plain SDK | 1293.5 / 1336.7 / 1341.6 | – |
| Lambda in eu-west-1 | eu-central-1 | This sample's router | 1295.5 / 1333.0 / 1343.2 | – |
| Lambda in eu-west-1 | eu-central-1 | Plain SDK, streaming | 1292.2 / 1337.3 / 1350.9 | 53.0 / 78.1 / 83.6 |
| Lambda in eu-west-1 | eu-central-1 | This sample's router, streaming | 1296.8 / 1335.3 / 1350.1 | 56.2 / 78.2 / 90.9 |
| Lambda in eu-west-1 | us-east-1 | Plain SDK | 1335.2 / 1381.2 / 1387.3 | – |
| Lambda in eu-west-1 | us-east-1 | This sample's router | 1335.8 / 1378.0 / 1389.7 | – |
| Lambda in eu-west-1 | us-east-1 | Plain SDK, streaming | 1334.4 / 1377.1 / 1386.0 | 100.7 / 134.2 / 135.1 |
| Lambda in eu-west-1 | us-east-1 | This sample's router, streaming | 1335.0 / 1378.2 / 1388.5 | 101.4 / 137.1 / 187.0 |
| Workstation in Ireland | eu-central-1 | Plain SDK | 1315.4 / 1341.4 / 1351.6 | – |
| Workstation in Ireland | eu-central-1 | This sample's router | 1319.7 / 1342.6 / 1440.9 | – |
| Workstation in Ireland | eu-central-1 | Plain SDK, streaming | 1324.8 / 1346.5 / 1448.9 | 75.2 / 91.4 / 198.2 |
| Workstation in Ireland | eu-central-1 | This sample's router, streaming | 1315.8 / 1344.1 / 1355.2 | 62.5 / 93.4 / 98.7 |
| Workstation in Ireland | us-east-1 | Plain SDK | 1352.9 / 1382.9 / 1624.7 | – |
| Workstation in Ireland | us-east-1 | This sample's router | 1349.8 / 1385.9 / 1391.5 | – |
| Workstation in Ireland | us-east-1 | Plain SDK, streaming | 1362.9 / 1383.1 / 1387.8 | 117.7 / 134.5 / 136.3 |
| Workstation in Ireland | us-east-1 | This sample's router, streaming | 1353.8 / 1386.0 / 1618.3 | 109.5 / 137.4 / 371.5 |

Generation (~1.25 s for 64 tokens) dominates. The far Region adds ~42 ms to the total and ~47 ms to
the first token, about one extra round trip. The router does not change how fast tokens arrive.

## 6. When a Region fails

Routing item: 100% to eu-west-1, eu-central-1 also serving. A fresh router each run, 40 requests,
0.5 s apart. All 40 requests were served in every case.

| Failure | Path | First 5 requests | Then (p50) |
|---|---|---|---|
| eu-west-1 refuses the connection | This sample's router, Lambda | 155, 30, 31, 29, 29 | 29.0 (served by eu-central-1 after an instant retry; circuit opens after 3) |
| eu-west-1's address doesn't answer (connect timeout) | This sample's router, Lambda | 2168, 2033, 2033, 29, 28 | 28.4 |
| same, before fix 28 | This sample's router, Lambda | 4211, 4081, 4080, 32, 28 | 28.4 |
| same, workstation | This sample's router | 446, 296, 299, 35, 35 | 34.9 (the office network rejects the address fast) |

The first request of each run includes creating the router and its first connections. A blackholed
Region costs this sample's router one connect timeout (2 s) on each of the next 3 requests, then
`breaker_seconds` (30 s) of nothing. To use a shorter connect timeout than 2 s, pass your own clients
through `client_factory`; AWS endpoints accept a connection in milliseconds when they're reachable.

**Fix 28:** botocore's `retries.max_attempts` counts retries, not attempts, so the router's
`max_attempts = 1` made two attempts to the same Region (4 s instead of 2 s). The router now sets
`total_max_attempts = 1`, as do `netcheck` and `capacity`; the TypeScript (`maxAttempts: 1`) and
Java (`doNotRetry`) ports were already right.

## What this means

- Put this sample's router in front of the plain SDK without a latency budget for it. Budget the
  network distance of the Regions you allow, and the first TLS connection to each.
- Keep clients and routers long-lived: a cold first request to a far Region costs 4–5 round trips.

## Reproducing

The harness is outside this repository, as for the other rounds: three echo endpoints, a routing
item per Region with weight 1, and a script that
interleaves the paths in random order and records the caller-side time with
`time.perf_counter_ns()`. Add `ModelLatency` and `OverheadLatency` from CloudWatch for the
SageMaker-side split.
