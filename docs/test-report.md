# Sandbox test report: 32 rounds of tests on real endpoints

**Date:** 13–24 November 2026, 15 rounds. Round 1 (sections 1–4): on-demand fallbacks, the
trigger metric and cold start timings. Rounds 2–15 (after section 4): quota, home down, unobservable
home, saturation, multi-Region growth, capacity measurement, the dashboard with the capacity-based
traffic split, IAM scoping, VPC support, network isolation, private callers, SOCI images, cold
wakes, the router ports, a private EKS caller in another account, a controller with no internet
path, latency against the plain SDK, and the router under failure and saturation. **Accounts:** one test account for the endpoints, default SageMaker
quotas (2 instances per GPU type per Region, 1 for `ml.g6e.xlarge` in us-east-1); round 12 added a
second account for callers.
**Code under test:** this repository at the commit that adds this file.

## Summary

- **On-demand endpoint creation works end to end.** The deployed controller created fallback
  endpoints in another Region, spilled traffic to them, and deleted them afterwards. When an
  instance was found at once, the new endpoint served **7 to 10 minutes** after the hunt began:
  429–537 s for section 1's fast creates, and 8 min 10 s to 10 min in scenarios S1, S2, S6–S9, S16
  and S17. Creates that had to search for capacity took longer (up to 35 minutes in section 1).
- **g7.2xlarge was the only type that did not hit insufficient capacity.** It came up in 5 of 5 Regions
  in 8 to 9 minutes. g7e.2xlarge and g6e.xlarge came up in 3 of 5, and g6.xlarge in 2 of 5. Each
  failure took about **31 minutes** to be reported when no provisioning timeout was set.
- **Waking a cold inference component was not faster than creating a new endpoint.** The one
  scale-from-zero wake on g6e.xlarge took 20 minutes to the first good request. Creating a new
  g6e.xlarge endpoint in the same Region took 13.5 minutes. Three more wakes on g7.2xlarge (round
  12) were no faster than a create (579–583 s vs 488–590 s).
- **The router lost no requests.** Across 9,045 requests over five scenarios (S1, S2, S3, S5 and
  S6; S4 sent none), including deleting the overflow endpoint while it served half the traffic,
  every request succeeded and none needed a retry.
- **The tests found 8 bugs. All are fixed, and 6 have new unit tests.** The worst would have broken
  live mode completely: the Lambda runtime's boto3 rejects Instance Pools, and the IAM policy failed
  Application Auto Scaling's permission check. See [Issues found and fixed](#issues-found-and-fixed).
- **Cost:** about **$41** of SageMaker instance time for rounds 1–3 (list prices, upper bound); rounds
  4–6 used about 30 instance-hours more, mostly `ml.g7.2xlarge` (see each round).
- **Later rounds** (4–6) added several overflow Regions, controller-driven growth, measured
  `per_copy_capacity`, and the read-only dashboard. They found 7 more issues, all fixed (13–19
  below), with unit tests except 17, a chart drawing issue checked in the browser. Round 6 changed how traffic is split when every Region is busy. Round 7 met a real
  capacity shortage on growth live, and tested the instance cap and scoped IAM (fixes 20–21).
  Round 8 narrowed the remaining `Resource: "*"` grants where the service's check allows it
  (fix 22). Round 9 ran an on-demand endpoint in a private VPC (fix 23), and round 10 network isolation on
  real endpoints, with a control pair that proves the container gets no network (fix 24). Round 11
  ran callers in a VPC without internet access, in both `[[caller_networks]]` modes. Round 12
  found that endpoints reject SOCI images (fix 25), repeated the cold wake three times on g7 (still
  not faster than a create), ran the TypeScript and Java router ports live, and ran a private EKS
  cluster in another account as the caller (fix 26). Round 13 ran the controller in a VPC with
  no internet path, through interface endpoints in both Regions (fix 27). Round 14 measured latency:
  this sample's router adds no measurable time over the plain SDK (fix 28). Round 15 ran the router
  under failure and saturation and found a circuit-breaker bug under overload (fix 29).
  Round 16 revalidated a review's fixes live on CPU endpoints, by assuming the controller role and
  denying it observation of one Region; it found two more issues (fixes 30–31). Round 17 ran the EKS
  provider against two EKS Auto Mode clusters (fixes 32–35). Round 18 ran it on GPU nodes with vLLM,
  VPC Lattice with IAM as the home entry point, the three routers from inside the cluster, and a real
  InsufficientInstanceCapacity shortage in eu-north-1 (fixes 36–37). Round 19 put the standby on a
  SageMaker HyperPod cluster and found that the Inference operator does not apply a later change to
  the config's replica count (fixes 38–39). Round 20 ran three HyperPod clusters with the inference
  add-on and had the controller pre-warm and release a standby (no code changes). Round 22 had the controller scale a HyperPod instance group 0/1 (free
  standby, 9.5 min to serving) and opened the dashboard on EKS and HyperPod data for the first time
  (fixes 40–43). Round 23 ran growth, home-down and a latency matrix on EKS: it found that an EKS
  Deployment did not grow (fix 44), that a scanner-shaped HTTP opener returned Kubernetes errors as objects
  (fix 45), and that one TLS connection per request cost the router ~100 ms cross-Region (fix 47; fixes
  46 and 48 as well), and closes with a capabilities table for SageMaker, EKS and HyperPod. Round 24 added
  Spot and reserved capacity (a Spot share per Region with an On-Demand fallback, an EC2 capacity
  reservation for EKS, an ML reservation for SageMaker endpoints) and ran it live: reserved first,
  Spot shortages turned into On-Demand copies, a HyperPod Spot group (fixes 49–52). Round 25 ran the
  additions that followed end to end: the GPU taint on HyperPod groups (its key must be the one the
  NVIDIA device plugin tolerates, fix 53a), the retry back to Spot (which swapped a loading copy out
  and now adds first, fix 53b), reservation usage on the dashboard, a flexible HyperPod instance group
  scaled 0/1 by the controller, and the three routers against a HyperPod model. Round 26 added error
  failover, the gap left open since November: outlier detection in the three routers (a Region failing
  or slow compared with the others keeps a probe share) and `[workloads.health]` in the controller (an
  unhealthy home spills all but a probe share), tested with fault injection; fixes 54–57 came out of the
  interplay between the two layers. Round 27 pulled a 7B model's weights from S3 into an EKS on-demand
  Deployment (`model_s3`, 15 GB in 84 s, IAM through Pod Identity from the serving stack; fix 58).
  Round 28 made streams through a SageMaker runtime URL arrive as produced (the response-stream API) and
  ran the TypeScript and Java routers through the round 26 faults. Round 29 measured what limits a cold
  EKS node: the node's volume (a 1,000 MB/s volume cut the 10 GB image pull from 4 min 13 s to 2 min 38 s
  and, with the CLI's CRT transfer client, the 15 GB copy from 86 s to 20 s; fix 59), and lost a Spot
  node (replaced by Auto Mode in 29 s, the controller only watched).
  Round 30 measured a cold GPU node phase by phase: on `g7.2xlarge` the image and weights sit on the
  instance store (round 29's volume advice does not apply, fix 60), and most of the start was vLLM
  compiling kernels; restoring a 20 MB compile cache took the pod from 281 s to 145 s.
  Round 32 ran the demo quickstart (`demo/demo.py`) end to end three times: the first run's overload
  collapsed both endpoints and a pending scale-out kept the spill open (fixes 61–64); the second ran
  466 requests with 0 errors through the full cycle, and the third repeated it on the current code
  (479 requests, 0 errors) after a CDK CLI fix (fix 65). It also left five open points outside the demo.

## Setup

| Item | Value |
|---|---|
| Model | `Qwen/Qwen2.5-7B-Instruct` from Hugging Face (Apache-2.0, 15.2 GB bf16), copied to an S3 bucket in each Region |
| Container | AWS DLC `vllm:0.33.0-gpu-py312-cu130-ubuntu24.04-sagemaker` (9.9 GB), `InferenceAmiVersion=al2023-ami-sagemaker-inference-gpu-4-1` |
| vLLM settings | `max-model-len 4096`, `gpu-memory-utilization 0.90`, `max-num-seqs 32` |
| Regions | us-east-1, us-east-2, us-west-2, eu-central-1, eu-north-1 |
| Instance types (1 GPU each) | `ml.g6.xlarge` (L4, 24 GB), `ml.g6e.xlarge` (L40S, 48 GB), `ml.g7.2xlarge` (RTX PRO 4500, 32 GB), `ml.g7e.2xlarge` (RTX PRO 6000, 96 GB) |
| Controller | CDK stack from `infra/`, live mode, polling every minute |
| Router | `xr_overflow.router.Router` in a load generator, `max_in_flight=16`, refresh 5 s |

eu-south-2 was not used: the sandbox account has not opted in to it.

Scenario settings: `stall_minutes=2`, `hunt_parallelism=2`, `cooldown_minutes=6`, `clean_windows=2`,
`drain_minutes=3`, `ramp=[0.2, 0.5]`, `provision_timeout_seconds=900`.

## 1. Cold start matrix: create an endpoint from nothing

Each cell is one `CreateEndpoint` made with the controller's own `create_on_demand` code (single
instance type, no provisioning timeout), timed from the API call. *Container* is the first container
log line, which means the instance is up and the image is pulled. *Serving* is the first successful
`InvokeEndpoint`, which came 0.5–1 s after `InService` in every case.

| Type | Region | Result | Container (s) | Serving (s) | tok/s, 1 stream | tok/s, 8 streams | TTFT p90, 8 streams (s) |
|---|---|---|---|---|---|---|---|
| g7.2xlarge | us-east-1 | ok | 289 | **510** | 49.6 | 382 | 0.39 |
| g7.2xlarge | us-east-2 | ok | 266 | **490** | 49.4 | 379 | 0.43 |
| g7.2xlarge | us-west-2 | ok | 269 | **493** | 48.9 | 377 | 0.58 |
| g7.2xlarge | eu-central-1 | ok | 272 | **486** | 50.3 | 379 | 0.21 |
| g7.2xlarge | eu-north-1 | ok | 315 | **537** | 50.4 | 384 | 0.25 |
| g7e.2xlarge | us-east-1 | ICE after 1870 s | – | – | – | – | – |
| g7e.2xlarge | us-east-2 | ok | 236 | **429** | 85.9 | 680 | 0.41 |
| g7e.2xlarge | us-west-2 | ok | 278 | **466** | 84.0 | 669 | 0.56 |
| g7e.2xlarge | eu-central-1 | ICE after 2315 s | – | – | – | – | – |
| g7e.2xlarge | eu-north-1 | ok | 863 | **1088** | 88.5 | 696 | 0.21 |
| g6e.xlarge | us-east-1 | ICE after 1860 s | – | – | – | – | – |
| g6e.xlarge | us-east-2 | ok | 646 | **808** | 48.3 | 362 | 0.44 |
| g6e.xlarge | us-west-2 | ICE after 1871 s | – | – | – | – | – |
| g6e.xlarge | eu-central-1 | ok | 1944 | **2091** | 49.2 | 365 | 0.22 |
| g6e.xlarge | eu-north-1 | ok | 437 | **568** | 49.0 | 374 | 0.26 |
| g6.xlarge | us-east-1 | ICE after 1861 s | – | – | – | – | – |
| g6.xlarge | us-east-2 | ICE after 1849 s | – | – | – | – | – |
| g6.xlarge | us-west-2 | ok | 827 | **974** | 17.4 | 133 | 0.70 |
| g6.xlarge | eu-central-1 | ok | 401 | **541** | 17.6 | 136 | 0.33 |
| g6.xlarge | eu-north-1 | ICE after 1874 s | – | – | – | – | – |

Load test: 4 requests at concurrency 1, then 32 at concurrency 8, 256 output tokens each, streamed.
No request failed.

Reading the matrix:

- **Where an instance is found quickly, about 4.5 minutes go to getting the instance and pulling the
  image, and about 3.5 minutes to starting vLLM.** vLLM's 3.5 minutes cover loading the weights
  (6 s from local disk), `torch.compile` and CUDA graph capture, and the health check. g7 was in this
  fast group in every Region.
- **Slow successes are capacity searches.** g6e in eu-central-1 took 32 minutes before its container
  started. SageMaker kept looking for an instance and found one late.
- **Without a timeout, a create that finds no capacity fails after about 31 minutes.** The
  FailureReason was `Unable to provision requested ML compute capacity due to
  InsufficientInstanceCapacity error`, and the controller's capacity regex matches it.
- **Throughput:** g7.2xlarge and g6e.xlarge are equivalent for this 7B model, about 50 tok/s per
  stream and 380 tok/s at 8 streams. g7e.2xlarge is about 1.75 times faster. g6.xlarge is about
  2.8 times slower.

## 2. Provisioning timeout and Instance Pools

| Test | Result |
|---|---|
| `CreateEndpointConfig` without `InitialInstanceCount`, `ManagedInstanceScaling.MinInstanceCount=0` | **Rejected**: `Missing required parameter ... "InitialInstanceCount"`. An endpoint cannot start empty. |
| Single type `ml.g6e.xlarge` in us-east-1 with `VariantInstanceProvisionTimeoutInSeconds=300` | Accepted. Failed with ICE after **346 s**, instead of about 1860 s without it. |
| Pool `[g6e.xlarge, g6.xlarge]` in us-west-2, timeout 300 | Failed with ICE after **327 s**: neither type was available. |
| Pool `[g7.2xlarge, g7e.2xlarge, g6e.xlarge]` in eu-north-1 (scenario S2) | Got **g7e.2xlarge**, priority 2, so the fallback happened. `DescribeEndpoint` reports the pool placement in `ProductionVariants[0].InstancePools`. |
| Same pool in eu-north-1, 1.5 h later (scenario S6) | Got **g7.2xlarge**, priority 1. |
| Lambda Python 3.12 runtime boto3 (1.42.97) | Does **not** know `ProductionVariant.InstancePools`. Client-side validation would reject any create with more than one type. |

## 3. Cold fallback (inference component at zero) vs on-demand creation

Measured on `ml.g6e.xlarge` in us-east-2 with the same model and container.

| Step | Time |
|---|---|
| `CreateEndpoint` for an inference-component endpoint (instance, no model yet) | 910 s to `InService` |
| `CreateInferenceComponent` with 1 copy on that endpoint | 893 s to serving |
| Scale in to zero: copies 1 → 0 | 11 s |
| Scale in to zero: managed instance scaling releases the instance | 760–860 s (3 runs) |
| **Wake: `RegisterScalableTarget MinCapacity=1`, as the controller does** | desired copies 0 → 1 after **7 s**; **first good request after 1215 s**. The first container log came at 1157 s, so about 19 minutes went to getting the instance and pulling the image. |
| On-demand create of the same type in the same Region (section 1) | 808 s |

Round 12 repeated this on `ml.g7.2xlarge` in us-east-2: three wakes, 579–583 s each to the first good
request, against 488–590 s for on-demand creates of the same type that day (see round 12).

Confirmed: raising min copies from 0 to 1 does launch an instance on
a scale-to-zero endpoint. With only one wake measured, the 20 minutes may partly reflect g6e
capacity at that time. Even so, there is no evidence that cold fallbacks start faster than
on-demand ones, and cold fallbacks need a one-time create, which also needs capacity.

## 4. End-to-end scenarios with the deployed controller

Two workloads ran at once. **llm-us**: home us-east-1 (g7.2xlarge inference component, managed
scaling capped at 1 instance), cold fallback us-east-2 (g6e.xlarge inference component at zero), and
on-demand fallback us-west-2 (pool g7.2xlarge → g6e.xlarge → g6.xlarge). **llm-eu**: home eu-central-1
(g6e.xlarge inference component), on-demand fallback eu-north-1 (pool g7.2xlarge → g7e.2xlarge →
g6e.xlarge), and trigger metric `Invocations` Sum ≥ 20 per minute on the home component.

A stall was produced by asking the home component for 2 copies on an endpoint capped at 1 instance.
Its `DesiredCopyCount` became 2 and `CurrentCopyCount` stayed at 1, exactly like a scale-out with
no capacity.

| # | Scenario | What happened | Key timings |
|---|---|---|---|
| S1 | US stall, cold and on-demand race | Pre-warmed the cold us-east-2 and created us-west-2 in parallel. us-west-2 (g7.2xlarge) won, cold us-east-2 was released, and traffic ramped 20% → 50%. After recovery: drain, then us-west-2 deleted. | stall → hunt 3 min 14 s; hunt → serving **9 min 16 s**; recover → closed and deleted 5 min 15 s |
| S2 | EU trigger metric (1 req/s via the router) | The metric crossing its threshold started a hunt. eu-north-1 was created (g7e via the pool) and spilled to 50%. When the load stopped: drain, then delete. | load start → hunt 4 min 46 s (CloudWatch delay plus `stall_minutes`); hunt → serving **8 min 10 s**; load end → deleted about 7 min |
| S3 | On-demand create that cannot succeed (`ml.p5.48xlarge`, no quota) | `CreateEndpoint` was **accepted** and the endpoint stayed `Creating`. The load stopped, so the hunt ended. `DeleteEndpoint` was refused 7 times while `Creating`, then the endpoint failed with ICE at 16 min (900 s provision timeout) and the retry deleted it. | create → Failed 16 min; 0 requests lost |
| S4 | Foreign endpoint with the on-demand name, no `xr:managed-by` tag | It was ignored by the hunt and the garbage collection, and not invoked by the router. | – |
| S5 | US stall with S4's foreign endpoint present | Only the cold us-east-2 was pre-warmed, and it served. Spill, recover and close went normally, with the cold component back to min 0 and copies 0. | hunt → serving **10 min 5 s** (cold g6e) |
| S6 | Overflow deleted externally while serving 50% of EU traffic | At the next poll (9 s later): `overflow lost capacity`, weights back to 100% home. One poll later the hunt began again and recreated eu-north-1, which served 9.3 min later. Spill reopened at 01:56, after the load had stopped at 01:55, because the trigger metric lags by 1–2 minutes. It then closed normally and the endpoint was deleted at 02:06. | 0 router errors; 10 requests were still served by eu-north-1 while it was being deleted |

Router results per scenario (latency for a 128-token answer, non-streamed):

| Scenario | Requests | Errors | Home p50 / p90 (s) | Overflow p50 / p90 (s) |
|---|---|---|---|---|
| S1 | 2,116 | 0 | 0.42 / 0.49 | 0.46 / 0.54 (us-west-2) |
| S2 | 1,679 | 0 | 0.38 / 0.46 | 0.24 / 0.31 (eu-north-1, g7e) |
| S3 | 720 | 0 | – | – (no overflow) |
| S5 | 1,939 | 0 | 0.44 / 0.51 | 0.44 / 0.53 (us-east-2) |
| S6 | 2,591 | 0 | – | 195 requests served by eu-north-1 |

The load generator ran in eu-west-1. That explains why eu-north-1 answered faster than eu-central-1
in S2, together with the faster g7e GPU.

## Issues found and fixed

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 1 | The Lambda runtime's boto3 (1.42.97) does not know `InstancePools` | Every multi-type create rejected by client-side validation | Bundle boto3 ≥ 1.43 in the Lambda asset (`infra/requirements-lambda.txt`) | `test_stack` checks the bundle |
| 2 | Application Auto Scaling validates `sagemaker:UpdateInferenceComponentRuntimeConfig` without a resource ARN | Every pre-warm of a cold fallback failed with "User is missing the following permissions" | Grant the validation permissions on `*`, limited to the configured Regions (CDK and JSON policy) | `test_stack` |
| 3 | No provisioning timeout on single-type creates | A failed create stayed `Creating`, so not deletable and billed, for about 31 minutes | Set `VariantInstanceProvisionTimeoutInSeconds` (default 600 s) | measured: 346 s |
| 4 | A home inference component that was still being created (desired 1, current 0) counted as a stall | Spill opened while the home was being deployed | Only an in-service home can be stalled | `test_home_still_creating_is_not_a_stall` |
| 5 | The first poll with an unobservable home stored `weights = null` | The controller crashed on every poll for that workload | Publish 100% home on the first poll | `test_home_observation_error_changes_nothing` |
| 6 | A cold fallback that lost the hunt kept scaling out after its MinCapacity returned to 0 | A GPU instance launched and stayed billed for nothing | Release also sets copies to 0, and the release is retried every poll until desired copies are back at min | `ColdLoserRelease` |
| 7 | A failed pre-warm or create call was only noticed at `hunt_timeout_minutes` | Up to 25 minutes lost on a Region that had already refused | The handler passes failed Regions to the next step, which moves on at once | `test_failed_prewarm_call_moves_on` |
| 8 | `DeleteEndpoint` and copy updates are refused while a resource is busy | A stack trace logged as an error every minute | Logged as a warning plus a `release_deferred` metric; still retried | – |

Test-harness problems that did not affect the sample: inference-component resource requests had to
be lowered (`MinMemoryRequiredInMb` 8192 → 1024) to fit on g6e.xlarge, and one setup ran from a
stale file.

## Open points

- **Creates are not cancellable.** S3 confirmed it: an endpoint that is `Creating` cannot be deleted.
  An abandoned on-demand create keeps its instance until it is `InService` or `Failed`, which is
  bounded by `provision_timeout_seconds` plus the startup time.
- **`CreateEndpoint` with a type that has no quota was accepted.** The failure only came at the
  provisioning timeout, reported as ICE rather than as a quota error. *Addressed after the campaign:*
  `xr_overflow.validate` now blocks `cdk deploy` when an on-demand type has no endpoint quota in its
  Region. On the S3 config it reported exactly this case and nothing else.
- **One cold-wake sample.** Repeat the cold wake on g7.2xlarge before choosing cold over on-demand for
  speed. *Done in round 12:* three wakes on g7.2xlarge took 579–583 s, against 488–590 s for creates.
- **The trigger metric used for S2 (Invocations ≥ 20/min) keeps spill open while home still gets
  ≥ 20/min after the split.** A latency or queue-depth metric with a threshold above normal load is
  a better production choice. CloudWatch's 1–2 minute lag also means a hunt that finishes just after
  the load drops can open spill briefly (S6); `cooldown_minutes` then holds it open, at the cost of
  overflow instance time.
- **The image pull is the biggest part of the fast path.** A smaller image, or SOCI-indexed
  images (the DLC repository publishes `-soci` tags), may cut the 4.5 minutes before the container
  starts. *Tested in round 12:* endpoints reject the `-soci` tags. A smaller image remains the option.

## Round 2: quota at the limit, home down, home unobservable (14 November)

Two homes on `ml.g7.2xlarge`: llm-us as a plain production variant in us-east-1, and llm-eu as an
inference component in eu-central-1 with `unobservable_minutes = 3`. Both had on-demand fallbacks
(pool g7.2xlarge first), `down_minutes = 2`, `hunt_parallelism = 1`, and 1 req/s of router traffic.

| # | Scenario | Injection | What happened | Key timings |
|---|---|---|---|---|
| S7 | Home quota reached (variant home) | `RegisterScalableTarget MinCapacity=3` with a g7.2xlarge quota of 2 | Application Auto Scaling failed the activity at once. `DesiredInstanceCount` stayed at 1, as predicted. The quota match triggered a hunt immediately, but the failed activity aged out of `ice_lookback_minutes` and the controller stood down (**bug 9**). After the fix, the controller treats a home below its own MinCapacity as stalled. It hunted, spilled to us-west-2 at 50%, and closed after `MinCapacity=1`. | fix deployed → hunt 3 min 25 s (`stall_minutes` + poll); hunt → serving 9 min; undo → deleted 4 min 52 s |
| S8 | Home lost (component at 0 copies) | `UpdateInferenceComponentRuntimeConfig CopyCount=0` | Routers got HTTP 400 `ValidationError` "Inference Component has no capacity…" and did not retry it (**bug 10**). The controller marked home down after `down_minutes`, created eu-north-1, then sent **100%** of traffic there. Restoring 1 copy took about 4 min; weights went 0/100 → 50/50 → drain → close. | lose → hunt 4 min (component update + `down_minutes` + poll); hunt → serving 10 min; restore → closed 9 min |
| S9 | Home unobservable | explicit IAM deny on `sagemaker:DescribeInferenceComponent` in eu-central-1 for the controller role | The first failed describe came 1 min after the deny (IAM propagation). The hunt began 5 min later (3 min `unobservable_minutes` + 2 min `down_minutes`), and spill went to 100% while the home was in fact healthy, as designed. After the deny was removed: 50/50, then drain, then close. | blind → hunt 5 min 1 s after the first failed describe; hunt → serving 9 min 19 s; unblind → closed 7 min |

Router traffic: S7 2,090 requests, 0 errors (161 served by us-west-2). S8 before the router fix:
138 of the requests sent while the home had zero copies failed with the 400. With the fix, while
nothing was serving, each failure counted toward the circuit breaker: 58 requests got the 400
(retried, with no other Region to go to) and, with the circuit open, 480 failed fast with
`NoRouteError` over 9 minutes. No Region had capacity, so failing was the only option. After the spill opened, 138 of 149 requests went to
eu-north-1; 11 failed in the first seconds while routers still held the old weights. S9: all 180
requests during the 100% spill went to eu-north-1.

Issues found in round 2 and fixed:

| # | Issue | Fix | Test |
|---|---|---|---|
| 9 | A scale-out refused for quota is logged once; after `ice_lookback_minutes` the controller saw a "healthy" home with desired == current | Desired is at least the scalable target's MinCapacity, so the gap stays visible until capacity arrives (needs `application-autoscaling:DescribeScalableTargets`) | sandbox S7 |
| 10 | An inference component at zero copies answers `ValidationError` (HTTP 400), which the router did not retry | That specific message is retryable: the model did not run | `test_component_without_capacity_is_retried` |
| 11 | The SPILLING reason kept saying "home down" after the home came back | Reason becomes "home back, <Region> serving" | `test_home_down_spills_everything_and_comes_back` |

Also added from reasoning, not from an observed failure: a hunt reuses an on-demand endpoint whose
delete is still pending instead of waiting to recreate it; state from an older config with more
Regions is trimmed; and a home that has not served yet is not treated as down, including when it is
unobservable.

Round 2 cost about $10 of instance time (2 homes on g7.2xlarge for about 75 minutes, 4 overflow
endpoints for about 20 minutes each).

## Round 3: saturation signal, router-reported latency, controller HA (14 November)

Homes on `ml.g7.2xlarge`, vLLM `max-num-seqs 32`, 1 copy. **llm-eu**: inference-component home
with `[workloads.saturation]` (`per_copy_capacity 32`, pre-warm 0.7, spill 0.9, close 0.6).
**llm-us**: plain-variant home with a trigger on the routers' own `RequestLatency` p90 ≥ 9 s.
Closed-loop load: N workers each send the next 256-token request when the last returns.

| # | Scenario | What happened | Key numbers |
|---|---|---|---|
| S10 | Demand climbs past pre-warm (EU, 10 → 24 concurrent) | Utilization 0.75 at the first full window. The hunt started at once with no `stall_minutes` wait, and traffic stayed 100% home. Once eu-north-1 served, it was held at share 0. | load step → hunt **1 min 39 s**; share 0 at u = 0.75 |
| S11 | Demand above capacity (40, then 60 concurrent) | The share followed `1 − 0.9/u`: 0.28 at u = 1.25, then 0.39 → 0.53 → 0.58 at u ≈ 2.1, stepping ≤ 0.3 per poll. Median latency stayed at the unloaded level. | p50 **5.7 s** at 60 concurrent, vs 5.6 s at 10 |
| S12 | Demand falls (60 → 10) | The total demand, including the overflow's share, fell below `close_at`, then drain, then delete. | close at u = 0.31 |
| S13 | Router p90 trigger (US, 8 → 60 concurrent, 32 slots) | Router p90 rose from 5.3 s to 11.4 s and crossed the threshold at the first full minute. Hunt, then us-west-2 at 50%. When the load dropped, it closed. | threshold crossed → hunt 4 min (`stall_minutes` + metric delay); 5,024 requests, 0 errors |
| S14 | Second controller racing the Lambda | A local controller read both items, paused 70 s while the Lambda wrote, then lost both conditional writes: `SKIPPED`, `stale_write` metric, **no SageMaker calls** | 2 of 2 workloads skipped |
| S15 | Controller stopped mid-spill | Routers kept the 72/28 split until the item was 300 s old, then sent 100% home. After a restart, the controller resumed from the stored state (SPILLING), drained and closed. | stale → home **5 min** after the last write; resume → closed 4 min |

Router totals: llm-eu 9,602 requests and llm-us 5,024, **all successful**.

Found and fixed in round 3:

| # | Issue | Fix | Test |
|---|---|---|---|
| 12 | A single quiet reading cancelled a hunt. The load generator stalled for 2 minutes, which also proves a 10 s metric can drop to 0 for reasons outside the endpoint. The hunt stood down while the endpoint was `Creating`. | With saturation, a hunt needs `clean_windows` consecutive readings below `close_at` before it stands down | `test_hunt_stands_down_only_below_close_at` |

Confirmed in round 3:
- **The reclaim logic worked.** When pressure came back while that endpoint was still pending delete, the hunt reused it instead of waiting.
- **The concurrency metrics are on by default.** `ConcurrentRequestsPerCopy` and `ConcurrentRequestsPerModel` were published every 10 s for all our endpoints, idle included, without any `MetricsConfig`. They follow the vLLM engine closely: "Running: 32, Waiting: 8" in the container log matched a metric value of 40.
- **SageMaker detailed observability was on** (`EnableDetailedObservability: true`), but CloudWatch OTel enrichment was off in the sandbox account (`GetOTelEnrichment: Stopped`). Without enrichment, its vLLM metrics (queue depth, TTFT) are not available to query.

Round 3 cost about $12 of instance time.

## Round 4: several overflow Regions and controller-driven growth (15 November)

Same model, image and saturation settings as round 3 (`per_copy_capacity 32`, pre-warm 0.7, spill
0.9, close 0.6). **llm-eu** only: inference-component home in eu-central-1, 1 copy on one
`ml.g7.2xlarge` (managed scaling capped at 1). On-demand fallbacks eu-north-1, then us-east-2,
pool `ml.g7.2xlarge` → `ml.g7e.2xlarge`, blueprint `max_instances = 2` and **no `scaling_metric`**,
so the controller sizes the endpoints itself. `max_overflow_regions = 2`. Closed-loop load,
256-token requests: 20 → 100 → 30 → 5 concurrent. In run 4b, one overflow Region was limited to
`ml.g7.2xlarge` with `max_instances = 3` against an account quota of 2. In run 4c, the new instance of a growth was made unable to load the model.

| # | Scenario | What happened | Key numbers |
|---|---|---|---|
| S16 | Demand far above home (100 concurrent, capacity 32) | Hunt, then eu-north-1 served; normal spill. | create → serving **8 min 45 s** |
| S17 | Demand above home + first overflow (u = 1.7 on 64 slots) | In the same poll, the controller raised eu-north-1 to 2 instances and started a create in us-east-2. us-east-2 joined the spill when it served; then the controller grew it to 2 as well. The overflow share followed the instance count: 0.367 / 0.367 at 1 + 1 instances, 0.556 / 0.278 at 2 + 1. | second instance **about 9 min**; us-east-2 create **8 min 15 s**; all 5 instances serving 18 min after the first spill |
| — | Latency at 100 concurrent | p50 / p90: home + 1 overflow instance 16.2 s / 17.0 s; with all capacity 5.6 s / 5.7 s, the unloaded level | |
| S18 | Demand falls (100 → 30 → 5) | Newest first, one unit per 2 quiet polls: us-east-2 2 → 1 (16:05), us-east-2 weight 0 (16:07) and deleted after `drain_minutes` (16:09), eu-north-1 2 → 1 (16:09). At 30 concurrent home alone was at u = 0.94, so the spill stayed open on one instance. At 5 it drained and closed. | 100 → 30: last extra Region gone in **6 min**; 30 → 5: closed in 4 min |
| S19 | Growth refused by the quota (run 4b) | eu-north-1 grew 1 → 2. The step to 3 was refused at once by `UpdateEndpointWeightsAndCapacities` with `ResourceLimitExceeded` ("'ml.g7.2xlarge for endpoint usage' is 2 Instances, with current utilization of 2"). The controller blocked growth there for `hunt_timeout_minutes`, did not retry, and kept spilling on 2 instances. | refusal → blocked in the next poll; endpoint unchanged (`InService`, 2/2) |
| S20 | Growth accepted, but the new instance does not serve (run 4c) | Once eu-north-1 served one instance, a test-only deny on the endpoint role blocked reads of the model bucket, so any new instance could not load the model. Real insufficient capacity cannot be produced on demand. This fault exercises the same path in the controller, but it does not prove that a real capacity shortage ends the same way. SageMaker accepted the increase (`Updating`, 1/2), then **rolled the endpoint back** to `InService`, 1/1, with a `FailureReason`. The status did not go to `Failed`. The first attempt ran on the code before the fix below and was only caught by `grow_timeout_minutes` (30 min, set for this run; the default is 20). After the fix, the second attempt (once `hunt_timeout_minutes` expired) was caught on the next poll. The serving instance was not affected. | rollback **5 min 19 s**, then 2 min 34 s on the second attempt; detected by the next poll, 23 s after the rollback; 38,766 requests, 0 errors, p50 unchanged at 16.8 s |
| S21 | Growth into a real capacity shortage (probe, no controller) | 30 endpoints, each with 1 instance of one type and `VariantInstanceProvisionTimeoutInSeconds = 900`, then a request for 2 instances, as the controller makes it. The table below has the results. | 2 of 18 increases hit insufficient capacity, both g6e.xlarge in eu-north-1 |
| S22 | The controller against that shortage (g6e.xlarge in eu-north-1) | Three spills, each growing the overflow from 1 to 2 instances. The shortage did not recur, and all three growths succeeded. See below. | 66,108 requests, 0 errors |

Router totals: run 4a 36,409 requests, run 4b 25,944, run 4c 38,766, **all successful**.

In run 4b, another 585 requests failed, from 17:24:18 on. They are a test artifact. The spill had
closed at 17:23, so the routing item sent 100% of traffic home and the overflow endpoint was
already deleted. The load generator was still in its last stage (5 workers) when the teardown
started. The teardown deleted the home inference component and then the home endpoint. From then on,
every request got `ValidationError` ("Inference Component xrs-home-euc1-ic ...", then "Endpoint
xrs-home-euc1 ..."). The router treats that error as retryable, but no other Region was serving, so
there was nowhere to retry. The controller rule was already disabled, so nothing hunted a
replacement. Each worker waits 1 s after an error, which is why 5 workers produced 585 errors in
2.5 minutes. In run 4c, the load was stopped before the teardown, and there were no errors.

Found and fixed in round 4:

| # | Issue | Fix | Test |
|---|---|---|---|
| 13 | An instance-count increase that SageMaker accepts but cannot deliver does not set the endpoint to `Failed`, so the controller waited for `grow_timeout_minutes`. The endpoint ends `InService` in one of two ways (S20, S21): rolled back, with the desired count back at the old value, or, for insufficient capacity, with the desired count still at the target. Either way it has a `FailureReason`. That `FailureReason` stays set after later successful updates, so on its own it is not a failure signal. | A growth counts as failed when the endpoint is serving, no longer `Updating`, and below the target count, 30 s or more after the request. The reason is kept in the state item as `last_grow_failure` | `test_rolled_back_growth_is_seen_on_the_next_poll`, `test_growth_without_capacity_is_seen_when_updating_ends` |

Confirmed in round 4:
- **Growing an endpoint takes as long as creating one.** The second instance of a running endpoint
  served after about 9 minutes, the same as a new endpoint in another Region. Growth and a new hunt
  therefore run in parallel rather than one after the other.
- **Growth works on Instance Pool endpoints.** `UpdateEndpointWeightsAndCapacities` with
  `DesiredInstanceCount` grew and shrank the pooled endpoints, and the endpoint stayed `Updating`
  (still serving) meanwhile.
- **A quota refusal is synchronous.** Unlike `CreateEndpoint` for a type with no quota (accepted,
  then failed at the provisioning timeout), an instance-count increase above the quota fails in the
  API call itself, so the controller sees it on the same poll.
- **An accepted increase that cannot be delivered does not set the endpoint to `Failed`.** If the new
  instance cannot start (S20), SageMaker rolls the endpoint back. If there is no capacity (S21), the
  update ends after the provisioning timeout, with `InService`, current 1, **desired still 2**, and
  "Unable to provision all the requested ML compute capacity due to InsufficientInstanceCapacity
  error. We are working to provision the remaining capacity." The controller now treats both as a
  failed growth on the next poll. `grow_timeout_minutes` is only a backstop.
- **"We are working to provision the remaining capacity" did not deliver within an hour.** After the
  second shortage in eu-north-1 (22:53), the endpoint stayed `InService`, 1 of 2, with an unchanged
  `LastModifiedTime` until it was deleted at 23:55. A late instance is therefore possible by the
  message but was not seen. If one arrives, the controller counts it and does not ask again
  (`test_late_instance_after_failed_growth_is_used_but_not_requested_again`). It is deleted with the
  endpoint when the spill closes.

S21, growth probe (a manual test in the test account, outside this repository), three batches between
20:48 and 23:55 on 15 November. Each endpoint was created with one instance of a single type and a
900 s provisioning timeout, then `DesiredInstanceCount = 2` was requested, as the controller does:

| Type | Region | Create (1 instance) | Increase to 2 |
|---|---|---|---|
| g6.xlarge | us-east-1, us-east-2, us-west-2, eu-central-1 | 8/8 ok, 8 min 36 s – 8 min 53 s | 8/8 ok, 8 min 35 s – 8 min 54 s |
| g6.xlarge | eu-north-1 | 1 of 2 ok, 9 min 19 s | 1/1 ok, 9 min 5 s |
| g6e.xlarge | us-east-2, us-west-2 | 4/4 ok, 8 min 51 s – 13 min 27 s | 4/4 ok, 8 min 37 s – 10 min 25 s |
| g6e.xlarge | eu-north-1 | 2/2 ok, 9 min 19 s and 13 min 22 s | **0/2: insufficient capacity after 16 min 9 s** each time: `InService`, 1 of 2, desired stays 2 |
| g6e.xlarge | eu-central-1 | 0/3, insufficient capacity, `Failed` after 16 min | – |
| g7e.2xlarge | eu-north-1, us-east-2 | 3/3 ok, 6 min 50 s – 7 min 22 s | 3/3 ok, 6 min 51 s – 7 min 50 s |
| g7e.2xlarge | us-east-1, eu-central-1, us-west-2 | 0/8, insufficient capacity, `Failed` after 16 min | – |

30 probes: 18 endpoints came up, 16 grew, and 2 hit a shortage on the increase, both g6e.xlarge in
eu-north-1. The provisioning timeout (900 s) bounds a failed increase as it bounds a failed create.
Capacity had changed since the matrix in section 1: g6.xlarge, which had failed in us-east-1 and
us-east-2, now came up there.

S22, the deployed controller against the same shortage (runs 4e and 4h). The overflow in
eu-north-1 was set to `ml.g6e.xlarge` only, the one combination that had failed to grow, and the
controller was driven through three spills at 100 concurrent requests. **The shortage did not
recur:** all three growths succeeded, after 15 min 56 s (just inside the timeout), 9 min 15 s and
10 min 5 s. The controller ended each one on the next poll, and the router sent 66,108 requests
with 0 errors. In round 4 the controller therefore did not meet a real shortage live; its reaction
was proven by replaying the S21 response through the real observation code
(`RecordedSageMakerResponses` in `tests/test_multi_overflow.py`). Round 7 later reproduced the
shortage live with the deployed controller.

Round 4 used about 9 instance-hours of `ml.g7.2xlarge`, plus about 8 instance-hours of g6, g6e and g7e for the S21 probe and S22.

## Round 5: measuring per_copy_capacity (16 November)

`python -m xr_overflow.capacity` ran against two `ml.g7.2xlarge` endpoints with the same model and
container (vLLM, `SM_VLLM_MAX_NUM_SEQS = 32`): an inference-component endpoint in eu-central-1 and
a plain-variant endpoint in us-east-1, with one copy each. The probe used the default levels and
60 s per level, and the request was a 256-token chat completion.

| Concurrent | Throughput (req/s), IC / variant | p90 (s), IC / variant | Mean, level ÷ throughput (s) |
|---|---|---|---|
| 1 | 0.197 / 0.195 | 5.09 / 5.14 | 5.09 / 5.13 |
| 8 | 1.52 / 1.50 | 5.24 / 5.32 | 5.25 / 5.33 |
| 16 | 2.95 / 2.91 | 5.42 / 5.48 | 5.42 / 5.50 |
| 32 | 5.60 / 5.54 | 5.76 / 5.76 | 5.72 / 5.78 |
| 48 | 5.46 / 5.43 | **11.2 / 11.3** | 8.79 / 8.85 |
| 64 | 5.68 / 5.65 | 11.3 / 11.3 | 11.3 / 11.3 |

- **Both recommended `per_copy_capacity = 32`.** That equals the container limit and the value set
  by hand in rounds 3 and 4. Throughput stopped rising at 48. Above 32, requests wait for a whole
  generation, so latency doubles.
- **SageMaker's metric agreed.** `ConcurrentRequestsPerCopy` and `ConcurrentRequestsPerModel` peaked
  at 64 during the run, the highest level sent. They count queued requests too, which is why
  utilization above 1.0 means waiting.
- **Per-type capacity read live.** With `per_copy_capacity_by_type = { "ml.g7.2xlarge" = 16 }`, `plan`
  read the instance type of the inference-component home and reported utilization 0.50 at 8
  concurrent requests. Without the table it reported 0.25.

Found and fixed in round 5:

| # | Issue | Fix | Test |
|---|---|---|---|
| 14 | `DescribeEndpoint` does not report the instance type of a single-type variant. The probe printed `None`, and per-type capacity would have used the default. | The type is read from the endpoint config, cached per config name. The stack grants `DescribeEndpointConfig` only when `per_copy_capacity_by_type` is set. | `test_per_type_capacity_can_read_endpoint_configs_only_when_set` |
| 15 | Onboarding wrote table keys unquoted, so `ml.g7e.2xlarge = 56` became a nested table | Keys are quoted when needed | `test_written_by_type_table_loads` |

Round 5 used about 1 instance-hour of `ml.g7.2xlarge`.

## Round 6: dashboard campaign and the capacity-based split (16 November)

Four spills with the round 4 settings: home `ml.g7.2xlarge` (one copy, 32 concurrent
requests), on-demand eu-north-1 then us-east-2 (pool `ml.g7.2xlarge` → `ml.g7e.2xlarge`, up to 2
instances each, `max_overflow_regions = 2`). Runs 2 and 3 used only eu-north-1 with
`max_instances = 3` against a quota of 2. Load went through the router, which published
`XrOverflow/Router` metrics: 20 → 100 → 30 → 5 concurrent 256-token requests.

A monitor script read the dashboard's own snapshot and metrics every 3 minutes, checked them
against the controller's state, and took screenshots of every tab: 159 screenshots and 102
snapshots in all. It found no inconsistencies beyond the expected one-poll delay between an
endpoint change and its `running_units` metric. Weights summed to 1 in every sample, and the browser
reported no errors. The hosted dashboard, signed in through Cognito, showed the same data.

| Run | What it exercised | Requests | Errors |
|---|---|---|---|
| 1 | two overflow Regions: eu-north-1 grew to 2, us-east-2 joined and grew to 2 (5 units at peak), then shrank newest first and closed | 40,372 | 1 `ModelError` from the overloaded home before the spill |
| 2 | growth refused by the quota (2 → 3), blocked for `hunt_timeout_minutes` | 21,289 | 1, the same |
| 3 | the same refusal, after fix 18 | 16,360 | 0 |
| 4 | run 1 again, after fix 19 | 43,151 | 0 |

**The traffic split when every Region is busy (fix 19).** Demand was 100 concurrent requests. While
eu-north-1 still had one instance, home and overflow together had 64 slots:

| Rule | Home (1 instance) | eu-north-1 (1 instance) |
|---|---|---|
| Before (run 1): home kept at `spill_at` | 26% of requests, p50 5.4 s | 74%, p50 **16.9 s** |
| After (run 4): split by capacity | 51%, p50 11.0 s | 49%, p50 6.7 s |

The slowest Region's median fell from 16.9 s to 11.0 s, and the request-weighted median from about
14 s to about 9 s. Both Regions are still past their capacity at this demand: only more capacity
helps, and the controller was already adding it. Once all 5 units served, both runs split the
same way (home 22–23%) at 5.6 s everywhere.

Found and fixed in round 6:

| # | Issue | Fix | Test |
|---|---|---|---|
| 16 | `overflow_share` reported only the first overflow Region's weight, so it under-reported with several overflow Regions | It is 1 minus home's weight | `test_metrics_for_the_dashboard` |
| 17 | The dashboard's charts drew lines across periods with no data, and showed axes like 0, 0, 0 with tiny values | Lines break at gaps, a lone datapoint is a dot, and axes are rounded (whole numbers for counts) | checked in the browser |
| 18 | A refused growth showed only "request refused" | The SageMaker message is kept: "ResourceLimitExceeded: … 'ml.g7.2xlarge for endpoint usage' is 2 Instances …" | `test_refused_growth_keeps_the_reason` |
| 19 | With demand above what home and overflow carry at `spill_at`, keeping home at `spill_at` overloaded a small overflow | The share is at most the overflow's part of the capacity | `test_share_switches_to_capacity_split_only_when_both_are_full` |

Round 6 used about 8 instance-hours of `ml.g7.2xlarge`. Screenshots and data: the dashboard
screenshots in `docs/` come from synthetic data; the run data is kept outside the repository.

## Round 7: instance cap, a real capacity shortage live, scoped IAM, cross-account router (16 November)

One spill with `[limits] max_total_instances = 2`, `-c scoped_scaling=true` and the hosted
dashboard behind a WAF allow list. Overflow eu-north-1 was restricted to `ml.g6e.xlarge`, the only
combination that had hit a shortage on growth (S21), then us-east-2. 100 concurrent requests.

| What | Result |
|---|---|
| Create in eu-north-1 | `ml.g6e.xlarge` took **24 minutes** to serve: SageMaker searched for capacity within the 900 s provisioning timeout and then succeeded. |
| Growth to 2 into a real shortage (the case S22 could not reproduce) | Requested at 18:34. At 18:50, SageMaker ended the update `InService`, 1 of 2, desired 2, "Unable to provision all the requested ML compute capacity due to InsufficientInstanceCapacity error. We are working to provision the remaining capacity." **The controller marked the growth failed on its next poll (18:50:08)**, kept the reason, blocked growth there, and kept spilling. |
| The missing instance | It **arrived about 12 minutes later** (current 2 by 19:03). The controller counted it, and the traffic split moved from 50/50 to 33/67 by capacity. This was not seen in S21, where the endpoint was deleted after an hour without it. |
| Instance cap 2 | After create and growth (2 units), the second overflow Region was not hunted: `instance_cap_reached` 10 times in 10 minutes, `managed_units` = 2, and the dashboard showed "2 of 2, cap reached". |
| Scoped IAM on real SageMaker targets | Every request by the scoped role was allowed or denied as intended (table in [path-to-production.md](path-to-production.md)). The first version of the statements was wrong in both directions: it blocked the role's own tagged creates and allowed `TagResource` on an untagged home target. That is fix 20. |
| Router through an invoker role | `Router(session=...)` with a role holding only `InvokeEndpoint` and `GetItem` served from home and overflow; the same session could not list endpoints. |
| Dashboard WAF | With an allow list excluding the tester, the page and API returned 403. With the tester's address added, the page loaded and the API returned Cognito's 401. |

Router totals: 27,870 requests (eu-central-1 17,985, eu-north-1 9,884), **1 error**: a
`ModelError` at 18:36:20 from the overloaded home endpoint, before the spill.

Found and fixed in round 7:

| # | Issue | Fix | Test |
|---|---|---|---|
| 20 | Scoped IAM: `RegisterScalableTarget` with `Tags` is also authorized as `TagResource`, and both see the requested tag as the resource tag, so a "no re-tag" deny also blocked the controller's own creates, and an allow on `aws:RequestTag` let the role tag (take over) untagged targets | The scoped role does not tag: it updates only owner-tagged targets, and an explicit deny covers `TagResource`/`UntagResource`. `scaling_metric` is rejected in scoped mode. | `test_scoped_scaling_uses_tags_and_never_tags`, manual test in the test account |
| 21 | Each CDK test synth left ~150 MB in `/tmp`, which filled it (the second time) | Tests synthesize into a temporary folder that is removed at exit | — |

Round 7 used about 3 instance-hours (g7.2xlarge home, g6e.xlarge overflow).

## Round 8: what can replace `Resource: "*"` (17 November)

When the controller calls `RegisterScalableTarget`, Application Auto Scaling checks that the caller
also holds the target service's and CloudWatch's permissions. Each case below is one temporary role
with one policy, calling `RegisterScalableTarget` (and, where noted, `PutScalingPolicy`) on two real
targets: an inference component in eu-central-1 and a plain endpoint variant in eu-north-1, both on
one `ml.g7.2xlarge`. "Refused" means Application Auto Scaling answered "User is missing the
following permissions". Cases marked *negative* grant the permission on another resource and
must be refused, which shows the check reads the resource.

| Permission the check demands | Narrowed to | Result |
|---|---|---|
| `sagemaker:UpdateInferenceComponentRuntimeConfig` (inference component) | the component's ARN | refused |
| | `*` + `aws:ResourceTag/xr:managed-by` (component tagged, then untagged) | refused both times |
| | `*` + another Region (*negative*) | refused, so the Region condition is evaluated |
| `sagemaker:UpdateEndpointWeightsAndCapacities`, `DescribeEndpointConfig` (variant) | the endpoint and its config's ARNs | **allowed** |
| | another endpoint (*negative*) | refused |
| | `*` + tag condition, endpoint tagged | allowed |
| `cloudwatch:PutMetricAlarm`, `DeleteAlarms` | `alarm:TargetTracking-*` | **allowed** (both targets) |
| | another alarm name (*negative*) | refused |
| | `alarm:TargetTracking-<resource id>-*`, the target's own alarm names | refused by the check, although `PutScalingPolicy` then created alarms with exactly those names |
| `cloudwatch:DescribeAlarms` | `alarm:TargetTracking-*` | refused, so it stays on `*` |

With the results applied, the stack's own generated policy (unscoped mode, a cold fallback and an
on-demand fallback with `scaling_metric`) registered the inference component's target, and
registered, set a target-tracking policy on, and deregistered the variant's target. A
`PutMetricAlarm` on an alarm not named `TargetTracking-*` and an
`UpdateEndpointWeightsAndCapacities` on another endpoint were both denied.

| # | Issue | Fix | Test |
|---|---|---|---|
| 22 | The on-demand validation grants (`DescribeEndpointConfig`, `UpdateEndpointWeightsAndCapacities`) and the alarm writes were on `*`: any endpoint's weights and capacities, and any alarm, in the configured Regions | Endpoint-config grant scoped to the on-demand names (the update is already granted on the endpoint ARNs); alarm writes on `alarm:TargetTracking-*`. `iam/controller-policy.json` updated to match. | `test_no_write_on_star_except_the_checks_without_a_resource`, manual test in the test account |

What stays on `*` is listed in [path-to-production.md](path-to-production.md#why-a-dedicated-account).
Round 8 used about 1 instance-hour (two `ml.g7.2xlarge` endpoints for about 30 minutes).

## Round 9: an on-demand endpoint in a VPC (17 November)

A private VPC in eu-north-1 with no internet path: two subnets in two Availability Zones, one
security group with egress only, and an S3 gateway endpoint. The blueprint had a
`[workloads.blueprint.vpc.eu-north-1]` table for those subnets and that group. Model
`ml.g7.2xlarge`, Qwen2.5-7B with vLLM, as in the earlier rounds.

| Step | Result |
|---|---|
| Account check (`xr_overflow.validate`, `vpc`) | Reported the one real problem: the execution role lacked the 9 EC2 network-interface permissions. After they were added, no problems. |
| IAM, with the stack's own generated statements and network isolation on | `CreateModel` with the configured subnets, group and isolation: **allowed**. Without `VpcConfig`, with a subnet not in the config, with another security group, or without isolation: **denied**. |
| Create as the controller role, with the controller's own `create_on_demand` | The model carried the configured `VpcConfig`. The endpoint was `InService` after **9.8 minutes**, in line with the 7–10 minutes measured without a VPC. |
| Inside the VPC | One SageMaker-managed network interface, in the first subnet, attached to the instance. The endpoint started with only the S3 gateway endpoint in the VPC: no NAT, internet gateway or ECR endpoint. The test did not show which path the image pull and model download took. |
| Invocation | One `InvokeEndpoint` through the public Regional API from outside the VPC: answered in 0.29 s. The VPC does not change how callers reach the endpoint. |
| Teardown | The endpoint was deleted. Its network interface stayed in the subnet, unattached (`available`), for over 40 minutes, which blocked deleting the security group and VPC until it was deleted by hand. The test had removed the execution role's network-interface permissions right after the endpoint delete. |

| # | Issue | Fix | Test |
|---|---|---|---|
| 23 | On-demand fallbacks could not run in a VPC: the blueprint had no `VpcConfig` or `EnableNetworkIsolation`, and onboarding did not read them from the home model | Per-Region `[workloads.blueprint.vpc.<region>]` and `network_isolation`; every on-demand Region needs its own VPC once one has one; IAM allows `CreateModel` only with the configured subnets, groups and isolation; the account check verifies subnets, groups, Availability Zones, the S3 path and the role's permissions; onboarding reads the home model's settings | `tests/test_vpc.py`, `test_vpc_blueprint_allows_create_model_only_in_that_vpc`, onboarding tests, manual test in the test account |

Round 9 used about 0.3 instance-hours of `ml.g7.2xlarge`. Network isolation was tested in IAM
only; the endpoint that served ran without it (see round 10).

## Round 10: network isolation on real endpoints (17 November)

Four endpoints on one `ml.g7.2xlarge` each, created at the same time. A and B were created by a
temporary role holding the stack's own generated statements, with the controller's own
`create_on_demand`. C and D are the control pair that proves the container really has no network:
the same image and settings, told to download a small model from the Hugging Face hub at start,
one isolated and one not.

| | Region | Isolation | VPC | Model files | Result |
|---|---|---|---|---|---|
| A | eu-north-1 | on | none | S3 (`model_data`) | **InService** after 9.2 min. 48 requests at 8 concurrent: 48 ok, p50 0.24 s. Streaming worked. |
| B | eu-north-1 | on | private VPC, S3 gateway endpoint only | S3 | **InService** after 9.2 min. The same 48 ok, p50 0.24 s, streaming worked. |
| C | us-east-2 | on | none | downloaded by the container | **Failed** after 20 min ("did not pass the ping health check"). The log shows why: `[Errno -3] Temporary failure in name resolution` for `huggingface.co`, 68 times over 11 restarts. The container could not even resolve a name. |
| D | us-east-2 | off | none | downloaded by the container | **InService** after 8.2 min. 48 ok, p50 0.12 s. The same container serves when it has network. |

`DescribeModel` reported `EnableNetworkIsolation: true` for A, B and C. Isolation does not stop
SageMaker from pulling the image or copying `model_data` into the container: A and B started as
fast as endpoints without isolation in earlier rounds. Callers invoked all of them through the
public Regional API from outside any VPC.

IAM, with network isolation set in the blueprint (sandbox, `CreateModel` as the controller's role):

| Request | No VPC in the config | With a VPC in the config |
|---|---|---|
| isolated (and in the VPC, when configured) | allowed | allowed |
| not isolated | **denied** | **denied** |
| `EnableNetworkIsolation = false` | **denied** | – |

| # | Issue | Fix | Test |
|---|---|---|---|
| 24 | With `network_isolation` but no VPC, the controller's role could still create a model without isolation (the condition only existed in the VPC statement) | One `CreateModel` statement per workload and on-demand Region, with `sagemaker:NetworkIsolation = true` whenever isolation is configured. The account check warns about isolation without `model_data`, since an isolated container cannot download its model. | `test_isolation_without_vpc_allows_only_isolated_models`, `test_isolation_without_model_data_warns`, manual test in the test account |

Teardown of B: with the execution role's network-interface permissions kept this time, SageMaker
removed its interface 11 minutes after the endpoint delete, and the VPC was then deleted (round 9:
with the permissions removed, over 40 minutes and a manual delete).

Round 10 used about 1.2 instance-hours of `ml.g7.2xlarge` (four endpoints, including the 20 minutes
C spent failing).

## Round 11: callers in a VPC without internet access (17 November)

The callers ran as two Lambda functions with the router and `xr_overflow.netcheck`, in eu-central-1:

- **Private caller:** a VPC with no internet or NAT gateway, with its own interface endpoint for
  SageMaker Runtime (private DNS on) and a DynamoDB gateway endpoint. Its Transit Gateway was peered
  with one in eu-north-1, as a customer network would be. `XrOverflowNet-eks-eu-north-1` (mode
  `private`) deployed in 109 s.
- **NAT caller:** private subnet, then an AWS Network Firewall whose policy held only the rule group
  from `XrOverflowEgress-batch` (mode `nat`), then a NAT gateway and an internet gateway.

The workload had a home inference component in eu-central-1 and an endpoint in eu-north-1, both on
`ml.g7.2xlarge`. The routing item sent 50% to each. The `netcheck` call names an endpoint that does
not exist; `AccessDeniedException` means it reached the API (the caller's role may invoke only the
real endpoints).

| Caller | eu-central-1 | eu-north-1 | Hugging Face, S3, STS | Router, 50/50 |
|---|---|---|---|---|
| private, standard names | 10.40.2.x (own endpoint), reached | resolved to public addresses, **TCP timed out** | no route (timeouts) | 6 of 6 served at home; 2 waited 12.8 s for the failed eu-north-1 attempt before the retry, then the circuit opened |
| private, `endpoint_urls` from the stack output | 10.40.2.x, reached | `vpce-….vpce.amazonaws.com` resolved to **10.255.0.69 and .185**, reached | no route | **10 + 10 served**, 0 errors, 0.17–0.51 s |
| NAT with the allow list | public addresses, reached | public addresses, reached | **blocked** (TLS handshake timed out at the firewall) | **10 + 10 served**, 0 errors, 0.17–0.35 s |

The DynamoDB read worked in all three (gateway endpoint for the private caller, allow list for the
NAT caller). The endpoint-specific DNS name resolved from a VPC with no Route 53 zone, through the
default VPC resolver.

After the run, the private-mode stack was rewritten from CDK's `Vpc` construct to plain CloudFormation
resources, so that `cdk synth` needs no AWS lookup and the stack has no helper Lambda. The final
version was deployed again against a new Transit Gateway: created in 68 s, the endpoint `available`
with private DNS off, the attachment `available`, flow logs delivering, and the output URL resolving
to two 10.255.0.x addresses. Then it was destroyed.

Teardown note for NAT mode: Network Firewall refuses to delete a firewall while a route table still
points at its endpoint. Remove those routes first.

Round 11 used about 1 instance-hour of `ml.g7.2xlarge`, plus some hours of Transit Gateway,
interface endpoint, NAT gateway and Network Firewall time.

## Round 12: SOCI images, repeated cold wakes, router ports, a private EKS caller in another account (17 November)

**SOCI-indexed images.** The vLLM DLC repository publishes each tag also as `…-sagemaker-soci`.
`CreateModel` with that tag failed at once, in eu-north-1 and us-east-2:

> `ValidationException: Unsupported manifest media type application/vnd.oci.image.index.v1+json … Ensure that valid manifest media type is used for specified image.`

The `-soci` tag is an OCI image index. The plain tag is a single Docker v2 manifest (9.98 GB).
SageMaker documents SOCI for Studio, training jobs and processing jobs, not for endpoints, so the
image pull stays in every cold and on-demand start. `xr_overflow.validate` now reports an image
index as an error before `cdk deploy` (fix 25).

**Cold wakes on g7.2xlarge** (the open point from round 1, which had a single g6e sample). One
inference-component endpoint in us-east-2, managed instance scaling 0–1, woken as the controller
does (`RegisterScalableTarget MinCapacity=1`), three times:

| Step | Time |
|---|---|
| Endpoint create, then component with 1 copy (once) | 137 s, then 397 s |
| Sleep: copies to 0, until managed scaling releases the instance | 768, 768, 767 s |
| **Wake 1, 2, 3: first good request** | **579, 583, 583 s** |
| On-demand create, same type, same day: us-west-2 (2 runs), eu-north-1 (2 runs) | 488, 488 s; 590, 499 s |
| On-demand create in us-east-2, round 1 (section 1) | 490 s |

With g7 capacity available, a cold wake took 579–583 s, **no faster** than creating the endpoint
(488–590 s). Round 1's conclusion holds with more samples: a cold fallback does not start
faster. Its advantages are elsewhere: no create call that can be refused for quota, and the endpoint,
role and configuration exist already.

**Router ports, live.** The TypeScript and Java routers ran from a workstation against that endpoint,
with a routing item that sent everything to a Region whose URL pointed at a refused port:

| Component state | `invoke` | `invokeStream` |
|---|---|---|
| 0 copies | refused port → retried in us-east-2 → "Inference Component has no capacity", classed retryable, raised (no Region left) | same |
| 1 copy | refused port → retried, served by us-east-2 (TypeScript 0.6 s, Java 1.2 s) | retried, 3,194 bytes streamed |

**A private EKS caller in another account** (a follow-up to round 11). Endpoints in the
sandbox account (two `ml.m5.large` echo endpoints, us-east-1 home and us-west-2), callers in a second
account:

- `XrOverflowCallerEks-eks` (new, `-c caller_eks=eks`): VPC 10.40.0.0/16 in us-east-1 with no internet
  or NAT gateway, private-only cluster API, one `t3.medium` node, Pod Identity. Created in 14.5 minutes
  (cluster 12.5, node group under 2). The node joined through the interface endpoints alone.
- `XrOverflowNet-eks-us-west-2` (mode `private`): created in 132 s.
- Customer side, built by the harness: Transit Gateways in us-east-1 and us-west-2 with peering and
  static routes.
- The pod's role may only assume an invoker role in the inference account; the invoker role may
  invoke the two endpoints and read the table.

The check Job (`infra/eks/check.py`: netcheck, then 20 router calls) ran as the invoker role:

| Run | us-east-1 | us-west-2 | Router |
|---|---|---|---|
| 50/50 | own interface endpoint, 10.40.1.205, reached | `vpce-…` name → 10.255.0.213 and .74, reached | 8 + 12 served, 0 errors, p50 77 ms |
| 100% us-west-2 | reached | reached | 20 served there, p50 78 ms |
| 100% us-west-2, Transit Gateway route to the endpoint VPC removed | reached | TCP timed out | **20 served at home**: 3 retried after a connect timeout, then the circuit opened, 0 errors |

The cross-account table read and both Regions' invokes went through the pod's VPC with no internet
path. Two problems were found on the way:

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 25 | The DLC `-soci` image tags are OCI image indexes, which `CreateModel` rejects for endpoints | The first hunt fails in `CreateModel` | The account check reports an image index as an error | `test_an_image_index_is_an_error` |
| 26 | Pod Identity sessions carry session tags, so assuming another account's role from a pod also needs `sts:TagSession`, on both sides | `AccessDenied … not authorized to perform: sts:TagSession` | The test caller's pod role has `sts:AssumeRole` and `sts:TagSession` on the invoker role; the README's cross-account note says the invoker's trust policy needs both | manual test in the test account |

A third problem was in the check script itself: a profile with `role_arn` and no `region` sends
`AssumeRole` to the global `sts.amazonaws.com`, which a VPC without internet cannot reach. The
script's profile now names the Region.

Round 12 used about 2 instance-hours of `ml.g7.2xlarge` (four creates and the cold endpoint),
about 1 hour of two `ml.m5.large` endpoints, and about 1 hour of the EKS cluster, Transit Gateways
and interface endpoints.

## Round 13: a controller with no internet path (18 November)

The controller Lambda in a VPC with no internet or NAT gateway
(`[controller_network]`, `-c private_controller=true`). Controller in us-west-2, in dry run, with
its own table. Workload: home `ml.m5.large` echo endpoint in us-east-1, second endpoint in us-west-2.
Customer side, built by the harness: Transit Gateways in both Regions, peered, with static routes.

| Step | Result |
|---|---|
| `XrOverflowCtlNet-us-east-1` (four interface endpoints, private DNS off, TGW attachment) | created in 208 s; output `ServiceUrls` with the four `vpce-…` URLs |
| `XrOverflow` with the Lambda in its VPC (four endpoints with private DNS, DynamoDB gateway endpoint) | created in 273 s |
| Polls, path up | 1.3–1.4 s each; both Regions observed, routing item written (`CLOSED`, 100% home) |
| Route to the us-east-1 endpoint VPC removed | each poll logged `observe failed … region=us-east-1` (connect timeout on the `vpce-….api.sagemaker.us-east-1` URL), kept the last state, and wrote the item. Poll time **40.7 s** with a 5 s connect timeout |
| Same, after fix 27 | **16.7 s** per poll |
| Route restored | next poll 1.4 s, both Regions observed |

The home's observation failing did not change the routing: without `unobservable_minutes` (opt-in),
an unobservable home is not treated as down.

The polls exercised SageMaker (`DescribeEndpoint`, `ListTags`) and Application Auto Scaling
through the remote endpoints, and DynamoDB through the gateway endpoint. The workload had no
trigger metric, saturation or on-demand fallback, so the CloudWatch and Service Quotas endpoints
were created but not called.

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 27 | The controller's clients used a 5 s connect timeout with 3 attempts | One unreachable Region took 40.7 s of the 55 s poll (several addresses per name, times attempts), leaving little time for the other workloads | Connect timeout 2 s: 16.7 s for the same case. AWS endpoints accept a connection in milliseconds, even from another Region | manual test in the test account |

**Re-run with the final stack** (after the ENI permissions moved to their own IAM policy for the
scanner exception): deployed in 274 s; the role's default policy no longer holds the EC2 actions,
the separate policy does, and the function came up `Active` in its two subnets. Polls with the path
up took 1.2–1.3 s, both Regions observed. With the forward route to the us-east-1 endpoint VPC
removed, polls logged the connect timeout and took 4.5 s, against 16.7 s for the same cut in the
first run; after restoring the route, 1.2 s. Likely cause of the difference, not verified: the same
Lambda environment had just failed 6 polls (below), so botocore's standard-mode retry quota was low
and fewer attempts were made. Either way the poll stayed well inside its 55 s. The harness first
missed the return route in us-east-1 (the peering was not yet associated there, `IncorrectState`):
requests left and replies did not come back, and those 6 polls took 16.7 s each.

Round 13 used about 2 hours of two `ml.m5.large` endpoints, eight interface endpoints in two
Regions, two Transit Gateways and a peering attachment (both runs).

## Round 14: latency, plain SDK vs this sample's router (19 November)

Full results, method and a by-component chart: **[latency.md](latency.md)**. Echo endpoints on
`ml.m5.large` in eu-west-1, eu-central-1 and us-east-1, plus Qwen2.5-7B on `ml.g7.2xlarge` in
eu-central-1 and us-east-1 for the end-to-end test. Callers: a Lambda function in eu-west-1 and a
workstation in Ireland. About 15,000 requests, 0 errors.

| Measurement (p50, Lambda caller) | Plain SDK | This sample's router |
|---|---|---|
| 1 KB, same Region | 9.1 ms | 9.5 ms |
| 1 KB, eu-central-1 | 30.5 ms | 29.8 ms |
| 1 KB, us-east-1 | 76.8 ms | 77.2 ms |
| LLM, 64 tokens, eu-central-1 | 1293.5 ms | 1295.5 ms |
| LLM streaming, first byte, eu-central-1 | 53.0 ms | 56.2 ms |

This sample's router costs 0.3–5.3 µs of CPU per request (Java to Python) and no network hop.

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 28 | The router's botocore config set `retries.max_attempts = 1`, which in botocore means one *retry* | Two attempts to the same Region before the router's own retry: a Region whose address doesn't answer cost 4.1 s per request instead of 2 s | `total_max_attempts = 1` in the router, `netcheck` and `capacity`; measured 2.0 s afterwards. The TypeScript and Java ports were already right | `test_the_sdk_makes_one_attempt_the_router_does_the_retry` |

Harness note: a synchronous Lambda invocation from the workstation that runs longer than about 6
minutes does not return, although the function finishes (an idle connection cut on the workstation's
network). Long runs were split into 3-minute invocations.

Round 14 used about 4 hours of three `ml.m5.large` endpoints and about 30 minutes of two
`ml.g7.2xlarge` endpoints.

## Round 15: the router under failure and saturation (23–24 November)

Fault-injection endpoints on `ml.m5.large` (home and two standbys) and Qwen2.5-7B on `ml.g7.2xlarge`
with a bounded vLLM queue (home sheds above 12 in flight, about 5 req/s), driven by an open-loop load
generator: 1→3→6→9→3 req/s steps on GPU, up to 40 req/s on CPU.

| Finding | Measured (after fix 29) |
|---|---|
| CPU home shedding above 4 in flight with 503, 10–40 req/s | 0% errors: the shed request is retried at once in the other Region |
| GPU, 6 req/s | 0% errors, 34% served by the standby (admission control, `max_in_flight 12`) |
| GPU, 9 req/s | 8.8% errors (both Regions at their limit) |
| GPU, back to 3 req/s | 0.2% errors, all at home |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 29 | The router's circuit breaker counted overload (shed 503/429, throttling, no capacity) as failures | Under saturation both Regions shed some requests, their circuits kept opening, and the router refused 74–92% of requests (`NoRouteError`) on the GPU ramp | Overload is retried elsewhere but doesn't open the circuit, in Python, TypeScript and Java. Re-run: 0% errors at 6 req/s, 8.8% at 9 req/s | `test_overload_is_retried_but_never_opens_the_circuit` (and the TypeScript and Java equivalents) |

Round 15 used about 7 instance-hours of `ml.g7.2xlarge` and about 40 instance-hours of `ml.m5.large`.

## Round 16: live revalidation of the review fixes (30 November)

A code review (controller, infrastructure, the three router ports, docs) produced a round of fixes
before any live run: dry run publishes 100% home, tag-conditioned deletes and exact endpoint ARNs in
IAM, a standby controller, atomic admission and stream close semantics in the routers, `Shed` and
`Errors` as separate metrics, table-read backoff, and `unobservable_minutes` defaulting to 5 with
housekeeping kept running while home is unobservable. This round ran each of those fixes against
real services, on CPU: fault-injection endpoints on `ml.m5.large` (home `fi-euc1` in eu-central-1
with `max_inflight 2`, warm fallback `fi-eun1` in eu-north-1, an on-demand endpoint created by the
controller in eu-west-1), the controller stack with the dashboard in us-east-1, one account. IAM
behaviour was tested by assuming the controller role itself (a temporary trust entry) and by inline
`Deny` statements on `sagemaker:DescribeEndpoint` to make one Region unobservable.

| Fix under test | Result |
|---|---|
| Dry run publishes 100% home | Home at utilization 2.5: the controller decided SPILLING to eu-north-1 at 50%, the routing item stayed `weights {home: 1.0}`, `serving [home]`, `dry_run true` for 7 polls; the decision stayed visible as `state.dry_run_weights` |
| Dry-run role cannot change capacity | Besides Describe/List/Get the role has only `dynamodb:PutItem` and log writes |
| Live spill, extra hunt, exact-ARN IAM | SPILLING to eu-north-1 within one poll, ramp 0.3 → 0.5; above both capacities the controller created `r16-od-euw1` (tags `xr:managed-by`, `xr:workload`), serving after about 3 min, three-way split, then grew it to 2 instances; no AccessDenied |
| Delete requires the controller's tag | An untagged endpoint under the on-demand name is left alone by garbage collection; `DeleteEndpoint` on it, and on an unrelated endpoint, is denied to the controller role |
| Unobservable overflow keeps the spill | `DescribeEndpoint` denied on the overflow for 7 polls: phase and overflow kept, `overflow_observe_error` 1 per poll (fix 30 below) |
| Housekeeping during the home freeze | `DescribeEndpoint` denied on home: a tagged unused endpoint was still released ("not in use") while the phase stayed CLOSED |
| Drain and release | Load off → home 1.0 → DRAINING → CLOSED → on-demand endpoint deleted in the next poll |
| Drill guards | Refuses to run while an endpoint it did not create exists; alone, it created the endpoint, served after 138 s, got a 200, deleted it |
| Routers under shedding | Python, TypeScript and Java at 10–20 req/s against a home that sheds above 2 in flight: 45–112 requests retried in another Region, 0 errors; a stream closed after its first chunk and one not read do not open the circuit |
| Table outage (router) | Every refresh failing for 60 s: 82 requests kept flowing on the last route, one warning per refresh interval |
| Dashboard | Hosted-UI sign-in, snapshot and metrics 200; `/api/decisions` with six `before` fields, a non-number, `1` or nothing → 400; without a token → 401; Cognito client has no password flow; site bucket logs to the CDN log bucket |
| Autoscaled on-demand endpoint | `RegisterScalableTarget` with Tags by the controller role: denied before fix 31, allowed after, target tagged `xr:managed-by` |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 30 | An overflow Region that could not be observed left `serving` and fell back to the one-copy default capacity | Routers stopped using a Region that was still serving; its weight dropped from 0.21 to 0.04 while the spill stayed open | An unobservable Region keeps its last `serving` membership and last-known copies and capacity | `test_unobservable_overflow_keeps_serving_and_weight` |
| 31 | The role lacked `application-autoscaling:TagResource` for on-demand endpoints with `scaling_metric` (fix 20 covered cold inference components only) | `configure_scaling` registers the new target with Tags, which is also authorized as TagResource: AccessDenied, no autoscaling on the new endpoint | `TagScalableTargets` (own tag key, configured Regions) whenever a blueprint sets `scaling_metric`, unscoped role only | `test_autoscaled_on_demand_endpoints_can_tag_their_target` |

Also found: a controller switched from dry run to live carried `dry_run_weights` in `state` (now
dropped on save); an inline IAM `Deny` takes about 3 minutes to apply to a running Lambda's role; a
hand-disabled EventBridge rule stays disabled through `cdk deploy`; the drill under the configured
on-demand name while the controller is live makes the controller try to delete the drill's endpoint
(documented in the README and cheatsheet). On CPU the delete of an on-demand endpoint completes
within one poll, so the pending-delete path could only be exercised by unit tests. Round 16 used
about 12 instance-hours of `ml.m5.large`.

## Round 17: the EKS provider live, on CPU (5 December)

The EKS extension ([docs/eks.md](eks.md)) against real clusters: two EKS Auto Mode clusters from
`infra/eks/serving` (`ai-euw1` home in eu-west-1, `ai-eun1` in eu-north-1 with a cold Deployment at
0 replicas and an on-demand one), the fault-injection server as the model (now with a ConfigMap mode
file, SSE on `stream: true` and vLLM-shaped `/metrics` gauges), one HTTPS ALB per model name as the
entry point (EKS Auto Mode's load balancing, a self-signed certificate imported into ACM, inbound
limited to the test host), the CloudWatch Observability add-on with a second agent scraping the pods'
metrics into `ContainerInsights/Prometheus`, and the controller stack in us-east-1 with two workloads
on the same home (`r17` with the cold standby, `r17od` with the on-demand one).

| Check | Result |
|---|---|
| Access entries and RBAC | `eks_access grant` created the access entries and applied the Roles; `kubectl auth can-i` as the groups: the controller group scales and deletes in `llm` only, the read-only group cannot scale; `validate --only eks` clean |
| Observation | both workloads observed: home serving (1 ready replica), cold standby not serving (0), on-demand absent and unmanaged |
| Stall → pre-warm → spill | home desired 2 with one pod unschedulable: after `stall_minutes` HUNTING, the cold Deployment scaled to 1, SPILLING once its pod was ready (about a minute on a warm node), `serving` with both Regions |
| Recovery → drain → cold back to 0 | DRAINING a minute after home recovered, CLOSED after `clean_windows`, the standby scaled back to 0 after `drain_minutes` |
| On-demand Deployment | applied from the blueprint with labels `xr.aws/managed-by`, `xr.aws/workload=r17od`; served behind its ALB; Deployment and ConfigMap deleted when the spill closed |
| Ownership guards | an unlabelled Deployment under the on-demand name: the hunt reports "stalled, no candidates", nothing is applied over it, garbage collection leaves it (fix 33) |
| Saturation signal | vLLM-shaped gauges scraped every 15 s reach CloudWatch with `ClusterName`, `Namespace`, `PodName`; at 20 req/s and 500 ms per request (10 in flight, capacity 8) `utilization` read 1.25 → HUNTING → SPILLING at share 0.28 (= 1 − 0.9/1.25), without any stall |
| Routers over HTTPS | Python router with `ca_file` against the two ALBs: 200 requests split by the published weights; with home shedding above 2 in flight, 600 requests at 20 req/s: 244 retried in eu-north-1, 0 errors, circuits closed; streams of 6 SSE events flow, an early close releases the slot |
| Drill | the cold Deployment scaled to 1, served 17 s after the request (CPU, node already present), request OK, scaled back to 0 |
| Capacity events | CPU cannot produce InsufficientInstanceCapacity; the pending pod carried `FailedScheduling: 0/1 nodes are available: 1 Insufficient cpu` and Auto Mode created no NodeClaim for it. The ICE event path stays unit-tested |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 32 | With `[workloads.saturation]` set but no concurrency data yet (metrics not scraped), a spill opened by a stall published 0% to the overflow | A pre-warmed standby served nothing until the metrics appeared | When utilization is unknown and the share is 0, the weights follow the fixed `ramp` steps, as a workload without a saturation signal would | `test_stall_prewarms_then_spills` |
| 33 | `create_on_demand` used server-side apply, which would have taken over a Deployment of the same name that the controller did not create | Someone else's Deployment relabelled and later deleted by the controller | The create refuses a Deployment under that name without the controller's labels for this workload (the hunt then has no candidate) | `test_create_never_adopts_a_foreign_deployment` |
| 34 | CloudWatch Metrics Insights accepts one query per `GetMetricData` call | The concurrency read failed with `ValidationError`; utilization stayed unknown | One call per metric; per-pod series (`GROUP BY PodName`) averaged over the window and summed, so the scrape interval cannot inflate the total | `test_running_plus_waiting_per_ready_replica` |
| 35 | The write Role lacked ConfigMaps | The blueprint's ConfigMap could not be applied: the on-demand create failed | `configmaps` create/patch/delete in `xr-overflow-write` | `test_rbac_renders_cluster_objects_once_and_namespace_objects_per_namespace` |

Also found: the `FI_PORT` environment variable collided with Kubernetes' service-link variable for a
Service named `fi` (renamed); a TLS verification failure was classed as a connection error (now
`TlsError`: not retried, neutral for the circuit); the drill needed `--ca-file` for a private
certificate; a Lambda outside a VPC cannot reach a cluster API endpoint restricted to the operator's
CIDRs (the sandbox opened the endpoint, IAM still authenticating; production uses the private
endpoint through the controller VPC); gauges are point samples, so a load generator that fires one
burst per second reads as 0 at every scrape. Round 17 used about 5 hours of two small CPU nodes and two
EKS control planes.

## Round 18: EKS on GPU, VPC Lattice, the routers in the cluster, a real capacity shortage (5 December)

Same two EKS Auto Mode clusters as round 17 (`ai-euw1` home in eu-west-1, `ai-eun1` in eu-north-1),
this time with GPU NodePools (families g5/g6/g6e, sizes xlarge and 2xlarge, on-demand) and vLLM
0.34 serving Qwen2.5-1.5B-Instruct with `--max-num-seqs 4 --max-num-queued-reqs 4`, so one replica
takes 4 requests at a time, queues 4 and sheds the rest with 503. The home sits behind an internal ALB
with a **VPC Lattice** service in front of it (`AWS_IAM` auth policy, `auth = "sigv4:vpc-lattice-svcs"`);
the standby and the on-demand Deployment in eu-north-1 behind HTTPS ALBs. The Python, TypeScript and
Java routers run as Kubernetes Jobs in the home cluster (one image, `infra/eks/routers`), as an
EKS Pod Identity role allowed by the Lattice policy. Two workloads on the same home: `r18` (cold
standby `vllm` at 0 replicas, `min = 0`) and `r18od` (on-demand `vllm-od` from a blueprint). Controller
in us-east-1, `stall_minutes = 3`, `ice_lookback_minutes = 5`, `[workloads.saturation]` with
`per_copy_capacity = 4`, `prewarm_at = 0.7`, `spill_at = 0.9`, `max_step = 0.3`.

| Check | Result |
|---|---|
| Routers through VPC Lattice with IAM | each of the three routers, 60 requests at 2 req/s, 24 tokens: **60/60, 0 errors**, p50 212–235 ms, p90 242–283 ms; a 26-chunk SSE stream arrived unbuffered; an early close released the slot. The first run had 403s for a minute in two of three routers (auth policy propagation on the service network), then none |
| Lattice signing | the first requests failed with `Signed payloads are not supported`: Lattice wants `x-amz-content-sha256: UNSIGNED-PAYLOAD` (fix 36); the ALBs (self-signed certificate, `ca_file`) and Lattice (public certificate) in the same router needed the CA file to add to the system roots rather than replace them |
| GPU standby pre-warm and spill | under 4 req/s of 256-token requests the home read utilization 0.81–1.0 and shed about 55% (1,698 of 3,142 requests in 12 minutes were 503s); `r18` pre-warmed the standby on a g6.2xlarge, SPILLING with `serving` both Regions; weights 0–0.10 while utilization hovered at 0.9–1.0 |
| Shed requests retried into the overflow | the Python router's log: `retryable error ModelError, retrying in eu-north-1` for every 503; the 20-minute run: 2,465 requests served (2,105 home, 360 overflow), 453 of them on the retry, utilization up to 1.94, **weights 0.5/0.5** at the peak, down by 0.3 per minute once the load stopped |
| Real InsufficientInstanceCapacity | with the NodePool asked for g6e.12xlarge (ICE in both AZs plus `VcpuLimitExceeded`) and then for g6/g6e xlarge and 2xlarge (**genuinely out of capacity in eu-north-1a and eu-north-1b at 05:45–06:02 UTC**), Auto Mode put `InsufficientCapacityError` Warning events on the pod and the NodeClaim within 7–10 s of the pod; the controller classed them as capacity (`hunt_region_failed`, `no_fallback_candidates`), deleted the Deployment, CLOSED with "stalled, no candidates", and retried the hunt after `cooldown_minutes` |
| ICE recovery | after widening the NodePool to g4dn/g5/g6/g6e/g7, the next hunt got a **g4dn.xlarge in 35 s**; the controller's own earlier ICE event then ended that hunt one tick later (fix 37). With the fix deployed: hunt opened 06:23:40, pod Ready 06:29:50 (**6 min 10 s**: 35 s node, 3 min 50 s pulling `vllm/vllm-openai:v0.34.0`, 1 min 40 s model download and vLLM start), SPILLING with `eu-north-1 serving`, both workloads at 0.5/0.5 at the peak |
| Drain and release | load off at 06:42: weights 0.45 → 0.15 → 0 by 06:45, DRAINING at 06:49 ("home healthy, draining overflow"), CLOSED at 06:51 with the on-demand Deployment deleted and the standby back to 0; Auto Mode removed the empty GPU nodes about 10 minutes later |
| Drill on GPU | `drill --workload r18 --region eu-north-1 --ca-file …`: the standby scaled to 1, **serving 394 s after the request** on a fresh g4dn.xlarge, request OK in 1.24 s, scaled back to 0 |
| Observations across clusters | `kubectl auth can-i` as the controller group unchanged from round 17; the controller observed both clusters every minute for 2 hours without an observe error |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 36 | The SigV4 signer hashed the request body; VPC Lattice rejects signed payloads | Every request through Lattice failed with 403 `Signed payloads are not supported` | `auth = "sigv4:vpc-lattice-svcs"` signs with `x-amz-content-sha256: UNSIGNED-PAYLOAD` in all three routers; API Gateway keeps the signed hash | `test_signed_headers_for_lattice` and the matching TypeScript and Java tests |
| 37 | A NodeClaim's `InsufficientCapacityError` event counted for every Deployment in the cluster within `ice_lookback_minutes`, including the event left by the previous hunt | The next hunt was declared failed one tick after it started, while its node was launching; with one candidate Region the controller cycled create → "ICE" → delete every `cooldown_minutes` as long as the stale event was younger than the lookback | A NodeClaim event counts only when the NodeClaim was nominated for one of the Deployment's current pods (Karpenter's `Nominated` event on the pod); pod events were already matched by pod name | `test_nodeclaim_event_of_an_earlier_attempt_does_not_fail_the_current_pod` |

Also found and fixed: the vLLM manifests disable `enableServiceLinks` (a Service named like the app
injects `VLLM_PORT=tcp://…` and vLLM reads it as a port); `ca_file`/`caFile` adds to the system roots
instead of replacing them; `cdk deploy` run from `infra/` could not validate a blueprint manifest
given relative to the config file (the path now resolves against the config file, as the bundle
already did); the serving stack now puts nodes in private subnets only, because a node in a public
subnet left for the other Region's ALB through its own public address and not through the NAT
gateway the ALB allowed. The Lattice auth policy has to be on the service network as well as on
the service, or callers get 403 for the first minute and intermittently after.

What the round says about the design. Utilization from vLLM's gauges is a point sample every 15 s:
with the queue bounded at 4 the gauge reads at most 8, so utilization peaked at 1.94 and the share
formula (1 − 0.9/1.94 ≈ 0.54) gave the overflow half the traffic; a server that sheds instead of
queuing shows a lower utilization than its real demand, and the second mechanism (the router retrying
a 503 in the other Region, neutral for the circuit) carried the difference. Time to serve a cold
Deployment on EKS Auto Mode is the image pull: 3 min 50 s of the 6 min 10 s was pulling the 10 GB
vLLM image onto a fresh node; a pre-pulled node image, SOCI or a smaller serving image is where the
minutes are. Capacity shortages on EKS surface in seconds (the event), not in the 30 minutes
SageMaker took in round 1, so `stall_minutes` matters less on EKS than `cooldown_minutes` and the
NodePool's instance-type list. Round 18 ran about 3 hours with one g5.xlarge in eu-west-1 and
g6.2xlarge/g4dn.xlarge nodes in eu-north-1 on and off, two EKS control planes, one Lattice service.

## Round 19: a SageMaker HyperPod cluster as the standby (5 December)

The same home as round 18 (vLLM on `ai-euw1` behind VPC Lattice) with the standby on a **SageMaker
HyperPod cluster with EKS orchestration** in eu-north-1, built with the official CloudFormation main
stack (`aws/sagemaker-hyperpod-cluster-setup`, inference feature on, FSx/observability/Dynamo/gateway
off): VPC, EKS 1.34 (`xr-hp-eks`), the HyperPod Helm chart, HyperPod cluster `xr-hp` with instance
groups `system` (1× ml.c5.2xlarge) and `gpu` (1× ml.g5.xlarge; the sandbox's HyperPod quota is 1 per
GPU type), cert-manager, KEDA, the ALB controller and the HyperPod Inference operator (v3.x). The model
is an `InferenceEndpointConfig` `llm/vllm-hp` (Hugging Face source, vLLM 0.34, Qwen2.5-1.5B,
`endpointName` set so the operator registers a SageMaker endpoint). The endpoint in the controller's
config: `kind = "eks"`, `hyperpod = true`, `min = 0`, `url` = the SageMaker runtime invocation URL,
`auth = "sigv4:sagemaker"`. The in-cluster Python router drove the load from the home cluster.

| Check | Result |
|---|---|
| Cluster creation | stack to HyperPod `InService` with both nodes Ready in 29 minutes; the full stack (operator included) in 33 |
| What the stack did not do | the operator's init check needs the FSx CSI driver even with FSx off; the stack created neither the cluster's IAM OIDC provider nor the ALB controller's role and service account (the operator and KEDA pods could not assume their roles, the ALB controller had no pods); the operator role lacked `acm:AddTagsToCertificate`, so the first reconcile failed on its certificate import; the nodes had the one-ENI pod limit (14), which two small nodes' system pods filled. Each fixed by hand (section in [docs/eks.md](eks.md#sagemaker-hyperpod-clusters)) |
| InferenceEndpointConfig → model | the operator created the Deployment (vLLM plus an nginx sidecar and an OTel collector), a Service, an **internal** ALB with a cert-manager certificate, and the SageMaker endpoint `xr-r19-vllm-hp` (`InService` 2 min 30 s after the config, with the image already on the node); `invoke-endpoint` and the sample's HTTP transport with `sigv4:sagemaker` both returned the chat completion (0.47 s) |
| `spec.replicas` after creation | `kubectl scale inferenceendpointconfig … --replicas=0` and `=2`: the config shows the new count, the operator logs "No changes to InferenceEndpointConfig CR", **the Deployment keeps 1 replica**. The scale subresource exists but is not reconciled (fix 38) |
| Direct scale of the operator's Deployment | `kubectl scale deploy vllm-hp --replicas=0`: not reverted in the 12 minutes before the controller scaled it up; the SageMaker endpoint stays `InService` and answers **424** `Received server error (503) from primary` (fix 39) |
| Observation | the controller observed `xr-hp-eks` through its access entry and the sample's RBAC (`eks_access grant` added the cluster), published the HyperPod target with its URL and auth, `validate --only eks` clean |
| Pre-warm → spill | 4 req/s of 256-token requests from 08:25:43: utilization 0.75 at 08:27:20 → HUNTING, the Deployment scaled to 1 and the config's replica count recorded; pod Ready about a minute later (node warm, image cached); SPILLING at 08:28:58 (**1 min 40 s from hunt to serving**), `serving` both Regions |
| Traffic through the SageMaker endpoint | `AWS/SageMaker Invocations` 144–153 per minute on `xr-r19-vllm-hp`; over the 15-minute run the router served 2,775 requests (1,581 home, **1,194 HyperPod**), 1,212 of them on the retry; the HyperPod model's own sheds came back as 424 and were retried at home (`region=eu-north-1 retryable error ModelError, retrying in eu-west-1`); circuits closed throughout |
| Drain → release | load off 08:40:40; weights 0.1 → 0 at 08:41:59; DRAINING 08:47:13; CLOSED 08:49:18 with the operator's Deployment at 0 and the config's `spec.replicas` recorded as 0 |
| Streaming | the one streamed request of the run landed on eu-north-1 and came back whole (258 SSE events in one body): the SageMaker `/invocations` path buffers; true streaming through a HyperPod Region needs its ALB (internal) or the Inference Gateway |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 38 | The controller pre-warmed a HyperPod model by patching the config's scale subresource only, assuming the operator reconciles it and would undo a direct Deployment scale | Nothing happened: the config said 1, the Deployment stayed at 0, the hunt timed out | The Deployment is scaled directly (the operator leaves it alone) and the config's scale subresource is patched as well, so the recorded intent matches and an operator that does reconcile replicas agrees | `test_hyperpod_scales_the_deployment_and_records_it_on_the_inference_config` |
| 39 | A SageMaker-runtime 424 (the runtime wrapping the model's error) was a 4xx to the HTTP transport: `ValidationError`, not retried, neutral | A shed from the HyperPod model was returned to the caller as a client error | 424 → `ModelError` with the model's status parsed from the message (`server error (503)`), 500 when absent; a 503 behind it is a shed, retried elsewhere, neutral; in all three routers | `test_424_carries_the_models_status`, TS and Java classification tests |

What the round says about the design. A HyperPod cluster is an EKS cluster with an operator in the
way: the controller's observation, pre-warm and release work unchanged once they act on the operator's
Deployment, and the SageMaker endpoint the operator registers gives every caller an IAM-authenticated
URL without Lattice or an ALB of one's own. What HyperPod does not change is the capacity problem:
scaling from 0 waited on nothing here because the ml.g5.xlarge node was already part of the instance
group (HyperPod bills for it at 0 replicas too); a standby that costs nothing while idle needs the
instance group at 0 and HyperPod's own node provisioning, which this round did not exercise (one GPU
node of quota). Round 19 ran about 2 hours of ml.g5.xlarge + ml.c5.2xlarge HyperPod time plus
the round 18 home.

## Round 20: three HyperPod clusters with the inference add-on (5 December)

Three HyperPod clusters from the official CloudFormation main stack with the inference **add-on**
(`v3.0.0-eksbuild.1`): `xr-hpw` in eu-west-1 (home), `xr-hp` in eu-north-1 and `xr-hpe` in us-east-1
(standbys), each with one ml.g5.xlarge and three ml.c5.2xlarge, and the same vLLM
`InferenceEndpointConfig` on each. The controller's config: `kind = "eks"`, `hyperpod = true`, the
standbys at `min = 0`, the saturation signal from the CloudWatch Observability add-on scraping vLLM (as
in rounds 17–19). Load: 6 requests/s of 256-token requests to the home.

| Check | Result |
|---|---|
| Setup | the add-on path of the stack creates the OIDC provider, service accounts and roles that the Helm path missed in round 19; the gateway's endpoint-picker pods want 4 vCPU and 8 GiB per replica by default and filled the 14-pod nodes (`podDefaults.resources` and `schedulers[].replicas` on the gateway config brought it down); a HyperPod cluster asked for a GPU node it could not get in eu-north-1a/b (`We currently do not have sufficient capacity to launch new ml.g5.xlarge instances`, 8 attempts over 30 min, visible only in `ListClusterEvents`; the stack reported CREATE_COMPLETE with the group at 0 of 1) |
| Controller pre-warms | utilization 0.94 at 19:40:30 → HUNTING → the eu-north-1 operator Deployment scaled to 1, pod Ready at 19:42:30 |
| Drain and release | load off 20:17:48; DRAINING 20:21, CLOSED 20:23:44 with the eu-north-1 Deployment back at 0 |

No code changes. Round 20 ran about 5 hours of three HyperPod clusters (ml.g5.xlarge + 3× ml.c5.2xlarge
each).

## Round 22: a HyperPod instance group scaled 0/1 by the controller, the dashboard on EKS data (6 December)

What rounds 17–21 had not covered: HyperPod **node** scaling (round 19's standby kept its GPU node at 0
replicas, billed), HyperPod capacity failures fed to the controller, and the dashboard on `kind = "eks"`
Regions (not opened). Topology: EKS Auto Mode home `ai-eun1` in eu-north-1 (vLLM Qwen2.5-1.5B on one
g6.xlarge, public ALB, `max-num-seqs 4`, queue 4), HyperPod standby `xr-hp22` in eu-west-1 (official
stack with the inference add-on, no gateway; `system` 3× ml.c5.2xlarge, `gpu` 1× ml.g5.xlarge whose
**target count the controller owns**: new config keys `hyperpod_cluster` and `hyperpod_instance_group`),
the model's SageMaker endpoint as the standby URL. Controller in us-east-1 with the dashboard
(`-c dashboard=true`). `per_copy_capacity 4`, pre-warm 0.7, spill 0.9, close 0.5, drain 2 min.

| Check | Result |
|---|---|
| Standby build | `UpdateCluster` gpu 0 → 1: node InService in **3 min**; `InferenceEndpointConfig` to `DeploymentComplete` + SageMaker endpoint `InService` 7.5 min later (image pull); Deployment scaled to 0 and the group back to 0: **6 min** for HyperPod to retire the node (CurrentCount 1 while TargetCount 0) |
| Pre-warm raises the node (cycle 1) | 6 req/s: utilization 1.0 at 00:27 → HUNTING → `SetMinCapacity` → **`UpdateCluster` denied** (`AccessDeniedException`) with `sagemaker:DescribeCluster`/`UpdateCluster`/`iam:PassRole` granted; `ListClusterEvents` denied too (not granted). The pod stayed Pending with no node to come. Bisected with a throwaway role: an `UpdateCluster` that **changes** a count also needs `sagemaker:BatchAddClusterNodes` (up) / `BatchDeleteClusterNodes` (down); an unchanged `UpdateCluster` passes without them, and `iam:simulate-principal-policy` says "allowed" for all of them. With `BatchAddClusterNodes`, 0 → 2 hit the account quota ("ml.g5.xlarge for cluster usage is 1 Instance") (fix 40) |
| Pre-warm raises the node (cycle 2, clean) | group 0/0, 5 req/s from 01:02:45: 01:04:12 `SetMinCapacity` + `ScaleInstanceGroup gpu 0 → 1`; node InService 01:07:40 (3.5 min); pod `ContainerCreating` → 2/3 at 01:10:59 (image, 3 min) → 3/3 at 01:13:15 (vLLM load, 2.5 min); endpoint serving 01:13:30; **SPILLING 01:13:43: 9.5 min from the pre-warm decision to overflow serving**, weights 0.9/0.1 → 0.63/0.37, utilization 1.44 |
| Spill traffic | 25 min at 5 req/s: 3,149 served (1,655 home, **1,494 HyperPod**), 3,516 home sheds (503, retried), 835 HyperPod sheds (the endpoint's 424 wrapping vLLM's 503, retried at home); 0 errors to the caller otherwise |
| Release lowers the node | load off 01:28; DRAINING 01:30:37; 01:33:12 `SetMinCapacity 0` + 01:33:14 `ScaleInstanceGroup gpu → 0`; CLOSED 01:33:54; CurrentCount 0 at 01:39 (6 min retire) |
| Home down | home Deployment scaled to 0 at 01:39:24 with no load: `down_minutes 2` → 01:42:10 pre-warm + `ScaleInstanceGroup 0 → 1`; SPILLING "home down, eu-west-1 serving" at 01:53, weights 0/1.0: **14.5 min from the home falling to the standby carrying everything** (2 detect + 3.5 node + 8 image/vLLM/endpoint); 300/300 requests served by eu-west-1 meanwhile; home back 01:57:50 → "home back" 01:58:29 → DRAINING 02:00 → release 02:02 → CLOSED 02:05 |
| Dashboard, first look | both EKS Regions **"cannot be observed"**: the dashboard's API role had no `eks:DescribeCluster` and no access entry (fix 41); once granted: Regions tab `serving 1/1`, `g6.xlarge` / `ml.g5.xlarge`, concurrency 4.0 / 3.5, capacity 4; the standby the controller had just scaled flagged **"not managed by the controller"** (the ownership mark only means something for on-demand endpoints, fix 42); Configuration said "endpoint not found" for the EKS instance types (there is no endpoint config to read; fix 42); the alert read "is cannot be observed" (fix 42); the HyperPod group change was absent from Decisions (fix 42, logged as an action line) and its failure was a bare warning (fix 43) |
| Dashboard, checked by eye | Overview: the new **Model queue (vLLM running + waiting)** chart for both clusters (home pinned at its 4+queue ≈ 16 running, HyperPod ≈ 14), latency seen by callers p90 3.7 s / 2.2 s, running copies stacked 1 + 1, overflow share 50%; Regions as above; Decisions with `ScaleInstanceGroup(cluster='xr-hp22', group='gpu', count=0)` next to `SetMinCapacity` |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 40 | The controller role had `sagemaker:UpdateCluster` but not `BatchAddClusterNodes`/`BatchDeleteClusterNodes`, which an `UpdateCluster` that changes an instance count is also authorized as; `ListClusterEvents`/`DescribeClusterEvent` were not granted at all | The pre-warm's `UpdateCluster` was denied, the pod stayed Pending for good, and HyperPod capacity failures were invisible | Both Batch actions and the event reads in `ScaleHyperPodInstanceGroups` | `HyperPodInstanceGroupPolicy` |
| 41 | The dashboard's API role read only SageMaker: no `eks:DescribeCluster`, no HyperPod reads, no access entry | Every EKS Region "cannot be observed" on the page | `ReadEksClusters`, `ReadHyperPodClusters` (DescribeCluster and events, no UpdateCluster), `AssumeEksClusterRoles`; output `DashboardApiRoleArn`; `eks_access grant --readonly` for it, documented | `test_dashboard_reads_eks_and_hyperpod_clusters` |
| 42 | UI: the ownership flag applied to every endpoint; the EKS instance-type cell said "endpoint not found"; the alert's grammar; the HyperPod group change not a Decisions line | Misleading page for EKS and HyperPod Regions | Flag for on-demand only ("not created by the controller: left alone"); "see the Regions tab" / From "cluster nodes"; the alert as a sentence; `ScaleInstanceGroup(...)` logged in the action-line shape | `test_ownership_flag_only_for_on_demand_endpoints`, `test_decisions_from_controller_log_lines` |
| 43 | A failed instance-group change was a plain warning | Nothing on the page said why a pre-warmed HyperPod pod had no node (cycle 1 above) | Logged as `action failed: ScaleInstanceGroup(...)`, which the Decisions tab lists | `test_unknown_group_or_api_error_is_logged_not_raised` |

## Round 23: growth, home-down and latency on EKS; the capabilities table (6 December)

Same clusters. Growth needs an on-demand endpoint, so the roles were swapped: the HyperPod model as
the home (`min = 1`, its group held at 1 by hand), an on-demand `vllm-od` Deployment on `ai-eun1`
from the sample's blueprint, `max_replicas = 2`, 6 req/s.

| Check | Result |
|---|---|
| Hunt refused | home saturated (utilization 0.94–1.0) but **"stalled, no candidates"**: `observe(eu-north-1)` crashed with `'str' object has no attribute 'get'`. The Kubernetes client's scanner-shaped bare `OpenerDirector` had no `HTTPErrorProcessor`, so the API's 404 **Status body came back as the object**; a missing on-demand Deployment was unreadable (fix 45). The same line had appeared in round 22's first ticks (a 403 before the access entries existed) and cleared itself |
| Create refused | the hunt opened: `CreateEndpoint` failed on `../sandbox/...yaml`: the manifest is bundled under its relative path and cannot leave the config directory (fix 46: rejected at parse time) |
| Create → serve | 02:33:11 `CreateEndpoint`, Karpenter node, pod Running 02:38, **SPILLING 02:39:13 (6 min)**, the same as round 18's 6 min 10 s |
| Growth | 02:40:56 `SetInstanceCount 2` ("demand above overflow capacity", utilization 1.81); a fourth node; the second replica Running about 02:48; served **170 → 262 per minute** (HyperPod 105 + eu-north-1 161), weights **0.65 / 0.35** by capacity (2 copies against 1), utilization 2.56 at 6 req/s. Without fix 44 the controller **does not grow an EKS Deployment**: the growth check read `blueprint.max_instances` (SageMaker) and an EKS workload has no `[workloads.blueprint]` |
| Growth misjudged | the dashboard showed "Last growth failure: ended below target" and "Growth blocked until 03:06" although the replica came up and served: EKS has no `Updating` state, so 30 s after the request the growth was judged over with 1 of 2 (fix 48: for EKS a growth ends only when `desired <= current`) |
| Release | load off 02:54:56; DRAINING 02:58:24; `DeleteEndpoint` 03:00:56; CLOSED 03:01:09 (Deployment and Service gone; Auto Mode consolidated the nodes) |
| Latency matrix | from the eu-west-1 host to the eu-north-1 ALB, N = 600 per path, concurrency 2, 8-token completion: **direct** (urllib, new TLS per request) p50 258 / p90 264 / p99 268 ms; **this sample's router** p50 277 / 285 / 291 ms; **one persistent TLS connection** p50 162 / 165 / 173 ms. The router's 20 ms over direct was its own new connection per request plus the route read; the TLS handshake Dublin → Stockholm (~95 ms) dominated both. After fix 47 (one connection per thread): **router p50 163 ms** against direct 260 and keep-alive 149 on a rerun of 300 |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 44 | Growth and shrink read `w.blueprint` (SageMaker) only | An EKS-only workload did not grow its on-demand Deployment past 1 replica, against what docs/eks.md said | `_grow_limit`: `eks_blueprint.max_replicas` for EKS, `blueprint.max_instances` for SageMaker (0 when autoscaled); the instance cap counts the same way | `test_eks_on_demand_deployment_grows_to_max_replicas` |
| 45 | The Kubernetes client's restricted opener lacked urllib's error processor, so 4xx/5xx responses were returned as objects | A missing on-demand Deployment crashed observation ("no candidates"); a 403 read the same way | `HTTPErrorProcessor` + `HTTPDefaultErrorHandler` in `_build_opener`, and a Status-body guard | `test_status_failure_body_is_an_error_not_an_object`, `test_real_opener_has_the_error_handlers` |
| 46 | An `eks_blueprint.manifest` path with `..` (or absolute, from a file) parsed fine but was missing from the controller bundle | `CreateEndpoint` failed at run time with `FileNotFoundError` | Rejected by the config parser with the reason | in `test_manifest_path_relative_to_config` |
| 47 | The EKS transport opened a TLS connection per request | ~95 ms per cross-Region request on this path; the router read 20 ms slower than a direct call | One kept connection per thread; a server `Connection: close` is followed, a dropped kept connection retried once, a stream owns its connection | `KeepAlive` (two tests on a real TLS server) |
| 48 | A growth was judged over 30 s after the request when the endpoint was in service and not `Updating` with fewer copies than the target: the SageMaker rule applied to EKS, which has no `Updating` | A second replica that takes minutes (node, image) was written off as "ended below target" and growth blocked for `hunt_timeout_minutes` | For EKS the growth ends only when `desired <= current` | `test_eks_on_demand_deployment_grows_to_max_replicas` (desired 2, ready 1 for six polls) |

Rounds 22–23 ran about 3.5 hours of one HyperPod cluster (ml.g5.xlarge up to 1 + 3× ml.c5.2xlarge) and
one EKS Auto Mode cluster (1–4 g6.xlarge), the controller and the dashboard.

### Capabilities and limitations: SageMaker endpoints, EKS, HyperPod

Measured in this report (rounds 1–23). Times are from the controller's decision to the Region
serving, with the image or model already in a registry or bucket in the Region.

| | SageMaker endpoint | EKS (Auto Mode, Karpenter) | SageMaker HyperPod (EKS orchestrator) |
|---|---|---|---|
| Standby that costs nothing idle | inference component at 0 copies on a kept instance is **billed**; an on-demand endpoint is free | Deployment at 0 replicas, Karpenter removes the node: **free** | instance group at **0** (round 22): free; at 1 with 0 replicas (round 19): billed |
| Pre-warm from the free state | cold IC wake 9.7–20 min (rounds 1, 12); create 7–10 min | **6 min** (35 s node, ~4 min image pull, ~1.5 min model) (rounds 18, 23) | **9.5 min** (3.5 min node, 3 min image, 2.5 min vLLM + endpoint) (round 22) |
| Pre-warm with the node kept | n/a | ~1.5 min (image cached) (round 17) | **1 min 40 s** (round 19) |
| Growth of an overflow | +1 instance: 8–10 min; capacity failure after ~31 min without a timeout (round 4) | +1 replica: **~7 min** (node + pull) (round 23, fix 44) | only via the instance group's target (one group, one type); not exercised beyond 1 |
| Capacity failure signal | `FailureReason` with `InsufficientInstanceCapacity` on the endpoint (rounds 4, 7) | Karpenter `InsufficientCapacityError` events on pods and NodeClaims within 7–10 s (round 18) | cluster **Error events** only (`ListClusterEvents`), after 8 attempts over 30 min in round 20; read by the controller since round 22 |
| Release | delete endpoint / IC to 0: minutes | Deployment to 0, node consolidated: ~1 min | Deployment to 0 then group to 0: **6 min** to retire the node |
| Routing to the Region | `InvokeEndpoint` SigV4 (this sample's routers, or the SageMaker Inference Router) | the caller's URL: ALB, VPC Lattice with IAM (+ fix 36), mTLS; this sample's router | the operator's SageMaker endpoint (SigV4, buffers streaming), the cluster's ALB, or the Global Inference Gateway |
| Saturation signal | `ConcurrentRequestsPerCopy` / `PerModel` | vLLM gauges through the CloudWatch Observability add-on (Metrics Insights) | the same add-on on the HyperPod EKS cluster |
| Home down | detected by status (rounds 2, 16) | **14.5 min** to a standby carrying everything from a HyperPod group at 0 (round 22); ~8 min with an EKS standby at 0 (2 detect + 6) | as the standby in round 22 |
| Dashboard | ModelLatency, instance types from the endpoint config | **Model queue** chart (running + waiting), instance type from the node label (round 22) | the same, plus `ScaleInstanceGroup` decisions |
| Known gaps | none specific | the Kubernetes API endpoint must be reachable by the controller (public with CIDRs, or the controller VPC) | the Inference operator ignores a later `spec.replicas` (fixes 38, 39; issues filed); 14 pods per node; `UpdateCluster` needs the Batch* grants (fix 40); one group per standby type |

What it adds up to: the controller's decisions are the same on all three (observe, pre-warm, spill,
grow, drain, release) and the differences are in two places, the **time to the first served request
from the free state** (6 min EKS, 9.5 min HyperPod, 10–20 min SageMaker cold wake, 7–10 min SageMaker
create) and **where the capacity failure shows up**. The router's path to a Region is a URL and a
signing rule on EKS and HyperPod, a SageMaker call otherwise, with the same retry and circuit rules;
after fix 47 it adds about 14 ms over a client that keeps its own connection open.

## Round 24: Spot and reserved capacity on EKS and HyperPod (6 December)

Three capacity kinds, one controller. New config: `spot_fraction` (a share of a Region's copies on
Spot: a twin Deployment pinned to Spot nodes on EKS, a second instance group with
`CapacityRequirements: Spot` on HyperPod), `spot_fallback_minutes` (Spot copies still Pending move to
On-Demand), `capacity_reservation` (EKS: the ODCR the cluster's NodeClass selects), and
`ml_reservation_arn` for a SageMaker on-demand endpoint (a SageMaker Capacity Reservation's or training
plan's ML reservation; the customer's reservation is of that kind, which the sandbox cannot create, so
that path is unit-tested only). Topology: EKS Auto Mode `ai-eun1` in eu-north-1 with a NodePool that
allows `reserved, on-demand, spot` over g5/g6/g6e/g7e, a NodeClass `gpu-reserved` selecting an EC2
ODCR, and HyperPod `xr-hp24` in eu-west-1 with groups `gpu-od` (On-Demand) and `gpu-spot` (Spot), both
at 0, continuous provisioning. Saturday morning, chosen for capacity.

| Check | Result |
|---|---|
| Reserving GPU capacity | `CreateCapacityReservation` for 1× g6e.xlarge, g6.xlarge, g6e.2xlarge, g6.2xlarge: **`InsufficientInstanceCapacity` in both cluster AZs** (a reservation cannot be bought when the pool is short); g7e.2xlarge `Unsupported`/ICE; **g5.xlarge in eu-north-1b: created** (`targeted`, 4 h) |
| Reserved first | NodeClass `gpu-reserved` Ready in 20 s (`CapacityReservationsReady`); the home vLLM's first NodeClaim: **g5.xlarge `capacity-type: reserved`** in the ODCR's AZ, 11 s after the pod; node labelled `eks.amazonaws.com/capacity-reservation-id` |
| Spot availability | a Spot-pinned Deployment and a direct `run-instances` with Spot market options: g5/g6/g6e xlarge **`InsufficientInstanceCapacity` in eu-north-1a and 1b** for Spot; g4dn.xlarge Spot available. Not a Karpenter or NodeClass matter (a `gpu-spot` NodePool on the default NodeClass failed the same way) |
| Phase A: On-Demand copy on Spot | HyperPod home saturated → `CreateEndpoint vllm-od` → the first copy, meant as On-Demand, landed on a **Spot g4dn.xlarge**: Karpenter gives a pod the cheapest capacity the NodePool allows. Fix 49: with `spot_fraction`, the configured Deployment is pinned to `reserved, on-demand`. Recreated: **on-demand g5.xlarge** (the reservation was in use) |
| Phase A: growth and the Spot twin | `SetInstanceCount 2` → `applied llm/vllm-od-spot on Spot (1 replicas)`; with g4dn allowed the twin got a Spot g4dn.xlarge in seconds (image 3 min 44 s); with g4dn removed the twin stayed Pending with Karpenter `InsufficientCapacityError` twice, and at 4 minutes: **`SpotFallback(spot=1->0, on_demand=1->2, reason='1 Spot copy pending for 4 min')`**, an on-demand g5.2xlarge launched in 30 s |
| Phase A: a NodePool edit | removing g4dn from the NodePool marked both running g4dn nodes **Drifted**; Karpenter evicted the only overflow pod ("Evicted pod: Drifted"), the controller read 0 ready as **lost**, closed the spill and deleted the Deployment (then the empty replacement node was consolidated). Fixes 50 and 51: not serving but `creating` is a replacement in progress, not lost; the GPU NodePool carries a disruption budget of 0 nodes for `Drifted` |
| Phase A totals | 40 min at 6 req/s: 5,589 served (4,182 HyperPod home, 1,407 EKS overflow), 6,972 home sheds and 1,835 overflow sheds retried, 4 × 500; CLOSED with both Deployments deleted |
| Phase B: HyperPod Spot group | EKS home on the reserved node; standby `spot_fraction 1.0`. Pre-warm: `ScaleInstanceGroup(group='gpu-spot', count=1)` **accepted** although Service Quotas showed "ml.g5.xlarge for cluster spot instance usage" = 0 (not enforced at update time; the request for 2 was pending); the Spot node provisioned in **10 s**, InService 3 min 40 s later; `DescribeClusterNode` `CapacityType: Spot`; the model served; the Regions tab read `ml.g5.xlarge · 1 spot · Spot share 100%` next to the home's `g5.xlarge · 1 reserved` |
| Phase B: the 14-pod node again | the model pod stayed Pending on the fresh GPU node: helpers (KEDA, monitoring, CloudWatch controllers) filled its 14 pod slots (round 19's one-ENI limit), and the 3 system nodes were full too, so pinning the helpers to `system` left them Pending as well. `KubernetesConfig.Taints` on the GPU groups keeps new nodes clear, but the operator re-renders its Deployment on a scale (a toleration patched by hand is lost); the way out was a 4th system node |
| Phase B: Spot reclaim | HyperPod instances are not in the customer's EC2 (`InvalidInstanceID.NotFound`): a reclaim cannot be simulated with `TerminateInstances`. A `kubectl drain` of the Spot node stood in: pod evicted, the controller kept SPILLING while the replacement was `creating`, stepped the weight to 0.1 (the 10% came back as 424 and were retried at home), and closed the spill once the replacement had no node to go to (cordoned) |
| Phase B: release | `SetMinCapacity 0` then **`ScaleInstanceGroup` failed parameter validation**: a group that has had `KubernetesConfig` is described with `CurrentLabels/DesiredLabels/CurrentTaints/DesiredTaints`, which `UpdateCluster` rejects. Fix 52 folds them back to `Labels/Taints` |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 49 | With a Spot share, the configured Deployment's pods had no capacity-type requirement | Karpenter put the "On-Demand" copies on Spot (the cheapest allowed) | `create_on_demand` pins it to `reserved, on-demand`; the twin to `spot` | `test_scale_splits_and_creates_the_spot_twin_pinned_to_spot` |
| 50 | An overflow with 0 ready copies was "lost" | A drift eviction or a Spot reclaim with the replacement pulling its image closed the spill and deleted the Deployment | lost = not serving **and not creating**; a capacity failure clears `creating` | `test_overflow_with_copies_on_their_way_is_not_lost` |
| 51 | The GPU NodePool had no disruption budget | A NodePool edit (families, capacity types) replaced every running GPU node one by one | `budgets: [{nodes: "0", reasons: [Drifted]}, {nodes: "10%"}]` | manifest |
| 52 | `UpdateCluster` re-sent `KubernetesConfig` as described | Every scale of a HyperPod cluster whose group had labels or taints failed validation | `_group_spec` folds `Desired*` (or `Current*`) back to `Labels`/`Taints` | `test_described_kubernetes_config_is_folded_for_update` |

What the round says:

- **Reserved capacity is the only kind that was there when asked.** On a Saturday morning in Stockholm
  neither an ODCR nor a Spot instance of g6/g6e could be had; g5 could be reserved, and Spot g4dn
  came. EKS Auto Mode honoured the reservation first without the controller doing anything beyond
  the NodeClass. "Weekend, more capacity" did not hold for the G6 families.
- **A Spot share is a scheduling constraint, not a wish.** Without pinning both halves the cheapest
  capacity wins; with it, a Spot shortage is a Pending pod the fallback turns into On-Demand after
  `spot_fallback_minutes` (4 min here, 30 s to a node afterwards). On HyperPod the share is a node
  count per group and the Spot node came in 10 s; its quota showed 0 and was not what stopped anything.
- **HyperPod's 14-pod nodes bite harder with Spot groups**: every new GPU node starts empty and the
  cluster's helpers rush in. Taint the GPU groups (`KubernetesConfig.Taints`, now re-sent correctly)
  and give the operator's model pods the toleration in the `InferenceEndpointConfig`, not by patching
  the Deployment; size the system group for the helpers.
- Round 24 ran about 3 hours of one HyperPod cluster (ml.g5.xlarge On-Demand then Spot, 3–4×
  ml.c5.2xlarge), one EKS Auto Mode cluster (1–4 GPU nodes), a 4-hour g5.xlarge ODCR, the controller
  and the dashboard.

## Round 25: the Spot, reservation and HyperPod additions end to end (6 December)

Round 24 left a backlog, built the same afternoon: a GPU taint and toleration for HyperPod groups
(`eks_access prepare-hyperpod`, `k8s/hyperpod-model.yaml`, readiness checks in `validate`), a retry
back to Spot after a fallback (`spot_retry_minutes`), reservation usage on the Regions tab and as
metrics, flexible instance groups (`InstanceRequirements`) re-sent correctly and advised by `validate`,
Capacity Blocks and interruptible capacity in the docs, and the TypeScript and Java routers against a
HyperPod model. Round 25 ran all of it live. Topology: HyperPod `xr-hp25` in eu-west-1 (EKS
orchestration, 4 system nodes, group `gpu-od` of one ml.g5.xlarge created tainted by the stack, group
`gpu-flex` with `InstanceRequirements` ml.g5.xlarge then ml.g5.2xlarge at 0) and EKS Auto Mode
`ai-eun1` in eu-north-1 with the `gpu-reserved` NodeClass on a fresh 4-hour g5.xlarge ODCR (g6/g6e/g7e
reservations: `InsufficientInstanceCapacity` or `Unsupported` again, both AZs). Phase A: HyperPod
home, EKS on-demand overflow with `spot_fraction 0.5`, `spot_fallback_minutes 3`, `spot_retry_minutes 6`
and the reservation. Phase B: EKS home, HyperPod standby on `gpu-flex` scaled 0/1 by the controller.
Load: 6 req/s of 256-token chats through the Python router (one g5.xlarge copy serves about 105 a
minute, so the load is meant to exceed two copies).

| Check | Result |
|---|---|
| GPU taint on HyperPod groups | the CloudFormation main stack accepts `KubernetesConfig.Taints` in `InstanceGroupSettings`; the node came tainted and only daemonsets landed on it. **With the sample's own key (`xr.aws/gpu`) the node advertised no GPU**: HyperPod's NVIDIA device-plugin daemonset tolerates only `nvidia.com/gpu` and the node-health taint, so the model pod sat on `Insufficient nvidia.com/gpu`. Fix 53a: the taint key is `nvidia.com/gpu` (value `model`); GPU allocatable 1 within 45 s of re-tainting. The toleration in the `InferenceEndpointConfig` (`spec.kubernetes.tolerations`) reached the operator's Deployment unchanged |
| `prepare-hyperpod` | dry run then live on `gpu-flex` (not tainted, another `UpdateCluster` settling at the time): `taint nvidia.com/gpu=model:NoSchedule added (applies to nodes created from now on)`; `DescribeCluster` shows it as `DesiredTaints`; the node the controller later asked for came tainted, held 11 daemonset pods and the model (12 of 14 slots), helpers kept off |
| Reserved first, again | both on-demand creates of phase A (`CreateEndpoint` 15:04 and 15:59) landed the configured Deployment on the **reserved g5.xlarge** within a minute; the Regions tab read `g5.xlarge · 1 reserved · Spot share 50% · reservation 1 / 1 in use (full)` (amber), metrics `reservation_used 1 / reservation_total 1` every poll (item 3) |
| Spot share and fallback | `SetInstanceCount 2` → the Spot twin Pending (no Spot g5/g6/g6e/g7e in eu-north-1 that afternoon either) → **`SpotFallback(spot=1->0, on_demand=1->2, reason='1 Spot copy pending for 3 min')`** at 3 minutes, both loads. The second On-Demand copy took 5 minutes to get a node (on-demand g4dn.xlarge) and 4–7 more to pull the image |
| Spot retry, first version | 6 minutes after the fallback: `SpotRetry(spot=0->1, on_demand=2->1)`, then the twin Pending again, fallback at 3 minutes, retry 6 minutes later: **FB 15:16 → R 15:22 → FB 15:26 → R 15:32 → FB 15:36 → R 15:42 → FB 15:46**. Each retry lowered the On-Demand Deployment while its second copy was still loading; the ReplicaSet removes the unready pod first, so the Region did not reach two serving copies in 30 minutes (with both ready it would have removed a serving one). Fix 53b: the retry adds the Spot copy and keeps On-Demand; one On-Demand copy goes only once the Spot copy serves; a Pending probe is dropped by the fallback with On-Demand untouched |
| Spot retry, fixed, live | controller redeployed 15:56; load B: `SpotFallback` 16:11, **`SpotRetry(spot=0->1, on_demand=2 kept until it serves)` 16:17**, twin Pending, **`SpotFallback(spot=1->0, on_demand=2->2, reason='1 Spot copy pending for 3 min, retry dropped')` 16:21**; the loading On-Demand pod survived, `capacity_total` stayed 8 through the probe (the probe copy is not counted), the second copy served from 16:24 (246 a minute, both Regions) |
| Dashboard | Decisions tab lists `CreateEndpoint`, `SetInstanceCount`, `SpotFallback`, `SpotRetry` in order with their reasons; Regions tab the reservation line; phase B: `Instances the controller runs 1 of 6`, the standby row `vllm-hp · ml.g5.xlarge · 1 on-demand` read from the flexible group's node |
| Routers against the HyperPod home (item 6) | under load every router saw 424 from the saturated model (correct shedding class); with headroom: **Python 20/20 p50 535 ms, TypeScript 20/20 p50 550 ms, Java 20/20 p50 538 ms**, all through the SageMaker endpoint with SigV4, no retries; one stream each: 63–66 SSE events, 15–16 KB, first byte = last byte at ~535 ms (the `/invocations` path buffers, as in round 19). The plain SDK's `invoke_endpoint_with_response_stream` on the same model: 67 parts, first at 217 ms of 574 — the runtime does stream on its event-stream API; the routers do not use it yet |
| Flexible group scaled by the controller (item 4) | phase B, home at 0.75: `SetMinCapacity(eu-west-1, min=1)` then **`ScaleInstanceGroup(cluster='xr-hp25', group='gpu-flex', count=1)`** — the group described with `InstanceRequirements` and `Current/DesiredTaints` folded back and accepted; **ml.g5.xlarge node present in about 5 minutes**, model pod 3/3 at 11 minutes (image pull on the fresh node), spill at 12 minutes, 50/50 weights, 105 a minute from the standby |
| `validate` group advice (item 5) | with `gpu-flex`: `OK: no problems found`; with the config pointed at the single-type `gpu-od`: `WARNING ... instance group gpu-od has one instance type (ml.g5.xlarge); a flexible group (InstanceRequirements.InstanceTypes in priority order) would fall back to another type when that one is short`. HyperPod in eu-west-1 offers no g6/g6e (`UpdateCluster`: "requested instance types are not supported in this region"), so the flexible group was g5.xlarge → g5.2xlarge |
| Release | load off 17:17, spill CLOSED 17:21: `SetMinCapacity(eu-west-1, min=0, reason='spill closed')` then **`ScaleInstanceGroup(cluster='xr-hp25', group='gpu-flex', count=0)`**; the model Deployment at 0 at once, the node retired within minutes (`TargetCount 0`, `CurrentCount` 1 → 0) |
| Totals | load A (45 min): 8,223 served (4,716 HyperPod home, 3,507 EKS overflow), 5,403 home sheds and 2,574 overflow sheds retried; load B (28 min): 5,019 served (2,942 + 2,077), 3,567 + 1,493 sheds, one 502; load C (30 min): 3,677 served (1,738 EKS home on a g4dn.xlarge at about 58 a minute, 1,939 HyperPod standby), 5,282 home sheds and 1,840 standby sheds retried, one 502. Spill CLOSED and the on-demand Deployments deleted after every load |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 53a | The GPU taint used a key of the sample's own | HyperPod's NVIDIA device plugin did not tolerate it: the node advertised no GPU and the model pod did not schedule | taint key `nvidia.com/gpu` (value `model`); `prepare-hyperpod`, the readiness check and `k8s/hyperpod-model.yaml` agree | `test_prepare_taints_the_gpu_groups_once` |
| 53b | `SpotRetry` lowered On-Demand and raised Spot in one step | The ReplicaSet removed the On-Demand copy still loading (or a serving one); with Spot still short the Region sat one copy below its count through every retry | two steps: add the Spot copy with On-Demand kept (`xr.aws/spot-retry-at` on the twin / cluster tag), release one On-Demand copy once it serves; the fallback drops a Pending probe with On-Demand untouched; `observe` does not count the probe; a `SetInstanceCount` clears it; `sagemaker:DeleteTags` in IAM | `test_spot_retry_adds_a_spot_copy_then_releases_on_demand`, `test_hyperpod_spot_retry` |

What the round says:

- **Taints on HyperPod must be the ones its daemonsets expect.** The cluster's GPU plumbing (device
  plugin) tolerates `nvidia.com/gpu` and nothing else; a key of one's own keeps the helpers off and the
  GPU with them. Once the key was right, the stack-created node, the `prepare-hyperpod` tainted group
  and the controller-created node all came clean, and the 14-pod limit stopped mattering.
- **A probe must not cost capacity.** Round 24's retry read well in a unit test and churned in
  production conditions: a model that takes 8–10 minutes to come up cannot be swapped out on a 6-minute
  clock. Add first, release when the new copy serves. The same shape applies to the HyperPod groups.
- **Reserved capacity carried every phase.** The ODCR node served both overflow creates; Spot
  g5/g6/g6e/g7e was absent in eu-north-1 for the whole afternoon, so every Spot share ended On-Demand.
  A customer with a SageMaker Capacity Reservation is in the position the controller is designed for.
- **A flexible HyperPod group scales like a plain one** from the controller's side: one
  `UpdateCluster` with the described shape folded back, a node in 5 minutes, the model 6 more.
- Round 25 ran about 3 hours of one HyperPod cluster (ml.g5.xlarge, 4× ml.c5.2xlarge), one EKS Auto
  Mode cluster (1–4 GPU nodes), a 4-hour g5.xlarge ODCR, the controller and the dashboard.

## Round 26: error failover (6 December, evening)

Until this round neither layer moved traffic away from a Region that was up and wrong: the routers
retried only requests that had certainly not run and opened a circuit on consecutive failures; the
controller acted on capacity signals only. Two additions, built this evening and tested here on CPU
fault-injection endpoints (the round-15 `xr-fi` image, `ml.m5.large`, home `fi-euc1` in eu-central-1,
warm fallback `fi-eun1` in eu-north-1; 10 req/s through the Python router, the fault from t=120 s to
600 s of each 18-minute run):

- **Routers (Python, TypeScript, Java): outlier detection.** A sliding 60-second window of requests and
  failures per Region (5xx from the model, connection and read failures, answers slower than
  `outlier_slow_seconds` when set). A Region at or above a 20% failure rate, with 20 requests or more,
  *and* 15 points worse than the healthiest other Region it shares traffic with, keeps 5% of its weight; the
  rest goes to the other serving Regions. The share doubles back each clear window. An opened circuit
  hands over to the same mechanism. `retry_model_errors` (off by default) retries one 5xx elsewhere.
- **Controller: `[workloads.health]`.** The home is *unhealthy* when its error rate over `minutes` is
  at or above `error_rate` with `min_requests` or more, or its median latency is above
  `latency_seconds`; or, with `source = "router"`, when the routers report a `CircuitOpen`,
  `OutlierShift` or `OutlierActive` in the window. It triggers at once, opens a spill with the reason on
  the dashboard, and hands the overflow everything but `probe_share` (5%).

| Scenario | Routers | Controller |
|---|---|---|
| A. Home answers 500 to every request | circuit open within 5 s of the fault (3 consecutive failures), 100% to eu-north-1, one failed probe every 30 s: **21 errors in 4,800 requests** during the fault. Recovery: the probe closed the circuit 4 minutes after the fault was removed, because **SageMaker replaced the home's instance** after eight minutes of 5xx (`CurrentInstanceCount 0`, "a transient exception occurred while retrieving variant instances"; seen twice) | with `source = "sagemaker"`: **nothing**. The routers shielded the home so well that its `Invocations` fell under `min_requests` and it read as healthy. Fix 54: `source = "router"` counts the routers' verdicts. Re-run: SPILLING with reason `home unhealthy (routers opened the circuit 1x, ...)` **90 s after the fault**, weights 0.05 / 0.95; `home back` 3 minutes after the probe succeeded, DRAINING 2 minutes later |
| B. Home fails 35% of requests | the circuit opened 12 s in (32 errors in that burst), then **flapped**: probe succeeds, full weight back, three failures, open again, every 30 s with 3–9 errors per cycle. The outlier shift fired only 3.5 minutes in, once the window held 20 samples. 71 errors in 4,800. Fix 55: a circuit that opens sets the probe share, so the Region returns at 5% and grows. Re-run: the same 54-error opening burst (the breaker's three failures plus requests in flight), then **1–4 errors per 30 s** instead of bursts, no flapping; 71 errors in total by coincidence of the burst sizes. Recovery: full share back 5 minutes after the fault ended (one doubling per clear window) | SPILLING `home unhealthy` 90 s after the fault, 0.05 / 0.95; `home back` and the ramp (0.5) once the routers restored the share; DRAINING after `clean_windows` |
| C. Home answers in 5 s instead of 0.2 s, no errors | **outlier 12 s after the fault** ("20% failures in 60s": the slow answers counted), 5% to home, **p50 242 ms through the fault, 1 error in 4,800** (the circuit did not open: nothing failed) | unhealthy for 3 minutes on `OutlierShift`, then **flapped back**: the routers' 5% on top of the controller's 5% left the home 1–2 requests a minute, under `min_requests`, so the latency check (p50 5.04 s at the time) could not see it. Fix 56: routers publish `OutlierActive` on every request routed while a shift holds; the controller treats it as unhealthy. Re-run: unhealthy from 3 minutes after the fault until 7 minutes after it ended (the routers' doubling back takes 5), weights 0.05 / 0.95 throughout, `home back` once |
| D. Both Regions answer 500 | both circuits open within a second of each other, every request `NoRouteError` for the 5 minutes (3,002 of 3,002; nothing to move to, and the outlier rule found no gap, so no shift), one probe per Region every 30 s. Recovery: both circuits closed on the first probes after the fault, 19 errors in the next 30 s (requests in flight, the replaced instances), then clean. One defect: with **both** Regions back at the probe share, the shift moved each Region's remainder to the other and **inverted the controller's weights** (home 90% for a minute). Fix 57: traffic moves only to Regions not shifted themselves; with none, nothing moves | unhealthy on the home's `CircuitOpen` 90 s in, weights 0.05 / 0.95 toward a fallback that was failing too; the health block watches the home only, which is its job (the routers found no better Region and said so with `NoRouteError`) |

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 54 | `[workloads.health]` read the home's own invocation metrics | With the sample's routers in front, a home answering 500 received one probe every 30 s: too few invocations to judge, so the controller did not see the outage the routers were working around | `source = "router"` reads the routers' metrics in `namespace`, including their verdicts `CircuitOpen`, `OutlierShift`, `OutlierActive` | `test_latency_bound_and_router_source` |
| 55 | A closed circuit gave the Region its full weight back at once | A Region failing a third of the time re-tripped within seconds: 30-second cycles with a burst of errors at each close | an opened circuit sets the outlier probe share; the Region returns at 5% and doubles per clear window; a half-open circuit is exempt so the probe gets through | `test_an_opened_circuit_brings_the_region_back_at_the_probe_share` (and TS, Java) |
| 56 | The controller's probe share multiplied the routers' | 0.05 × 0.05 of the traffic reached the home: under `min_requests`, so the rate and latency checks read "healthy" and the controller flapped between 0.05 and 0.5 | routers publish `OutlierActive` while a shift holds; any count in the window keeps the home unhealthy | `test_latency_bound_and_router_source` |
| 57 | Traffic moved off an outlier went to every other Region, shifted or not | With both Regions back at the probe share after a double failure, each Region's remainder went to the other: the controller's 0.05 / 0.95 became 0.90 / 0.10 | only Regions not shifted themselves receive; with none, nothing moves | `test_every_region_shifted_moves_nothing` |

What the round says:

- **The two layers answer at different speeds and must agree on who judges.** The routers see every
  request and moved traffic within 5–12 seconds in each scenario; the controller works on minute-period
  metrics and followed 90 seconds to 3 minutes later, setting the shared weights that new processes
  pick up. Once the routers shield the home, the home's own metrics go quiet: the controller has to read
  the routers' verdicts, not the endpoint's counters.
- **A probe share is a budget, not an accident.** 5% of traffic to a Region answering 500 is 5% errors, and
  two layers each keeping 5% leave 0.25%: too little to measure. The routers keep the measurement (their
  window), the controller keeps the weights; each needs to know what the other is holding back.
- **Slowness is a failure the breaker cannot see.** Scenario C had no errors at all; only the window with
  `outlier_slow_seconds` and the controller's latency bound caught it, and the callers' p50 stayed at
  242 ms through a home that took 5 seconds.
- **SageMaker replaces an instance that answers 5xx for long enough.** Both hard-fail runs ended with
  the home at 0 instances for about 4 minutes after the fault was removed; the routers' probes reported
  `InternalFailure` from the runtime until the replacement served. A recovery test must allow for it.
- Round 26 ran about 2.5 hours of two `ml.m5.large` endpoints, the controller and the dashboard; the
  Kubernetes clusters of round 25 were not involved.

## Round 27: model weights from S3 on EKS (7 December)

`[workloads.eks_blueprint] model_s3`: the controller renders `{model}` as a local directory and adds an
init container that copies the S3 prefix into an `emptyDir` before vLLM starts; the serving stack's
`-c model_buckets` creates the read-only role and the EKS Pod Identity association for the
`model-reader` service account. Tested on a fresh EKS Auto Mode cluster in eu-north-1 with the sample's
own code path (`create_on_demand`, then `observe`, then `delete_on_demand`) and Qwen2.5-7B-Instruct
(15.2 GB bf16, 14 objects) from the Region's model bucket.

| Check | Result |
|---|---|
| IaC | `cdk deploy ... -c model_buckets=<bucket>`: role trusted by `pods.eks.amazonaws.com` with `GetObject` on the bucket's objects and `ListBucket` on the bucket, `PodIdentityAssociation` for `llm/model-reader`, in the same stack as the cluster; the service account comes with `manifests/00-cluster.yaml`. No credentials in the manifest or the image |
| Rendering | `--model /models`, `serviceAccountName model-reader`, init container `aws s3 sync s3://<bucket>-eu-north-1/qwen2.5-7b-instruct/ /models`, the volume and mounts added by the controller; the Spot twin renders the same once |
| Capacity | Monday 09:10 UTC in eu-north-1: `UnfulfillableCapacity` for the first fleet request, then `InsufficientInstanceCapacity` for g6e.2xlarge, g6.xlarge and g5.xlarge in eu-north-1b over 15 minutes; a **g5.xlarge** came at 09:33 once the NodePool was narrowed to g5 (a g4dn would have been picked first and its 16 GB T4 cannot hold the model). The blueprint's requests also had to fit an xlarge: `cpu: 4` does not schedule on a 4-vCPU node (fix 58: the reference asks 2 vCPU, 12 GiB) |
| Weights from S3 | aws-cli image pulled in 9 s; **15.2 GB synced in 84 s** (about 180 MB/s with the CLI's default 10 concurrent requests); the vLLM image then took 3 min 39 s and the safetensors loaded in 45 s; **1/1 Ready 7.5 minutes after the node** |
| Serving | `/v1/models` reports `root: /models`; a chat completion answered in 838 ms; the controller's `observe` read `desired 1 / current 1, managed, version_ok` |
| Release | `delete_on_demand` removed the Deployment and Service; the node was consolidated by Auto Mode |

What the round says:

- **The copy is not the cold-start cost.** 84 seconds for a 7B model against 3 min 39 s for the vLLM
  image: the image pull still dominates (round 18 said the same). Raising the CLI's `max_concurrent_requests`
  would shorten the copy further (round 29: it does not; a faster node volume and the CRT client do); the Run:ai streamer would remove it and needs its own image.
- **Weights stay in the account.** No Hugging Face token in the cluster, no egress for the model,
  and a bucket per Region keeps the copy inside the Region; the IAM is one role per cluster, scoped to
  the listed buckets.
- **Pick the GPU for the model, not the cheapest GPU.** Karpenter takes the cheapest instance the
  NodePool allows; a NodePool that lists g4dn for a 15 GB model will get a 16 GB GPU first. Families in
  the NodePool and requests in the blueprint are part of the model's configuration.
- Round 27 ran one EKS Auto Mode cluster for about an hour with one g5.xlarge for 15 minutes.

## Round 28: streams through SageMaker runtime URLs; TypeScript and Java routers under faults (7 December)

Two gaps left by rounds 25 and 26, closed on the CPU fault-injection endpoints (home `fi-euc1`, fallback
`fi-eun1`, `ml.m5.large`). First, a model addressed by its SageMaker runtime URL (how a HyperPod model
is reached) got its stream whole from `/invocations`; the routers now call the runtime's response-stream
API for a stream and decode its event-stream frames. Second, round 26 ran the error-failover scenarios
with the Python router only; here the TypeScript and Java routers ran them side by side, 10 req/s each,
from a static routing item, with the fault from t=60 s to 240 s.

| Check | Result |
|---|---|
| Stream through a runtime URL (`sigv4:sagemaker`), a 2-second stream of 6 chunks 400 ms apart | chunks arrived as produced in all three routers: Python first chunk at 165 ms, then every 400 ms to 2,163 ms; TypeScript 178 … 2,173 ms; Java 495 … 2,483 ms (JVM and TLS start included). Before the change the same stream arrived whole at the end (rounds 19, 25) |
| The same stream through the SDK path (endpoint name) | Python 284 … 2,277 ms, TypeScript 194 … 2,189 ms, Java 920 … 2,888 ms: the two paths now behave alike |
| Home answers 500 to every request | TypeScript and Java alike: circuit open 2 s after the fault, 4 errors in the opening, one failed probe every 30 s (9–10 errors in about 1,800 requests), circuit closed 2–3 s after the fault ended, home back at the probe share and doubling each minute |
| Home fails 35% of requests | TypeScript 14 errors in 1,796, Java 40 in 1,800 (its three consecutive failures came 8 s in, TypeScript's 1 s in). Both: circuit open, closed on a lucky probe, home back at the probe share instead of its full weight; no error after the fault |
| Home answers in 5 s instead of 0.2 s (`outlier_slow_seconds = 3`) | no errors in either; the outlier rule fired 17 s (TypeScript) and 22 s (Java) after the fault; callers' p50 was 5 s for the first 10–20 s, then 240–280 ms for the rest of the fault |

What the round says:

- **The three routers are the same router.** Circuit, handover to the probe share, outlier rule and
  recovery behaved alike in TypeScript and Java, as in Python in round 26.
- **A 60-second window is slow to see a partial failure that follows a healthy minute**: the healthy
  requests still in the window dilute the rate, so the outlier rule alone needs about 35 seconds to read
  a 35% failure rate as 20%, and 17–22 seconds for a home that turned slow. The circuit covers the first
  seconds when failures come in a row. Evaluating the last 10–15 seconds as well would shorten it; that
  is a threshold decision, not made here.
- **No SageMaker instance replacement** at 3 minutes of 100% 5xx (round 26 saw one after 8 minutes).
- Round 28 ran two `ml.m5.large` endpoints for 35 minutes; no controller stack (the routers' behaviour does
  not depend on it).

## Round 29: copy and pull speed on EKS, Spot fallback on GPU, losing a Spot node (8 December)

Round 27 left two questions: what limits the copy of the weights from S3, and what a cold node costs
in image pull. Round 25 left a third: the controller's Spot handling had not yet met a real loss of a
Spot node. One EKS Auto Mode cluster in eu-north-1 (`ai-eun1`, the serving stack with `model_buckets`),
the 15.2 GB of round 27 (Qwen2.5-7B bf16, 14 objects) in a bucket of the same Region, `m5.2xlarge` nodes
for the copy and pull measurements, `aws-cli` 2.33.1.

| Check | Result |
|---|---|
| Copy, default node volume | **86 s** (169 MB/s), the 84 s of round 27 on a g5.xlarge again; with `max_concurrent_requests 32`: 86 s. Concurrency is not the limit |
| Copy, NodeClass `ephemeralStorage` `iops: 16000`, `throughput: 1000` | **48 s** (317 MB/s); with concurrency 32: 51 s. The volume was the limit; now the CLI's default transfer client is |
| Copy into memory (`emptyDir.medium: Memory`) | 47 s with the default client: its ceiling; **14 s** (1.09 GB/s) with the CRT client (`s3.preferred_transfer_client crt`) |
| Copy, faster volume + CRT client | **20 s** (760 MB/s); 21 s with `iops: 4000`, `throughput: 1000` (the cheaper setting); on the default volume the CRT client gave 99 s, no gain |
| The init container as the controller renders it (CRT first) | 21 s on the faster volume, 14,537 MB, pod started. With no S3 permission the CRT client exits 255 and prints an empty line; the second run with the default client prints `fatal error: Unable to locate credentials` and the pod shows `Init:Error` (**fix 59**) |
| Image pull, `vllm/vllm-openai:v0.34.0` (10.0 GB compressed) | **4 min 13 s** on the default volume, **2 min 38 s** with 16,000 IOPS / 1,000 MB/s, 2 min 48 s with 4,000 IOPS / 1,000 MB/s |
| Spot on GPU (`spot_fraction 0.5`, 2 copies, NodePool `on-demand, spot` over g4dn and g5) | no Spot GPU in the Region for 25 minutes. `SpotFallback` 4 minutes after the twin went Pending (Spot 1→0, On-Demand 1→2), `SpotRetry` 6 minutes later, dropped after 3 minutes Pending, and the same again 6 minutes after that, the two On-Demand copies kept each time: both served through every retry (fix 53b, seen a second time) |
| A real Spot interruption through AWS FIS (`aws:ec2:send-spot-instance-interruptions`) | **not possible on Auto Mode nodes**: `ec2:SendSpotInstanceInterruptions` is refused "with an explicit deny in a resource-based policy" whatever the experiment role allows. Auto Mode nodes are EC2 managed instances that only EKS may act on |
| Losing the Spot node instead (deleting its NodeClaim, which is what Karpenter does on the 2-minute notice), CPU stand-in: one On-Demand copy, its twin on a Spot `c5a.large` | replacement NodeClaim on Spot created at once, node registered **21 s** later, pod Running **29 s** after the loss. The controller read `desired 2, current 1, creating` at the next cycle and `current 2` at the one after: no `lost`, no `SpotFallback`, nothing to do. The On-Demand copy served throughout |

What the round says:

- **The node's volume is the cold-start lever on EKS, for the image and for the weights.** The Auto Mode
  default volume writes about 170 MB/s. A NodeClass with `ephemeralStorage` at 1,000 MB/s took the image
  pull from 4 min 13 s to 2 min 38 s (2 min 48 s with 4,000 IOPS) and, with the CRT client, the 15 GB copy from 86 s to 20 s: about
  2 min 30 s less per cold node for a 7B model, for roughly 5 cents per node-hour at gp3 list prices
  (875 MB/s and 1,000 IOPS above the free baseline). The bundled `default` NodeClass cannot be edited;
  `manifests/gpu-nodeclass.yaml` now carries the block. An instance's own EBS bandwidth caps the gain
  (these numbers are from `m5.2xlarge`; no On-Demand GPU was to be had for a run on a GPU node at the
  end of the round).
- **Round 27's guess was wrong**: raising `max_concurrent_requests` does nothing. The order of the limits
  is the volume, then the transfer client.
- **A lost Spot node is the cluster's business when Spot is available**: Auto Mode replaced it in
  seconds and the controller only watched. The fallback to On-Demand is for the other case, Spot short
  for longer than `spot_fallback_minutes`, which the GPU part of the round showed again.
- **FIS cannot rehearse a Spot interruption on Auto Mode.** Deleting the NodeClaim gives the same
  drain-and-replace path; the 2-minute notice itself can only be had from EC2.
- Round 29 ran one EKS Auto Mode cluster for about an hour: two `g4dn.xlarge` for 25 minutes, up to three
  `m5.2xlarge` and two small CPU nodes.

## Round 30: a cold GPU node on EKS, phase by phase (8 December, evening)

Round 29 measured the copy and the image pull on CPU nodes, because no GPU was free. This round ran
on GPU nodes in us-west-2 (`ai-usw2`, the serving stack with `model_buckets`), with the 15.2 GB of
Qwen2.5-7B bf16 in the Region's bucket and `vllm/vllm-openai:v0.34.0`. Each variant was one cold
Deployment created by the controller's own `create_on_demand`, on a NodePool of its own so that every
pod got a new node. `g6.xlarge`, then `g6e`, `g6` and `g5` up to 4xlarge were out of capacity in the
Region's two Availability Zones; every variant ran on `g7.2xlarge` (RTX PRO 4500 Blackwell, 32 GB).

| Variant | Node Ready | Image pull | Weights | vLLM engine start | Pod Ready |
|---|---|---|---|---|---|
| v1, v2: Docker Hub image, `model_s3` copy (default and fast NodeClass) | 111–114 s (waited for capacity) | 66–69 s | copy 20–22 s, load 11 s | 147–148 s | 397–404 s |
| v3, v4: private ECR copy of the image, Run:ai streamer | 44–53 s | 57 s | streamed in 7.5–8.5 s | 146–147 s | 283–307 s |
| v5: as v3, FlashInfer autotuning off | 39 s | 57 s | 7.8 s | 147 s | 281 s |
| v6: as v5, `--enforce-eager` | 40 s | 58 s | 8.3 s | 76 s | 212 s, **but the first two requests took 73 s** |
| v8: as v5, compile cache restored from S3 (20 MB) | 47 s | 57 s | 7.5 s | **4 s** | **145 s** |

| Check | Result |
|---|---|
| Where container storage lives on the GPU nodes | `/var/lib/containerd`, `/var/lib/kubelet` (every `emptyDir`) and `/var/lib/soci-snapshotter` on the NVMe **instance store** (440 GB on g7.2xlarge), with the default NodeClass and with one setting `ephemeralStorage` to 1,000 MB/s. The EBS volume is not used for images or weights. Round 29's advice (a faster EBS volume for the GPU NodeClass) does not apply to GPU instances, which all have instance store (**fix 60**: the advice and the `ephemeralStorage` block in `gpu-nodeclass.yaml` removed) |
| The image from ECR instead of Docker Hub | 57 s against 66–69 s for the same 10 GB image (`crane copy` into a private repository in the Region took 74 s) |
| The Run:ai streamer in the stock image | `model = "s3://…"` with `--load-format runai_streamer` worked with `vllm/vllm-openai:v0.34.0` as is, through the same Pod Identity role; the docs said it needed the `vllm[runai]` extra (corrected) |
| What the 147 s of engine start are | 10 s `torch.compile`, 63 s CUDA graph capture (one graph size alone took 62 s), the rest kernel warm-up: the GPU kernels are compiled on first use on a fresh node. Turning FlashInfer autotuning off changed nothing |
| The compile cache | after a pod had started, `/root/.nv` (the CUDA compute cache, 69 MB) and `/root/.cache/vllm` (36 MB) were archived (20 MB) to the model bucket. A new pod on a new node restored them with an init container: `torch.compile` 0.14 s instead of 10 s, graph capture 1 s instead of 63 s, engine start 4 s instead of 147 s. Restoring only the vLLM cache (v7) saved the 10 s of `torch.compile` and nothing else: the CUDA cache is the one that counts |
| Throughput with the cache, and in eager mode | 51 tokens/s for one stream, 393–394 for eight concurrent, with and without the cache. Eager mode served eight streams at 390 tokens/s once warm, but its first two requests took 73 s: it moves the compilation to the first requests |

What the round says:

- **On a GPU node the cold start is vLLM compiling kernels, not storage.** With the image in ECR and the
  weights streamed, 147 of the 281 s were the engine start, and a 20 MB cache cut it to 4 s. That is
  the cheapest lever found so far: it takes an init container and one archive per image, GPU type,
  model and vLLM arguments. Round 30 ran it by hand; the controller does not build or restore the cache
  (documented in `docs/eks.md`). Whether older GPU families (Ada, Ampere) spend as long compiling was not
  measured: none was available in the Region that evening.
- **The rest is small and known**: 40–55 s for the node when capacity is there, 57 s of image pull
  from ECR, 8 s of weights. A cold Deployment of a 7B model served **2 min 25 s** after it was created.
- **Round 29's storage advice was right for the instances it was measured on and wrong for GPU
  instances.** Measure on the instance type you deploy.
- **Capacity in us-west-2 that evening**: `g6`, `g6e` and `g5` up to 4xlarge returned
  `InsufficientInstanceCapacity` in both Availability Zones for several minutes; `g7.2xlarge` came every time.
- Round 30 ran one EKS Auto Mode cluster for about 5 hours (most of it idle between two sessions), with
  up to six `g7.2xlarge` for 35 minutes, one `m5.2xlarge` and one `g4dn.2xlarge` for a few minutes.

## Round 31: model pods without root (15 December)

The security review found that the vLLM manifests ran their containers as root. The reference
blueprint `k8s/vllm.yaml`, the sandbox model `infra/eks/serving/manifests/vllm-deployment.yaml` and the
fault-injection model now set `runAsNonRoot` (uid and gid 1000), `allowPrivilegeEscalation: false`,
all capabilities dropped, the default seccomp profile and a read-only root file system, with the
caches (Hugging Face, vLLM, `torch.compile`, Triton, CUDA) under a writable `HOME` on an `emptyDir`.
The controller's S3 copy init container runs as uid 1000 with the same restrictions (**fix 61**).
One EKS Auto Mode cluster in us-west-2, two cold `g7.2xlarge` nodes:

| Check | Result |
|---|---|
| `k8s/vllm.yaml` with `model_s3`, created by the controller's `create_on_demand` | the init container copied the 15.2 GB of Qwen2.5-7B as uid 1000 through EKS Pod Identity and exited 0; vLLM loaded the weights in 9.5 s, started, and answered a chat completion; the controller observed it in service |
| `vllm-deployment.yaml` with a Hugging Face model (Qwen2.5-1.5B) | downloaded, started and answered |
| In both pods | `id` = uid 1000; writing to `/` fails with "Read-only file system"; engine start 145–149 s, the same as round 30 as root |
| `k8s/hyperpod-model.yaml` | not changed: `InferenceEndpointConfig` v1 has no security context for the worker container, so the operator decides; the file now says how to enforce non-root on the namespace |

The vLLM image's uid 1000 is the `ubuntu` user, which is in the `sudo` group; with
`allowPrivilegeEscalation: false` it cannot gain privileges. The fault-injection image was not rerun
(sandbox only; it only reads its mode file). Round 31 ran one cluster for about 45 minutes with two
`g7.2xlarge` for 10 minutes.

## Round 32: the demo quickstart end to end (3 and 30 December)

Three runs of `python demo/demo.py up`, `run` and `down` with the defaults: CPU profile (Qwen2.5-0.5B on
the Hugging Face PyTorch CPU container, `ml.m5.2xlarge`), home us-east-1, one on-demand standby in
us-west-2 that the controller creates, live controller with its own table, one account. Run 1 used
the first version of the demo; fixes 61–64 went in between runs 1 and 2. Runs 1 and 2 ran on the code
of 3 December, before the EKS provider (round 17). Run 3 (30 December) ran on the current code, after
rounds 17–31, with aws-cdk-lib 2.280; its first `up` failed at synth (fix 65) and created nothing.

| | Run 1 | Run 2 | Run 3 (current code) |
|---|---|---|---|
| `up` | 9 min (workload stack 377 s, controller 110 s) | 8 min (331 s, 139 s) | 8.5 min (344 s, 157 s) |
| Load | 0.25x, then 3x one copy's capacity, then 0.25x | 0.25x, 0.5x, 0.8x, 1.2x, 1.5x, then 0.25x | the same as run 2 |
| Hunt starts | 213 s, after home saturated | 293 s, during the 0.5x step (pre-warm) | 307 s, during the 0.5x step (pre-warm) |
| Spill (overflow serving) | 455 s | 536 s, during the 0.8x step | 551 s, at the start of the 1.2x step; weights 70/30 |
| Requests, errors | overload: 798 requests, 703 errors, 62 served by the overflow | 466 requests, 0 errors, 154 served by the overflow (112 at the peak) | 479 requests, 0 errors, 159 served by the overflow (112 at the peak) |
| Drain, close | only after home's copy count was set to 1 by hand (2427 s, 2549 s) | 1193 s, 1375 s, without intervention | 1154 s, about 1320 s, without intervention |
| `down` | exit 0 in 5 min; two SageMaker log groups left | exit 0 in 5 min; nothing left in the four demo Regions | exit 0 in 5 min; nothing left in the four demo Regions (endpoints, configs, models, stacks, log groups, table, role) |

Median latency at light load was about 11 s per request (10.5–11 s, against 8.9 s measured in the
capacity spike), up to about 17 s at the peak of run 2 and 34 s at the peak of run 3 (home was above one copy's
capacity for the minute before the overflow took traffic).

| # | Issue | Effect without the fix | Fix | Test |
|---|---|---|---|---|
| 61 | The demo's overload was 3x one copy's capacity, but the demo allows home plus one overflow instance | Both copies saturated, requests hit the 60 s invocation timeout, and the containers kept working through requests whose callers had given up: errors on both endpoints for minutes after the load dropped | A staircase to a 1.5x peak, timed from its own start | `test_schedule_ramps_in_steps_to_a_peak_two_copies_can_serve`, `test_peak_fits_home_plus_one_overflow`, `StepFinished` |
| 62 | The demo's home component autoscaled to 2 copies, which cannot fit on its one instance | The scale-out stayed pending; the controller read home as stalled (`desired > current`) although utilization was below `close_at`, so the spill never closed | Home fixed at one copy, no scaling policy | `test_home_is_fixed_at_one_copy_without_policy` |
| 63 | `down` did not delete the log groups SageMaker creates for endpoints and components | `/aws/sagemaker/Endpoints/xr-demo-*` and `/aws/sagemaker/InferenceComponents/xr-demo-*` stayed | `down` deletes them by name | `DownLogGroups` |
| 64 | Stack and table names did not say what they are | `XrOverflow-demo` and `XrOverflowDemo-<region>` were hard to tell apart in the console | `XrOverflow-demo-controller`, `XrOverflow-demo-workload-<region>`, table `xr-overflow-demo-routing-state` | `test_constants` |
| 65 | The demo pinned the CDK CLI (`aws-cdk@2.1149.0`), but `infra/requirements.txt` does not cap `aws-cdk-lib` | With aws-cdk-lib 2.280 the pinned CLI refused the cloud assembly (schema 56 needs CLI 2.1153.0 or later), so `up` failed before creating anything | The demo pins the tested pair: CLI 2.1153.0, and `aws-cdk-lib>=2.280` in `infra/requirements.txt` (`XR_DEMO_CDK` overrides the CLI) | `test_cdk_override` |

Open, outside the demo (found in run 1, still open on the current code):
- When every Region is at `max_in_flight`, the router still sends the excess to home
  (`Router._pick`, second pass without the cap). Under sustained overload that keeps home in
  timeouts instead of shedding; once the overflow is also at its cap, all excess goes home.
- A home scale-out that can never be placed pins the spill open: `home_stalled` includes
  `desired > current` even when the saturation signal says demand fits home.
- A container without a queue limit keeps processing requests whose callers timed out, so new
  requests wait behind them after the load drops.
- When the controller deletes an on-demand endpoint it leaves that endpoint's config and model.
- The routing-state table keeps only the current item (no history for troubleshooting), and
  `updated_at` is epoch seconds.

Round 32 used about 5 instance-hours of `ml.m5.2xlarge`.

## Reproducing

The campaign scripts are outside this repository (they hold account-specific names). The flow:
1. Copy the model to `s3://<bucket>-<region>/<prefix>/` in each Region, and create a SageMaker
   execution role that can read it and pull the DLC image.
2. Write a config with a `blueprint` and `on_demand = true` fallbacks, then `cdk deploy -c dry_run=false`.
3. To produce a stall, cap the home endpoint's managed scaling at one instance and set its component
   to 2 copies.
4. Drive traffic through `Router` and log `res.region` per request.
