<h1 align="center">Capacity-aware multi-Region overflow for LLM inference</h1>

<p align="center">
  <b>on Amazon SageMaker AI, Amazon SageMaker HyperPod and Amazon EKS</b><br>
  When the home Region cannot add GPU capacity, serve the overflow from another Region, then hand it back.
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT-0" src="https://img.shields.io/badge/license-MIT--0-blue"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB">
  <img alt="Platforms: SageMaker AI, SageMaker HyperPod, Amazon EKS" src="https://img.shields.io/badge/platforms-SageMaker%20AI%20%7C%20HyperPod%20%7C%20EKS-01A88D">
  <img alt="Router clients: Python, TypeScript, Java" src="https://img.shields.io/badge/router-Python%20%7C%20TypeScript%20%7C%20Java-555">
  <img alt="Infrastructure: AWS CDK" src="https://img.shields.io/badge/infra-AWS%20CDK-FF9900">
  <img alt="Status: sample, tested in sandbox accounts" src="https://img.shields.io/badge/status-sample%2C%20sandbox--tested-yellow">
</p>

When a GPU instance family runs short in an AWS Region, LLM inference in that Region cannot scale
out. Requests queue, then fail, while other Regions may still have capacity. This sample adds
**capacity-aware overflow across Regions**: a small controller notices that the home Region cannot
add capacity, starts or creates capacity in another Region, and tells a router in your application
to send part of the traffic there until home recovers. The model can run on **Amazon SageMaker AI
real-time endpoints**, **Amazon SageMaker HyperPod** clusters or **Amazon Elastic Kubernetes
Service (Amazon EKS)** clusters, and one workload can mix them.

> This is sample code, for non-production usage. You should work with your security and legal
> teams to meet your organizational security, regulatory and compliance requirements before
> deployment.

<p align="center">
  <img src="docs/overview-animated.svg" width="100%"
       alt="One cycle in five steps: home runs out of compute capacity and cannot scale out; the controller (EventBridge, Lambda) pre-warms or creates a standby in the overflow Region; the controller writes routing weights to a DynamoDB global table; the router library in your application sends part of the traffic there; when home recovers, traffic drains back and the standby is released">
</p>

<p align="center"><sub>Static version: <a href="docs/overview.png">overview diagram</a>. Full diagrams (state machine,
tested scenarios, high availability, networking): <a href="docs/how-it-works.md">How it works</a>.</sub></p>

## The problem

- **Scaling stays in one Region.** Autoscaling, SageMaker AI
  [Instance Pools](https://docs.aws.amazon.com/sagemaker/latest/dg/realtime-endpoints-heterogeneous.html)
  and Karpenter NodePools fall back across instance types, but only inside the Region. When the
  Region has no instance of any acceptable type, scale-out stalls.
- **Standing capacity everywhere is expensive.** A capacity reservation or a warm standby in each
  Region runs, and is billed, all the time.
- **Managed cross-Region routing moves requests, not capacity.** SageMaker AI cross-Region inference
  routing and the SageMaker HyperPod Global Inference Gateway send requests to destinations that
  already serve. Neither creates capacity, and a real-time standby at zero instances is not a
  candidate until something starts it.

This sample covers that gap. Standbys in other Regions can sit at zero, or not exist at all, and are
started or created only while home is short of capacity.

## What it does

Each workload goes through the same cycle, the five steps of the animation above. The controller
(AWS Lambda, run every minute) runs steps 1–3 and 5; the router in your application runs step 4:

1. **detects** that the home Region cannot add capacity: scale-out stalled, a failed scaling
   activity or pending pod for insufficient capacity, a quota limit, home unhealthy or down,
   saturation of the model servers, or an optional Amazon CloudWatch metric over a threshold;
2. **hunts** for capacity in several other Regions at once, by pre-warming a cold standby or
   creating one on demand, and keeps the first one that serves;
3. **publishes routing weights** in an Amazon DynamoDB global table, which send a share of traffic
   to that Region (by fixed steps, or following demand against capacity);
4. **spills**: a **router library** (Python, TypeScript, Java) inside your application reads the
   weights, sends each request to a Region, retries overloaded requests once in another Region, and
   moves traffic away from a Region that fails. It adds no network hop
   ([docs/latency.md](docs/latency.md)). Optionally, while demand stays above what home and
   overflow can serve, the controller also **grows** the overflow: it adds capacity to the overflow
   standby and **adds more overflow Regions**, splits the overflow share across them by capacity,
   and removes them newest first as demand falls
   ([details](docs/configuration.md#several-overflow-regions-and-growth));
5. **drains and releases** the overflow capacity once home is healthy again.

One controller handles any number of independent workloads, each with its own Regions and settings.
Each workload lists the Regions its requests may go to, and the controller refuses a config that
names any other. A read-only **operations dashboard** shows what it sees and decides
([docs/ui.md](docs/ui.md)).

Your application calls the router instead of `invoke_endpoint` or the cluster URL. The call is the
same on every platform:

```python
from xr_overflow.router import Router

router = Router("chat", table_name="xr-overflow-state", table_region="us-east-1", max_in_flight=8)
res = router.invoke(payload_bytes, content_type="application/json")
print(res.region, res.retried, res.reason)   # log the serving Region with every request
```

Streaming, cross-account callers, options and IAM: [docs/router.md](docs/router.md).

<details>
<summary><b>Terms used in this sample</b></summary>

| Term | Meaning |
|---|---|
| **Workload** | One model served from a home Region plus its standbys; one `[[workloads]]` entry in `config.toml`. Workloads are independent. |
| **Home** | The Region and endpoint, or cluster Deployment, that normally serve all traffic. You create it and its autoscaling; the controller only reads it. |
| **Standby** (fallback) | Capacity in another allowed Region that can take traffic: **warm** (always running), **cold** (at zero until pre-warmed) or **on-demand** (created when needed). Listed in order of preference. |
| **Overflow** | The standby Region currently receiving traffic. With growth, a spill can use several. |
| **Hunt** | Bringing up standbys, several at once, until one serves. |
| **Spill** | Sending a share of traffic to the overflow. |
| **Drain, release** | Moving traffic back home, then giving the overflow capacity back. |
| **Routing item** | The DynamoDB item, one per workload, where the controller publishes the phase, the weights per Region and the Regions that serve. |
| **Router** | The client library in your application that reads the routing item and picks a Region for every request. |
| **Copy** | One unit of serving capacity: an instance or inference-component copy on SageMaker AI, a ready replica on HyperPod and EKS. |

**Naming.** `xr` stands for **cross-Region**: the Python package `xr_overflow`, the DynamoDB table
`xr-overflow-state`, the `XrOverflow` metric namespace, the `xr:` tag keys and the `XR_*`
environment variables all belong to this sample.

</details>

> **Your application needs a code change.** Traffic only overflows for callers that send requests
> through the router library. Code that calls `sagemaker-runtime.invoke_endpoint`, or an EKS URL,
> directly keeps sending everything to home. This sample does not include or deploy your
> application. The change, a before-and-after example, IAM, networking and a rollout plan are in
> **[docs/migrating.md](docs/migrating.md)**.

## Three platforms, one controller

The controller makes the same decisions on every platform; only how it observes and changes
capacity differs.

| | SageMaker AI real-time endpoint | SageMaker HyperPod (EKS orchestration) | Amazon EKS |
|---|---|---|---|
| A copy of the model | an instance, or an inference-component copy | a ready replica of the model's `InferenceEndpointConfig` | a ready replica of a Deployment |
| Warm standby (already running) | `min >= 1` | replicas `>= 1` | replicas `>= 1` |
| Cold standby (no running instance) | inference component at 0 copies; pre-warm raises its minimum to 1 | model at 0 replicas; with `hyperpod_instance_group`, the instance group goes 0 → 1 node first | Deployment at 0 replicas; the NodePool adds the node |
| On-demand standby (nothing exists) | endpoint created from `[workloads.blueprint]`, deleted on release | not used: keep a cold standby | Deployment applied from `[workloads.eks_blueprint]` on an existing cluster |
| "Cannot add capacity" | `Desired > Current`; failed scaling activity for insufficient capacity | pod Pending; HyperPod provisioning error for capacity | pod Pending; Karpenter `InsufficientCapacityError` event |
| Spot and reservations | ML capacity reservation for on-demand endpoints (`ml_reservation_arn`) | `spot_fraction` across a Spot and an On-Demand instance group, with fallback to On-Demand; reserved capacity through the instance group (training plan or SageMaker reservation) | `spot_fraction` with fallback to On-Demand; EC2 capacity reservations and Capacity Blocks through the NodeClass |
| How the router calls it | `InvokeEndpoint` (and the streaming variant), IAM | HTTPS to the cluster's entry point (VPC Lattice with IAM, ALB with mTLS, or API Gateway) | same as HyperPod |
| Details | [docs/configuration.md](docs/configuration.md) | [docs/eks.md](docs/eks.md) | [docs/eks.md](docs/eks.md) |

**Tested** in sandbox accounts against real endpoints and clusters, in 31 rounds: timings, the
issues found and the fixes are in [docs/test-report.md](docs/test-report.md).

## When to use it

Several AWS options address "the home Region cannot serve all my traffic". They solve different
parts of it and can be combined.

| Need | Capacity reservation in home | Managed cross-Region routing (SageMaker AI Inference Router, HyperPod Global Inference Gateway) | This sample |
|---|---|---|---|
| Capacity that must always be there | **yes**: reserved in advance, billed while reserved | no | no: another Region is a second chance at capacity, not an assurance |
| Home returns errors or times out | no | **yes**: moves traffic by the destinations' health | yes: the router's circuit breaker and outlier detection, and the controller's `[workloads.health]` |
| Move traffic before home fails (saturation, planned spill) | no | no | **yes**: weights, `spill_at`, ramp |
| Standby not running yet (cold, on-demand, zero replicas) | – | not a candidate until something starts it | **yes**: pre-warms, creates and grows it |
| Idle cost in the other Region | – | a standby that already serves | none for on-demand standbys, and for cold ones scaled to zero instances or nodes |
| Platforms | – | Inference Router: SageMaker AI endpoints; Gateway: HyperPod clusters | SageMaker AI, HyperPod and EKS, mixed in one workload |
| Caller change | none | the managed runtime call or the gateway's endpoint | this sample's router library |

**It is not the right tool** if the model must stay in a single Region, or if you need extra
capacity within seconds. In our tests a standby started from zero served after 7–20 minutes on
SageMaker AI, about 6 minutes on EKS and 9.5 minutes on HyperPod
([docs/test-report.md](docs/test-report.md)). Keep a warm standby if you cannot wait.

**With the managed routing services.** You can keep this sample's controller for capacity and send
requests through SageMaker AI cross-Region inference routing or the HyperPod Global Inference Gateway
instead of the sample's router; the controller's pre-warm is then what makes a standby eligible
([docs/inference-router.md](docs/inference-router.md), [docs/eks.md](docs/eks.md)). When the managed
router's features fit your workload, start with it.

## Get started: set up, test, then go to production

Do these in order. Steps 1–4 change nothing in your account. Run steps 5 and 6 in a
non-production account first. The steps are the same on every platform, with two differences for
Amazon EKS and SageMaker HyperPod: write the config from `config.eks.example.toml` instead of
running onboarding (step 2), and grant the controller access to each cluster
(`python -m xr_overflow.eks_access grant`). `capacity` (step 5b) is SageMaker-only for now; check,
plan and drill work on all three ([docs/eks.md](docs/eks.md#tooling)).

| Step | Command | What it does | Changes your account? |
|---|---|---|---|
| 1. Install | `python3 -m venv .venv && source .venv/bin/activate && pip install -r infra/requirements.txt` | Python 3.11+, boto3, CDK libraries | no |
| 2. Configure | `PYTHONPATH=src python -m xr_overflow.onboard` | Asks every question and writes `config.toml`: home endpoint, allowed Regions (residency), fallback kind per Region, blueprint, spill signals, timings. With credentials it reads your home endpoint to propose the image, model location, role, instance types and concurrency limit. | no (read-only) |
| 3. Check | `scripts/check.sh config.toml` | Unit tests, CDK synth tests, config load, account checks (quotas, images, model files, role, and with a blueprint VPC: subnets, security groups, S3 path, role permissions), then **plan**: what the controller would decide right now, from the config and the live endpoints (without the stored state) | no AWS changes, but not offline: it runs `npm install` and `mvn test` (which download packages) when npm or Maven is installed |
| 4. Explain | `PYTHONPATH=src python -m xr_overflow.plan config.toml` | Re-run at any time: per Region what the controller sees, and what it would do | no (read-only) |
| 5. Rehearse a fallback | `PYTHONPATH=src python -m xr_overflow.drill config.toml --workload W --region R` | Brings up one standby with the controller's own code, waits until it serves, sends one request, prints the time to serve, then removes it. Proves image, model, quotas, role and request format in that Region. Disable the controller's EventBridge rule first: a live controller deletes an on-demand standby it is not using. | **yes**: launches an instance or node (usually GPU) for some minutes |
| 5b. Measure capacity (optional) | `PYTHONPATH=src python -m xr_overflow.capacity --region R --endpoint E [--inference-component C] --body request.json` | Only with `[workloads.saturation]`, and only if you have not measured it already. Ramps concurrent requests against **a test endpoint** with your model, container settings and instance type, and reports `per_copy_capacity`: the most concurrent requests one copy serves before latency rises. Onboarding (step 2) can run it for you, or just asks for the numbers you already have. See [Measuring per_copy_capacity](docs/configuration.md#measuring-per_copy_capacity). | **sends load** to the endpoint you name (about 10–15 min) |
| 6. Deploy in dry run | `cd infra && cdk deploy -c replica_regions=<router Regions>` | Controller runs every minute but only logs capacity changes (read-only role). Watch the `XrOverflow` metrics and `plan` output for a few days, including a busy period. | yes: Lambda, table, schedule |
| 6b. Move your application to the router | code change in your application ([docs/migrating.md](docs/migrating.md)) | Replace `invoke_endpoint` (or the call to the cluster URL) with `Router.invoke`, one service at a time. In dry run the routing item says 100% home, so nothing changes yet; check that `res.region` is home. | your application only |
| 6c. Callers without internet access (if any) | `cd infra && cdk deploy -c caller_network=true 'XrOverflowNet-<id>-*'` or `XrOverflowEgress-<id>`, then `python -m xr_overflow.netcheck` from inside that VPC | For SageMaker endpoints, per Region, an interface endpoint on your Transit Gateway (`mode = "private"`), or a firewall allow list for your NAT gateway (`mode = "nat"`). Optional: `-c caller_eks=<id>` adds a private EKS test caller that runs the check as a pod. See [Callers in a VPC without internet access](docs/private-callers.md#callers-in-a-vpc-without-internet-access). | yes: VPCs and endpoints, or one firewall rule group; the test caller adds a cluster and a node |
| 7. Go live | `cd infra && cdk deploy -c dry_run=false` | The controller may now pre-warm, create and delete standbys | yes |
| Operate | `PYTHONPATH=src python -m xr_overflow.ui config.toml --table-region R` | Read-only dashboard on http://127.0.0.1:8765: phase, weights, utilization, every Region's endpoint, what the controller would do now, its metrics and recent decisions. See [docs/ui.md](docs/ui.md). Add `-c dashboard=true` to the deploy to host it behind CloudFront and Amazon Cognito sign-in (admin-created users, an operators group, MFA required by default: `-c dashboard_mfa=optional` or `off` to relax). | no (read-only) |

**Before step 7 in production:**
- **Alarms:** alarm on the AWS Lambda function's `Errors`, `XrOverflow` `workload_error`, `hunt_timeout`, `no_fallback_candidates` and `spill_open`.
- **Placement:** run the controller in a Region other than the home Region (see [High availability](docs/how-it-works.md#high-availability-of-the-controller)).
- **Account isolation:** without `-c scoped_scaling=true`, the live role can register scalable targets and scaling policies of any Application Auto Scaling target in the configured Regions, not only SageMaker ones (see `docs/security.md`). Keep unrelated SageMaker workloads in other accounts.
- **Callers:** every caller of the workload must use the router before you go live ([docs/migrating.md](docs/migrating.md)). A caller left on the plain SDK keeps loading home during a spill. The router reads the table replica in its own Region.
- **Game day:** in the non-production account, force a stall (for example, cap the home's managed instance scaling, or its NodePool, at its current count and ask for one more copy) and watch a full spill and close.

For a production layout (a dedicated inference account, tag-scoped permissions, guardrails, and the stages from sandbox to live), see [docs/path-to-production.md](docs/path-to-production.md).

## Limitations

- **A second Region is a second chance at capacity, not an assurance.** GPU shortages are often
  correlated across Regions; for capacity that must be there at all times, reserve it in home.
- **Cold and on-demand standbys take minutes** to serve; requests in that window still depend on home.
- **Your application needs the router.** Callers that keep calling the endpoint or cluster directly
  do not overflow.
- **`per_copy_capacity` must be right** for the saturation signal, growth and the overflow share.
- **SageMaker AI endpoints must be in the controller's account**; EKS and HyperPod clusters can be
  in another account. Clusters are not created on demand.

All of them, with the reasons: [docs/limitations.md](docs/limitations.md).

## Documentation

| Page | What it covers |
|---|---|
| [How it works](docs/how-it-works.md) | the controller's loop, standby kinds, the state machine, home down and unhealthy, safety rules, high availability |
| [Configuration](docs/configuration.md) | every config key with its default: endpoints, the blueprint (and on-demand endpoints in a VPC), trigger metric, saturation, measuring `per_copy_capacity`, growth, the instance cap |
| [The router library](docs/router.md) | the routing item, router options, retries, circuit breaker, outlier detection, metrics, IAM |
| [Moving your application to the router](docs/migrating.md) | the code change, a before-and-after example, IAM, networking, rollout |
| [Amazon EKS and SageMaker HyperPod](docs/eks.md) | configuration, cluster access, entry points, Spot and reservations, cold-start timings |
| [Callers in a VPC without internet access](docs/private-callers.md) | reaching SageMaker AI endpoints in other Regions with no internet path |
| [Deploy and test](docs/deploy.md) | tests, the CDK stack and its options, config validation, a manual deploy |
| [Limitations and trade-offs](docs/limitations.md) | what the sample does not do; read before you rely on it |
| [This sample and SageMaker AI cross-Region inference routing](docs/inference-router.md) | what each covers and how to use them together |
| [Operations dashboard](docs/ui.md) | the read-only dashboard, local or hosted |
| [Path to production](docs/path-to-production.md) | a dedicated inference account, scoped permissions, guardrails, stages |
| [Security](docs/security.md), [threat model](docs/threat-model.md) | what runs where, permissions, exposure, threats and mitigations |
| [Cheatsheet](docs/cheatsheet.md) | everything on one page: parts, commands, config keys, deploy options, measured numbers |
| [Latency](docs/latency.md), [test report](docs/test-report.md) | measurements from the sandbox |

## Security

[docs/security.md](docs/security.md) describes what runs where, the network path, data, permissions,
the hosted dashboard's exposure, scanner exceptions and scan results.
[docs/threat-model.md](docs/threat-model.md) lists the assets, trust boundaries and threats with the
mitigation for each and what is left to you. To report a security issue, see
[CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications).

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file. Third-party dependencies and the container images the manifests name are listed in [THIRD-PARTY-LICENSES](THIRD-PARTY-LICENSES).
