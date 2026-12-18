# Capacity-aware multi-Region overflow for LLM inference on Amazon SageMaker AI, Amazon SageMaker HyperPod and Amazon EKS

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

The controller (AWS Lambda, run every minute) watches each workload and:

1. **detects** that the home Region cannot add capacity: scale-out stalled, a failed scaling
   activity or pending pod for insufficient capacity, a quota limit, home unhealthy or down,
   saturation of the model servers, or an optional Amazon CloudWatch metric over a threshold;
2. **hunts** for capacity in several other Regions at once, by pre-warming a cold standby or
   creating one on demand, and keeps the first one that serves;
3. **publishes routing weights** in an Amazon DynamoDB global table, which send a share of traffic
   to that Region (by fixed steps, or following demand against capacity);
4. optionally **grows** its overflow standbys and **adds more overflow Regions** while demand is
   above what home and overflow can serve, then removes them newest first;
5. **drains and releases** the overflow capacity once home is healthy again.

A **router library** (Python, TypeScript, Java) runs inside your application. It reads the weights,
sends each request to a Region, retries overloaded requests once in another Region, and moves
traffic away from a Region that fails. It adds no network hop
([docs/latency.md](docs/latency.md)). One controller handles any number of independent workloads,
each with its own Regions and settings. Each workload lists the Regions its requests may go to, and
the controller refuses a config that names any other. A read-only **operations dashboard** shows what it sees
and decides ([docs/ui.md](docs/ui.md)).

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
| Details | this README | [docs/eks.md](docs/eks.md) | [docs/eks.md](docs/eks.md) |

**With the managed routing services.** You can keep this sample's controller for capacity and send
requests through SageMaker AI cross-Region inference routing or the HyperPod Global Inference Gateway
instead of the sample's router; the controller's pre-warm is then what makes a standby eligible
([docs/inference-router.md](docs/inference-router.md), [docs/eks.md](docs/eks.md)). When the managed
router's features fit your workload, start with it.

**Tested** in sandbox accounts against real endpoints and clusters, in 31 rounds: timings, the
issues found and the fixes are in [docs/test-report.md](docs/test-report.md).

## Documentation

| Page | What it covers |
|---|---|
| [docs/cheatsheet.md](docs/cheatsheet.md) | everything on one page: parts, commands, config keys with defaults, deploy options, measured numbers |
| [docs/migrating.md](docs/migrating.md) | moving your application to the router |
| [docs/eks.md](docs/eks.md) | Amazon EKS and SageMaker HyperPod: configuration, cluster access, entry points, Spot and reservations, cold-start timings |
| [docs/inference-router.md](docs/inference-router.md) | this sample and SageMaker AI cross-Region inference routing |
| [docs/ui.md](docs/ui.md) | the operations dashboard |
| [docs/path-to-production.md](docs/path-to-production.md) | a production layout: dedicated account, scoped permissions, stages |
| [docs/security.md](docs/security.md), [docs/threat-model.md](docs/threat-model.md) | what runs where, permissions, exposure, threats and mitigations |
| [docs/latency.md](docs/latency.md), [docs/test-report.md](docs/test-report.md) | measurements |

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
| 5b. Measure capacity (optional) | `PYTHONPATH=src python -m xr_overflow.capacity --region R --endpoint E [--inference-component C] --body request.json` | Only with `[workloads.saturation]`, and only if you have not measured it already. Ramps concurrent requests against **a test endpoint** with your model, container settings and instance type, and reports `per_copy_capacity`: the most concurrent requests one copy serves before latency rises. Onboarding (step 2) can run it for you, or just asks for the numbers you already have. See [Measuring per_copy_capacity](#measuring-per_copy_capacity). | **sends load** to the endpoint you name (about 10–15 min) |
| 6. Deploy in dry run | `cd infra && cdk deploy -c replica_regions=<router Regions>` | Controller runs every minute but only logs capacity changes (read-only role). Watch the `XrOverflow` metrics and `plan` output for a few days, including a busy period. | yes: Lambda, table, schedule |
| 6b. Move your application to the router | code change in your application ([docs/migrating.md](docs/migrating.md)) | Replace `invoke_endpoint` (or the call to the cluster URL) with `Router.invoke`, one service at a time. In dry run the routing item says 100% home, so nothing changes yet; check that `res.region` is home. | your application only |
| 6c. Callers without internet access (if any) | `cd infra && cdk deploy -c caller_network=true 'XrOverflowNet-<id>-*'` or `XrOverflowEgress-<id>`, then `python -m xr_overflow.netcheck` from inside that VPC | For SageMaker endpoints, per Region, an interface endpoint on your Transit Gateway (`mode = "private"`), or a firewall allow list for your NAT gateway (`mode = "nat"`). Optional: `-c caller_eks=<id>` adds a private EKS test caller that runs the check as a pod. See [Callers in a VPC without internet access](#callers-in-a-vpc-without-internet-access). | yes: VPCs and endpoints, or one firewall rule group; the test caller adds a cluster and a node |
| 7. Go live | `cd infra && cdk deploy -c dry_run=false` | The controller may now pre-warm, create and delete standbys | yes |
| Operate | `PYTHONPATH=src python -m xr_overflow.ui config.toml --table-region R` | Read-only dashboard on http://127.0.0.1:8765: phase, weights, utilization, every Region's endpoint, what the controller would do now, its metrics and recent decisions. See [docs/ui.md](docs/ui.md). Add `-c dashboard=true` to the deploy to host it behind CloudFront and Amazon Cognito sign-in (admin-created users, an operators group, MFA required by default: `-c dashboard_mfa=optional` or `off` to relax). | no (read-only) |

**Before step 7 in production:**
- **Alarms:** alarm on the AWS Lambda function's `Errors`, `XrOverflow` `workload_error`, `hunt_timeout`, `no_fallback_candidates` and `spill_open`.
- **Placement:** run the controller in a Region other than the home Region (see [High availability](#high-availability-of-the-controller)).
- **Account isolation:** without `-c scoped_scaling=true`, the live role can register scalable targets and scaling policies of any Application Auto Scaling target in the configured Regions, not only SageMaker ones (see `docs/security.md`). Keep unrelated SageMaker workloads in other accounts.
- **Callers:** every caller of the workload must use the router before you go live ([docs/migrating.md](docs/migrating.md)). A caller left on the plain SDK keeps loading home during a spill. The router reads the table replica in its own Region.
- **Game day:** in the non-production account, force a stall (for example, cap the home's managed instance scaling, or its NodePool, at its current count and ask for one more copy) and watch a full spill and close.

For a production layout (a dedicated inference account, tag-scoped permissions, guardrails, and the stages from sandbox to live), see [docs/path-to-production.md](docs/path-to-production.md).

## How it works

Diagrams: [architecture](docs/architecture-1-architecture.png), [state machine](docs/architecture-2-controller-state-machine.png), [tested scenarios](docs/architecture-3-scenarios-tested.png), [controller HA](docs/architecture-4-controller-high-availability.png), [networking](docs/architecture-5-networking.png) (no VPC, VPC per Region, network isolation, and how callers reach each Region). Source: `docs/architecture.drawio`. To re-render the PNGs: `npm install playwright && npx playwright install chromium`, then `node docs/render-drawio.js docs/architecture.drawio docs architecture` (headless Chromium with the draw.io viewer script from `viewer.diagrams.net`, so it needs internet access).

```
EventBridge rate(1 minute)
        |
  Lambda controller  ── reads ──> SageMaker AI: DescribeEndpoint / DescribeInferenceComponent,
        |                         DescribeScalingActivities; EKS and HyperPod: Deployments, pods,
        |                         events, NodeClaims, ListClusterEvents; CloudWatch GetMetricData
        |── adjusts ──> cold standbys 0 <-> 1: RegisterScalableTarget MinCapacity (SageMaker AI),
        |               Deployment scale and instance group count (EKS, HyperPod)
        |── creates/deletes ──> on-demand standbys: CreateEndpoint / DeleteEndpoint (SageMaker AI),
        |                       apply / delete the blueprint Deployment (EKS)
        └── writes ───> DynamoDB item per workload: phase, reason, weights{region: share}
                                   |
                     Router (client library in each caller) reads weights,
                     splits traffic, spills on saturation, retries once safely

Dashboard (optional, read-only): the same item, the endpoints, the controller's metrics and logs
```

A **standby** is the model in another Region that can take overflow. The config, metrics and code
call it a *fallback* (for example `no_fallback_candidates`); this README uses both for the same thing.

Standby kinds, set per endpoint entry (per platform in [Three platforms, one controller](#three-platforms-one-controller)):

| Kind | Config | Idle cost | Hunt does | Release does |
|---|---|---|---|---|
| warm | `min >= 1` | one running instance or node | nothing, it already serves; joins a spill at once, also as an extra Region | nothing |
| cold | `min = 0` (SageMaker AI: needs an inference component) | none | 0 → 1 copy, and the node under it on HyperPod | back to 0 |
| on-demand | `on_demand = true` | none (nothing exists) | creates the endpoint (SageMaker AI) or Deployment (EKS) from the blueprint | deletes it |

Per workload, the controller runs this state machine (`src/xr_overflow/controller.py`):

| Phase | Enters when | Does |
|---|---|---|
| `CLOSED` | start / spill closed | 100% to home |
| `HUNTING` | home is serving and cannot add capacity (`Desired > Current` on SageMaker AI, a pod Pending on EKS and HyperPod) or the trigger metric is past its threshold for `stall_minutes`; a recent insufficient-capacity or quota failure (at once); home unhealthy (at once); or home down for `down_minutes` | pre-warms or creates `hunt_parallelism` standbys; drops a Region at once if its create fails, and tries the next batch after `hunt_timeout_minutes` |
| `SPILLING` | a standby serves (a warm one immediately, or the first hunted one) | releases the other hunted Regions; overflow share steps through `ramp` while home stays stalled, is **100%** while home is down, and all but `probe_share` while home is unhealthy; with saturation, also grows overflow standbys and adds Regions up to `max_overflow_regions` |
| `DRAINING` | home healthy for `clean_windows` polls and spill open ≥ `cooldown_minutes` | 100% back to home; overflow keeps its capacity for `drain_minutes`, then is released |

**Home down.** A home that has served before counts as down when it has no running capacity
(zero copies, instances or ready replicas, `Failed`, `OutOfService`, or deleted). A home still `Creating` does not
count as down. A home whose endpoint cannot be described for `unobservable_minutes` (default 5) also counts
as down, which covers a Region whose API is failing; set it to 0 to stop inferring "down" from a
failed describe, at the price of a home outage going unanswered. Run the
controller in a Region other than the home if you turn it on.

**Home unhealthy.** `[workloads.health]` (optional) names the home that is up and answering, but
wrong: a model returning 5xx after a bad deploy, a Region with a slow dependency. The home's error
rate over `minutes` (default 3) at or above `error_rate`, with at least `min_requests` (20) requests,
or its median latency above `latency_seconds` (optional), opens a spill at once (the window is the
damping) and hands the overflow everything but `probe_share` (5%): the probe traffic keeps the
metrics fed, so recovery is seen without waiting for a guess. When the metrics clear, the share steps
down to the normal ramp and the spill drains as usual. `source = "sagemaker"` (default) reads
`Invocation5XXErrors`, `Invocations` and `ModelLatency` of the home endpoint or inference component;
`source = "router"` reads the routers' `Errors`, `Requests` and `RequestLatency` in `namespace`,
which also works for an EKS or HyperPod home, and counts the routers' own verdicts too: a `CircuitOpen`,
`OutlierShift` or `OutlierActive` in the window makes the home unhealthy. Prefer it when the sample's routers are in
front: they shield a failing home so well (one probe every `breaker_seconds`) that its own invocation
counts fall under `min_requests`, and the SageMaker source sees a quiet, healthy endpoint (round 26). If the metrics cannot be read the controller treats
home as unobservable and changes nothing. Compare with the routers' outlier detection (below): the
routers move traffic within the Regions that already serve, per process and within a minute; the
controller creates or warms the capacity and sets the shared weights, within a poll or two of the
window filling.

```toml
[workloads.health]
error_rate = 0.2          # Invocation5XXErrors / Invocations over `minutes`
minutes = 3
min_requests = 20
# latency_seconds = 10    # also unhealthy when ModelLatency p50 is above this
# source = "router"       # with namespace = "XrOverflow/Router": the routers' metrics, any kind of home
probe_share = 0.05
```

Safety rules built in:

- **Residency is enforced when the config loads.** Every endpoint Region must be in the workload's
  `allowed_regions`, otherwise the controller refuses to start.
- **Version gate.** If `model_version` is set, a standby receives traffic only when its endpoint or
  inference component carries the tag `xr:model-version=<value>` (on EKS and HyperPod, the label
  `xr.aws/model-version`).
- **Warm standbys are not scaled** (`min >= 1`). The controller only moves cold ones between 0 and 1.
  Their own autoscaling (Application Auto Scaling, HPA or KEDA) handles everything above that.
- **Only its own standbys are deleted.** Every on-demand endpoint gets the tag
  `xr:managed-by=xr-overflow`, every on-demand Deployment the label `xr.aws/managed-by`. An existing
  endpoint or Deployment with the on-demand name but without that mark is not used, changed or
  deleted.
- **Leftovers are collected.** An on-demand standby the controller created but is not using (for
  example after a crash) is deleted. A delete that fails because the endpoint is still `Creating` is
  retried every poll.
- **Workloads are isolated.** Each workload runs in its own try/except and has its own error metric.
  They are observed one after another within one 55 s invocation, so a Region that answers slowly
  delays every workload after it.
- **An unobservable home freezes decisions, not housekeeping.** While the home endpoint cannot be
  described and `unobservable_minutes` has not elapsed, the controller starts no hunt, spill, close,
  growth or shrink and keeps the last published weights. Pending deletes and releases are still
  retried and leftover endpoints are still collected.

## Configuration

Run `python -m xr_overflow.onboard` (from `src/`, or with `PYTHONPATH=src`) to write `config.toml`
by answering questions, or copy `config.example.toml` and edit it. Every tunable resolves in this
order, lowest to highest:

```
built-in defaults  <  [defaults] in the file  <  XR_DEFAULT_<KEY> env var (JSON)  <  value on the workload
```

So you can retune all workloads at once, for example `XR_DEFAULT_RAMP=[0.3,0.6]`, without editing
each workload, and a single workload can still pin its own value. The `XR_DEFAULT_<KEY>` variables
apply where you run the tools (`plan`, `ui`, `scripts/check.sh`) and to a manual deploy; the CDK
stack does not set them on the Lambda, so put values for the deployed controller in the file.

| Key | Default | Meaning |
|---|---|---|
| `stall_minutes` | 4 | home `Desired > Current` this long starts a hunt (`HUNTING`); spill opens once a fallback serves |
| `hunt_parallelism` | 2 | cold Regions pre-warmed at once |
| `hunt_timeout_minutes` | 15 | abandon a hunting batch and try the next |
| `ramp` | [0.2, 0.5] | overflow share steps, one per poll while home stays stalled |
| `cooldown_minutes` | 15 | minimum time spill stays open |
| `clean_windows` | 2 | consecutive healthy home polls before closing |
| `drain_minutes` | 5 | overflow capacity kept after its weight drops to 0 |
| `ice_lookback_minutes` | 5 | failed scaling activities this recent count as capacity or quota errors |
| `down_minutes` | 2 | home that served before has no running capacity this long: spill 100% |
| `unobservable_minutes` | 5 | home that cannot be observed this long counts as down (0 = off) |
| `max_overflow_regions` | 1 | overflow Regions one spill may use at once; above 1 needs `[workloads.saturation]` (ignored without it) |
| `grow_timeout_minutes` | 20 | backstop: an overflow instance-count increase still not running after this long counts as failed |

Endpoint entries (`[workloads.endpoints.<region>]`). The keys below are for SageMaker AI endpoints;
an EKS or HyperPod entry (`kind = "eks"`) has its own keys, listed in [docs/eks.md](docs/eks.md#configuration):

| Key | Meaning |
|---|---|
| `name` | endpoint name |
| `variant` | production variant (default `AllTraffic`); scaling target is `DesiredInstanceCount` |
| `inference_component` | use instead of `variant` to scale `DesiredCopyCount`; **required for `min = 0`** (scale to zero) |
| `min` | `>= 1` = warm, left as is; `0` = cold, pre-warmed on demand. Default `0` with `inference_component`, `1` otherwise |
| `on_demand` | `true` = created when hunted, deleted when released; `name` is at most 54 characters; not for the home Region |
| `instance_types` | on-demand only: overrides the blueprint's list for this Region |
| `ml_reservation_arn` | on-demand only: an ML capacity reservation (SageMaker Capacity Reservation or training plan) the instances launch into, and nowhere else (`capacity-reservations-only`); one instance type |
| `kind` | `sagemaker` (default) or `eks`: a Deployment on an EKS or SageMaker HyperPod cluster in that Region, with `cluster`, `namespace`, `deployment`, `url`, `auth` and optional `node_pool`, `role_arn`, `hyperpod`; on-demand ones need `[workloads.eks_blueprint]` (`manifest`, `max_replicas`, `model` or `model_s3` for the weights). See [docs/eks.md](docs/eks.md) |

Fallback preference follows the order of the endpoint tables after the home Region. A workload may mix
kinds (a SageMaker home with an EKS standby, or the reverse).

### Blueprint (needed for on-demand SageMaker AI endpoints)

`[workloads.blueprint]` describes how to build an on-demand SageMaker AI endpoint (on EKS,
`[workloads.eks_blueprint]` names a Deployment manifest instead: [docs/eks.md](docs/eks.md#configuration)). `{region}` in `image` and
`model_data` is replaced with the fallback's Region, because SageMaker needs the image and the model
files in the same Region as the endpoint.

| Key | Meaning |
|---|---|
| `image` | container image URI, for example a vLLM SageMaker image. Use a single-manifest tag: SageMaker endpoints reject the DLC `-soci` tags (an OCI image index), and the validator reports them |
| `execution_role_arn` | role SageMaker uses to pull the image and read `model_data` |
| `model_data` | S3 prefix with uncompressed model files, ending in `/` (optional) |
| `environment` | container environment variables |
| `instance_types` | up to 5, in priority order; more than one becomes an Instance Pool. With different capacity per type, set `per_copy_capacity_by_type` in `[workloads.saturation]` |
| `inference_ami_version` | required by CUDA 13 images, for example `al2023-ami-sagemaker-inference-gpu-4-1` |
| `provision_timeout_seconds` | 300–3600, default 600: how long SageMaker searches for an instance before the create fails |
| `startup_timeout_seconds` | 60–3600, default 1200: model download and container health check timeout |
| `max_instances` | 1–100, default 2: most instances an on-demand endpoint may grow to |
| `scaling_metric`, `scaling_target` | optional predefined target-tracking metric; when set, Application Auto Scaling grows the endpoint up to `max_instances`. When not set, the controller grows it itself (see [Several overflow Regions and growth](#several-overflow-regions-and-growth)) |
| `network_isolation` | `true` creates the model with `EnableNetworkIsolation`: the container has no network access, not even DNS. SageMaker still pulls the image and copies `model_data` from S3 for it. Use it with `model_data` (or a model built into the image): a container that downloads its model at start fails. Default `false`. The controller's role may then create only isolated models |
| `[workloads.blueprint.vpc.<region>]` | optional: `subnets` (2–16, in at least two Availability Zones) and `security_group_ids` (1–5) for that Region's on-demand endpoint, passed as the model's `VpcConfig`. See below |

Set `provision_timeout_seconds`. Without it, a create that could not get an instance stayed in
`Creating` for about 31 minutes before failing in our tests, and a `Creating` endpoint cannot be
deleted.

#### On-demand endpoints in a VPC

If your model containers must run in a VPC, to reach private resources or because a policy
requires it, give each on-demand Region its own subnets and security groups. A VPC belongs to one
Region, so the home model's subnets cannot be reused:

```toml
[workloads.blueprint.vpc.eu-north-1]
subnets = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
security_group_ids = ["sg-0123456789abcdef0"]
```

- **All or none.** Once one Region has a `vpc` table, every on-demand Region of the workload needs
  one, so no endpoint is created outside a VPC by omission. Cold and warm fallbacks are yours to
  create, with whatever VPC they need.
- **The invocation path does not change.** `VpcConfig` attaches network interfaces in your
  subnets to the containers. Callers still invoke the endpoint through the Regional SageMaker
  Runtime API ([docs/migrating.md](docs/migrating.md)).
- **A SageMaker AI domain is not involved.** A domain is the environment for SageMaker Studio
  (user profiles, notebooks, JupyterLab spaces) and has its own VPC setting for those apps.
  Real-time endpoints do not need a domain, and an endpoint's network comes only from its model's
  `VpcConfig`, even when it is deployed from a Studio notebook. The controller does not create or
  use a domain.
- **The VPC must reach S3** for the model files: an S3 VPC endpoint, or a route to a NAT gateway.
  In our test, an S3 gateway endpoint was enough; the VPC had no NAT, internet gateway or ECR
  endpoint.
- **The execution role needs** `ec2:CreateNetworkInterface`, `ec2:CreateNetworkInterfacePermission`,
  `ec2:DeleteNetworkInterface`, `ec2:DeleteNetworkInterfacePermission`, `ec2:DescribeNetworkInterfaces`,
  `ec2:DescribeVpcs`, `ec2:DescribeDhcpOptions`, `ec2:DescribeSubnets` and `ec2:DescribeSecurityGroups`:
  SageMaker uses it to attach the containers. Keep these permissions after an endpoint is deleted.
  In our tests, with the permissions kept, SageMaker removed its network interface 11 minutes after
  the delete. With them removed right after the delete, the interface stayed in the subnet for over
  40 minutes, until it was deleted by hand, and blocked deleting the subnet and VPC.
- **Checked before deploy** (`scripts/check.sh`): the subnets and security groups exist in that
  Region and in one VPC, the subnets span two Availability Zones, the VPC reaches S3, and the
  execution role has those permissions.
- **Enforced in IAM.** The controller's role may create the model only with exactly the
  configured subnets and security groups, and only with network isolation when it is configured.
  Onboarding reads the home model's `VpcConfig` and `EnableNetworkIsolation` and asks for each
  Region's values.
- Adding a VPC changes the generated model and endpoint config names, so the next create uses the
  new settings. Endpoints without a VPC keep their names.

### Trigger metric (optional)

`[workloads.trigger]` adds a CloudWatch metric on the home Region. When its latest datapoint
crosses the threshold for `stall_minutes`, the controller hunts as it does for a stalled
scale-out. Use it when the home endpoint slows down without its autoscaling asking for more
instances, for example latency or queue depth.

```toml
[workloads.trigger]
namespace = "AWS/SageMaker"
metric = "Invocations"
dimensions = { InferenceComponentName = "chat-euc1-ic" }
stat = "Sum"        # any CloudWatch statistic, for example p90
period = 60
threshold = 600
comparison = ">="   # >, >=, <, <=
```

Defaults: `stat = "Average"`, `period = 60` (1, 5, 10, 30 or a multiple of 60), `comparison = ">="`,
and `region` = the home Region. `namespace`, `metric` and `threshold` are required.

No datapoint counts as below the threshold. If the metric cannot be read, the controller treats home as
unobservable and changes nothing. Set `region` to read a metric published in another Region, for
example the router metrics below.

### Saturation (optional, recommended for LLM serving)

`[workloads.saturation]` compares total demand with the home's capacity. On EKS and HyperPod it reads
vLLM's running and waiting requests per ready replica ([docs/eks.md](docs/eks.md)); on SageMaker AI it
uses SageMaker's 10-second concurrency metric (`ConcurrentRequestsPerCopy` for inference components,
`ConcurrentRequestsPerModel` otherwise, Maximum per 10 s datapoint):

```
utilization u = (home concurrency x home copies + overflow concurrency x overflow copies)
                / (home copies x per_copy_capacity)
```

```toml
[workloads.saturation]
per_copy_capacity = 32   # concurrent requests one copy serves well; for vLLM about --max-num-seqs
prewarm_at = 0.7         # start hunting at once, keep 100% of traffic home
spill_at = 0.9           # above this, overflow share = 1 - spill_at / u
close_at = 0.6           # stand down / close only below this (needs clean_windows readings in a row)
window_seconds = 60      # average of the newest 10 s datapoints
max_share = 1.0          # most traffic the overflow may get while home serves
max_step = 0.3           # most the share may change per poll
```

Ranges, checked when the config loads: `prewarm_at`, `spill_at`, `close_at`, `max_share` and
`max_step` in (0, 1.5], with `close_at < prewarm_at <= spill_at` and `max_share <= 1`;
`window_seconds` an integer from 10 to 600.

Demand includes the overflow's load, so moving traffic away does not make home look idle; the
spill closes when the whole demand fits home again. With saturation set, the share replaces `ramp`.

The share keeps home at `spill_at` and sends the rest to the overflow, as long as the overflow can
carry it. When demand is more than home and overflow together carry at `spill_at`, the share is the
overflow's part of the capacity instead (overflow capacity ÷ (home + overflow capacity)), so every
Region runs at the same utilization rather than home idling while the overflow queues. In the
sandbox, a one-instance overflow had received 74% of traffic at 16.9 s median latency while home
served at 5.4 s; with this rule both get 50%. Both rules give the same share at the switch point.

| Signal | Where it comes from | Containers | Default | To turn on |
|---|---|---|---|---|
| `ConcurrentRequestsPerCopy` / `PerModel`, 10 s | SageMaker, counted at the endpoint; includes requests queued in the container, and a streamed request until its last token | any container, because SageMaker measures it, not the container (tested with vLLM only) | on, every real-time endpoint (seen without any setting in our tests) | nothing; only `per_copy_capacity` must match the container's concurrency limit |
| `ModelLatency`, `Invocations`, 1 min | SageMaker invocation metrics | any | on | use as `[workloads.trigger]` |
| Router `RequestLatency`, `TimeToFirstByte`, `Shed`, `Errors` | the client router, as seen by callers | any | off | `Router(..., metrics_namespace="XrOverflow/Router")`, caller needs `cloudwatch:PutMetricData` |
| vLLM queue depth, TTFT, KV cache (SageMaker detailed observability) | the container's Prometheus `/metrics`, collected by SageMaker | vLLM and SGLang only (TTFT, ITL); other frameworks partly | `EnableDetailedObservability` is on for new endpoints, but the account must turn on CloudWatch OTel enrichment (`aws cloudwatch start-otel-enrichment`) | queried with PromQL, **not read by this controller yet** |

`per_copy_capacity` is the one value you must get right, and it depends on the model. It is the
number of concurrent requests one copy serves before latency rises. The container's concurrency
limit (`--max-num-seqs` for vLLM, `SM_VLLM_MAX_NUM_SEQS`, or the batch limit of other servers) is
an upper bound. The real number can be lower: long prompts or outputs can fill the GPU memory
before that many requests run. It also changes with the instance type and with your prompt and
output lengths. Requests above it still count, as queued, so utilization above 1.0 means
requests are waiting.

If the home, the Instance Pool or the overflow Regions use instance types with different
capacity, list them. A type that is not listed uses `per_copy_capacity`:

```toml
[workloads.saturation]
per_copy_capacity = 32
per_copy_capacity_by_type = { "ml.g7e.2xlarge" = 56 }
```

The controller then computes capacity per Region from the running instance types (per pool for
an Instance Pool endpoint) and splits the overflow share by capacity instead of instance count.
To find the type, it makes one more `DescribeEndpoint` call per poll for an inference component.
It does this only when the table is set.

### Measuring per_copy_capacity

Optional: skip this if you already know the numbers (onboarding just asks for them).

```
PYTHONPATH=src python -m xr_overflow.capacity --region us-east-1 --endpoint my-test-endpoint \
    --inference-component my-test-ic --body request.json --out capacity.json
```

- **Use a test endpoint**, not one that serves production traffic. Give it the same model,
  container environment and instance type as production, scaled to one copy and held there, with
  no autoscaling during the run. It asks before sending load, unless you pass `--yes`.
- **Use real requests.** `--body` is one JSON request, or a JSONL file of several, sent
  round-robin. Prompt and output length change the answer more than anything else. Without
  `--body` it sends a generic 256-token chat request.
- **What it does:** closed-loop load at increasing levels (default 1, 2, 4, … up to twice the
  container limit), 60 s each. At each level, N workers each send the next request when the last one
  returns. It stops early once a level has more than 20% errors or 10 times the single-request
  latency. It then checks SageMaker's own concurrency metric for the run, which takes 3 more
  minutes (`--no-metric` skips this).
- **The result** is the highest level where latency stays within `--latency-factor` (default 1.5)
  of the single-request latency, and errors within `--max-error-rate` (default 1%), divided by the
  copies serving. Latency is checked two ways: the p90 of the requests, and the closed-loop mean,
  level ÷ throughput, which also counts requests that waited in the container. If the highest level
  still passes, raise `--levels`.
- Run it once per instance type you use, and put the results in `per_copy_capacity_by_type`.

### Several overflow Regions and growth

With `[workloads.saturation]` set, the controller also compares total demand with the capacity of
home **plus** every overflow Region (`total_utilization` in the state item). While that is at or
above `prewarm_at`, it does two things independently, once per poll:

- **Grow.** It raises the instance count of the newest on-demand overflow endpoint by one, with
  `UpdateEndpointWeightsAndCapacities`, up to the blueprint's `max_instances`. This applies only when
  the blueprint has no `scaling_metric`; with one, Application Auto Scaling sizes the endpoint and
  the controller does not register or change a scalable target otherwise. An increase that is
  refused (for example `ResourceLimitExceeded`), or ends without the new instance (SageMaker does not
  set the endpoint to `Failed` for this: it returns to `InService` below the target, rolled back or
  still trying for capacity), or is not running after `grow_timeout_minutes`, blocks growth in that
  Region for `hunt_timeout_minutes`. The reason is in the state item as `last_grow_failure`.
- **Add one more Region**, while fewer than `max_overflow_regions` serve. A warm fallback that is
  serving joins at once, in the same poll: nothing to create and nothing to pay for, and the
  controller does not resize it. Only when no warm fallback is left does the controller hunt a cold or
  on-demand one, which joins as soon as it serves. A Region already in the spill is not hunted
  again; it can only grow.

A failed growth does not stop the hunt, and a failed hunt does not stop growth. The overflow share
is split across the overflow Regions in proportion to their capacity: running instances (or copies)
times the per-type capacity (`per_copy_capacity_by_type`, else `per_copy_capacity`). When demand falls,
capacity is removed newest first, one unit per `clean_windows` quiet readings, while demand would
still be below `close_at` without it: one instance of an endpoint with more than one, otherwise the
whole Region (weight 0, released after `drain_minutes`). The first overflow Region is closed by the
normal `DRAINING` path. If it loses its capacity while others serve, the next one takes its place.

### Cap on the instances the controller runs

```toml
[limits]
max_total_instances = 6
```

The cap counts the instances of on-demand endpoints and the copies of pre-warmed cold fallbacks,
across every workload in the config. Home and warm endpoints are not counted, because the
controller does not scale them. An endpoint that cannot be observed counts as its maximum.

The controller observes every workload before any of them decides. Creating, pre-warming and
growing each use one unit of what is left. At the cap it adds nothing: a hunt stays closed with
the reason "stalled, instance cap reached", growth and extra hunts wait, and it publishes
`instance_cap_reached`. It still releases and shrinks as usual.

The stack adds a CloudWatch alarm `AtInstanceCap` on the `managed_units` metric. Give it an
action. The dashboard shows the count against the cap, and onboarding proposes a value. SageMaker
quotas still apply: they are the backstop the controller cannot change.

Tested in the sandbox with a cap of 2: the overflow was created and grown to 2 instances. The
second overflow Region was then not hunted, with `instance_cap_reached` 10 times in 10 minutes and
the dashboard showing "2 of 2, cap reached".

## Routing table contract

One Amazon DynamoDB item per workload (partition key `workload_id`):

```json
{"workload_id": "chat-eu", "phase": "SPILLING", "reason": "eu-south-2 serving",
 "home": "eu-central-1",
 "targets": {"eu-central-1": {"endpoint": "chat-euc1", "inference_component": "chat-euc1-ic"},
             "eu-south-2":   {"endpoint": "chat-eus2", "inference_component": "chat-eus2-ic"}},
 "weights": {"eu-central-1": 0.8, "eu-north-1": 0, "eu-south-2": 0.2},
 "serving": ["eu-central-1", "eu-south-2"],
 "updated_at": 1793700000.0, "state": "<controller internals, JSON>"}
```

- `weights` is the traffic split.
- `targets` tells a router how to call each Region: an endpoint (and inference component) for
  SageMaker, or `{"kind": "eks", "url": "https://…", "auth": "sigv4:vpc-lattice-svcs"}` for a
  Deployment on EKS, which the router POSTs to over HTTPS (JSON, SSE when streaming). For `auth = "mtls"`
  the router reads a client certificate and key from `Router(..., client_cert=(cert, key))` or the
  `XR_CLIENT_CERT`/`XR_CLIENT_KEY` files. Passing them this way, like the `HF_TOKEN` in the EKS manifests,
  is for ease of use only: real deployments should keep tokens, private keys and certificates in AWS
  Secrets Manager.
- `serving` lists the Regions that have running, version-matched capacity. A router may use them
  for a retry or for spill even when their weight is 0, for example a warm fallback. A cold Region
  appears in `serving` once it has a running copy (for example after a pre-warm), and not while it
  is at zero.

Make the table a global table replicated to every Region where a router runs.

## Use the router

`src/xr_overflow/router.py` is a client library that reads the routing item. It needs boto3 and nothing else.
It runs inside your application's process; moving from a plain `invoke_endpoint` call is described
step by step in [docs/migrating.md](docs/migrating.md). Ports with the same behaviour and test cases:
[TypeScript](clients/typescript/README.md) (Node.js 20+, AWS SDK for JavaScript v3) and
[Java](clients/java/README.md) (Java 17+, AWS SDK for Java 2.x). The same calls work for every platform:
for a SageMaker AI Region the router calls `InvokeEndpoint`, for an EKS or HyperPod Region it POSTs to
the Region's `url` with its `auth` ([docs/eks.md](docs/eks.md#entry-points-and-authentication)).

```python
from xr_overflow.router import Router

router = Router("chat-eu", table_name="xr-overflow-state", table_region="eu-central-1",
                max_in_flight=8)                 # per Region, per process; optional
res = router.invoke(payload_bytes, content_type="application/json")
print(res.region, res.retried, res.reason)      # log the serving Region with every request

region, chunks = router.invoke_stream(payload_bytes)   # InvokeEndpointWithResponseStream
for chunk in chunks:
    ...
```

Callers in another account pass a boto3 session with the inference account's invoker role.
The router builds every client from it: `InvokeEndpoint` in each Region, the table read, and
`PutMetricData`. The invoker role needs only `sagemaker:InvokeEndpoint` on the workload's endpoints
and inference components, and `dynamodb:GetItem` on the table (tested in the sandbox: it could
invoke home and overflow, and could not list endpoints).

```python
session = boto3.Session(...)   # e.g. credentials from sts:AssumeRole, refreshed by your code
router = Router("chat-eu", table_name="xr-overflow-state", table_region="eu-central-1", session=session)
```

Without your own code, a profile can do the assuming and refreshing:
`role_arn = <invoker role>`, `credential_source = EcsContainer` (EKS Pod Identity, ECS) or
`Ec2InstanceMetadata`, and `region = <the callers' Region>`. Without `region`, `AssumeRole` goes to
the global `sts.amazonaws.com`, which a VPC without internet cannot reach. From EKS Pod Identity,
the pod's role needs `sts:AssumeRole` **and** `sts:TagSession` on the invoker role, and the invoker
role's trust policy must allow both, because Pod Identity sessions carry session tags (round 12 of
the test report; `infra/eks/check.py` does this).

Per request, the router:

1. **Uses the cached routing item.** It refreshes the item every 10 s by default. If the item is
   older than `stale_seconds` (default 300 s), the router sends 100% of traffic to home. If the
   table can't be read, it keeps the last good item. Only when no item was ever read (the table
   was unreachable from the start, or the item does not exist) does it use `default_home` and
   `default_targets`, 100% home, if you set them; otherwise the request raises `NoRouteError`.
2. **Picks a Region by weight.** It skips Regions with an open circuit: `breaker_failures`
   consecutive failures open it for `breaker_seconds`. Failures are connection errors, read timeouts,
   5xx from the model or the service, whether or not the request could be retried elsewhere. Overload
   (a shed 503 or 429, throttling, SageMaker's own `ServiceUnavailable`, an inference component with no
   capacity) is retried elsewhere but neither counts nor resets the count; only a success resets it. A
   4xx from the model or a validation error says nothing about the Region and is ignored. After
   `breaker_seconds` the circuit is half-open: one request probes the Region; if it succeeds the circuit
   closes, if it fails the circuit re-opens at once. It also skips Regions that already
   have `max_in_flight` requests from this process. If every weighted Region is full, it spills to
   home or another serving Region instead of queueing behind a saturated endpoint.
3. **Retries once in another serving Region, but only when the model certainly didn't run.**

   | Retries | Does not retry |
   |---|---|
   | `ThrottlingException`, `ModelNotReadyException`, `ServiceUnavailable`, `InternalDependencyException`, connection and connect-timeout errors, `ModelError` with original status 429 or 503 (the container shed load), `ValidationError` "Inference Component has no capacity to process this request" (the component is at zero copies) | read timeouts, `ModelError` with any other status, any other `ValidationError`. The request may already have run. Read timeouts and `ModelError` 5xx still count toward the circuit. |

   If no other serving Region exists, the original error is raised. `retry_model_errors=True` adds one
   retry of a `ModelError` 5xx for workloads that can run a request twice (chat completions usually can;
   anything with a side effect cannot). Read timeouts are not retried.
4. **Streams the response.** `invoke_stream` retries only if the stream fails to open. Its
   in-flight slot is held until the stream ends.
5. **Moves traffic away from a Region that fails more than the others** (error failover). The circuit
   above is a per-Region switch for a Region that is down; this handles the Region that is up and wrong:
   a model answering 500 after a bad deploy, a Region with a slow dependency. Over `outlier_window_seconds`
   (60) the router counts each Region's requests and failures (5xx from the model, connection and read
   failures; answers slower than `outlier_slow_seconds` too, when set). A Region with at least
   `outlier_min_requests` (20) requests whose failure rate is at least `outlier_rate` (20%) *and* at least
   `outlier_gap` (15 points) above the healthiest other Region it shares traffic with is an outlier: it keeps
   `outlier_probe_share` (5%) of its weight and the rest goes to the other **serving** Regions (the ones the
   controller reports warm; not a cold one, the router creates no capacity). The probe share doubles each
   window the Region stays clear, so a Region that recovers takes about five minutes to get its full share
   back. Both conditions matter: a model failing in every Region is not an outlier anywhere, and traffic is
   not moved to a Region doing as badly. Shed requests do not count. A circuit that opens is outlier
   evidence as well: when it closes again the Region comes back at the probe share and grows from there,
   rather than taking its full weight at once and tripping again (round 26: a Region failing a third of
   the time otherwise flapped every 30 s, with a burst of errors each time). The state is per process, like the
   circuit; `OutlierShift` is published with the other router metrics. The controller moves capacity on its
   own signals (saturation, capacity failures, an unhealthy home); this moves traffic within what exists.

For queue-aware spill with vLLM, bound the container's queue (for example
`--max-num-queued-reqs`) so a saturated endpoint answers 503 quickly. The router then sends that
request to another Region instead of waiting.

The caller's IAM role needs `dynamodb:GetItem` on the table replica in its Region. For SageMaker AI
Regions it also needs `sagemaker:InvokeEndpoint` (and `sagemaker:InvokeEndpointWithResponseStream` if
you stream) on the endpoint ARNs of every Region in the workload's `allowed_regions`; for EKS and
HyperPod Regions, what the entry point asks for (for example `vpc-lattice-svcs:Invoke` with VPC
Lattice).

The in-flight counts and circuit state live in each process. With many router processes, set
`max_in_flight` to roughly the endpoint's concurrency divided by the number of processes.

**Router metrics (optional).** With `metrics_namespace` set, each router process sends, once a
minute, per Region (dimensions `Workload`, `Region`): `RequestLatency` and `TimeToFirstByte` in
seconds (sent as value/count pairs, so p90 and p99 work), and `Requests`, `Shed`, `Errors`,
`Retries`, `OutlierShift`, `CircuitOpen` and `OutlierActive` counts. Use them in `[workloads.trigger]`, for example
`stat = "p90"` on `RequestLatency`, or as `[workloads.health]` `source = "router"`. This is the latency your callers see, including the network, for any container.

## Callers in a VPC without internet access

This section is about SageMaker AI Regions. EKS and HyperPod Regions are reached through their own
entry points, private where your callers allow ([docs/eks.md](docs/eks.md#entry-points-and-authentication)).

The router calls each Region's SageMaker Runtime API directly. A caller with an internet or NAT
path reaches every Region. A caller in a VPC with no route to the internet, for example an EKS
cluster that only uses interface endpoints, reaches only its own Region: the other Regions' host
names resolve to public addresses and the connection times out. In our test, each such request
waited about 13 seconds before the router retried it at home, until the Region's circuit opened.

Describe each such network in the config, and deploy its stacks:

```toml
[[caller_networks]]
id = "eks"                       # names the stacks
region = "eu-central-1"          # the callers' VPC
cidrs = ["10.40.0.0/16"]         # its CIDRs (private ranges only)
mode = "private"                 # or "nat"
regions = ["eu-north-1"]         # default: private, every workload Region except the callers' own;
                                 # nat, every workload Region
# extra_domains = ["sts.eu-central-1.amazonaws.com"]   # nat only: more host names to allow

[caller_networks.transit_gateways]   # private: your Transit Gateway in each Region in `regions`
eu-north-1 = "tgw-0123456789abcdef0"

# [caller_networks.endpoint_vpc_cidrs]   # private: default 10.255.<n>.0/24, must not overlap
# eu-north-1 = "10.255.0.0/24"
```

`python -m xr_overflow.onboard` asks for it, and `cd infra && cdk deploy -c caller_network=true
'XrOverflowNet-eks-*'` (or `XrOverflowEgress-<id>`) deploys it.

**mode = "private": no internet path at all.** One stack per Region (`XrOverflowNet-<id>-<region>`):
- a VPC with no internet or NAT gateway, two subnets in two Availability Zones, and VPC flow logs;
- an interface endpoint for SageMaker Runtime whose security group admits only HTTPS from `cidrs`;
- an attachment to your Transit Gateway in that Region, with routes back to `cidrs`.

Private DNS is off, so **no Route 53 zone is needed.** The stack outputs the endpoint's own DNS
name (`https://vpce-….runtime.sagemaker.<region>.vpce.amazonaws.com`). It is a public DNS record
that resolves to the endpoint's private addresses, so the default VPC resolver finds it. Give the
URLs to the router:

```python
Router("chat-eu", ..., endpoint_urls={"eu-north-1": "https://vpce-….runtime.sagemaker.eu-north-1.vpce.amazonaws.com"})
```

or set `XR_ENDPOINT_URLS='{"eu-north-1": "https://vpce-…"}'` in the pod's environment. Regions not
listed use the standard host name; keep your existing interface endpoint (with private DNS) for
the callers' own Region.

Your side, which the stack does not change:
- route each endpoint VPC's CIDR (output `EndpointVpcCidr`) from the callers' VPC to the Transit
  Gateway;
- between Regions, peer the Transit Gateways and add static routes both ways: the endpoint CIDR
  toward the peering on the callers' side, `cidrs` toward the peering on the far side;
- the callers' security groups and Kubernetes network policies must allow HTTPS to those CIDRs;
- replacing an interface endpoint changes its name: update the URLs.

**mode = "nat": through your NAT gateway, with an allow list.** One stack (`XrOverflowEgress-<id>`)
with an AWS Network Firewall rule group that allows outbound TLS and HTTP only to the workload
Regions' `runtime.sagemaker.<region>.amazonaws.com`, DynamoDB in the callers' Region, and
`extra_domains`. Add its ARN (output `RuleGroupArn`) to the stateful rule groups of the firewall
policy in front of your NAT gateway. Nothing can connect in; outbound HTTPS to any other host is
dropped. The list does not include CloudWatch: if routers publish metrics (`metrics_namespace`),
add `monitoring.<metrics Region>.amazonaws.com` to `extra_domains`.

**Check from where the callers run**, for example as a pod in the cluster, with the same
environment as the router:

```bash
python -m xr_overflow.netcheck --regions eu-central-1,eu-north-1 --table xr-overflow-state --table-region eu-central-1
```

For each Region it shows the host name the router will use and its addresses (private or public),
whether port 443 connects, and whether one signed call reaches the API. The call names an endpoint
that does not exist, so nothing runs. `scripts/check.sh` checks that each Transit Gateway exists.

Tested in the sandbox ([test report, round 11](docs/test-report.md)):

| Caller | eu-central-1 (own Region) | eu-north-1 | Other HTTPS (Hugging Face, S3, STS) | Router at 50/50 |
|---|---|---|---|---|
| private VPC, standard names | private endpoint, reached | public address, **timed out** | no route | 6 of 6 served at home; 2 waited 12.8 s for the timeout before the retry, then the circuit opened |
| private VPC, `endpoint_urls` | private endpoint, reached | **10.255.0.x, reached** | no route | 10 + 10 served, 0 errors |
| NAT + Network Firewall with the rule group | reached | reached | **blocked** at the TLS handshake | 10 + 10 served, 0 errors |

**A test caller: a private EKS cluster (optional).** To check the whole path before you move real
callers, `-c caller_eks=<id>` adds `XrOverflowCallerEks-<id>` for a `mode = "private"` network, in
its Region and with its first CIDR:

- a VPC with no internet or NAT gateway, two private subnets, flow logs, and the interface endpoints
  a private cluster needs (EC2, ECR API and Docker, STS, EKS, EKS Auth) plus SageMaker Runtime for
  the callers' own Region, with private DNS; gateway endpoints for S3 and DynamoDB. Every endpoint
  admits only HTTPS from the VPC;
- an EKS cluster with a private-only API endpoint, access entries only (no creator admin), one
  `t3.medium` managed node, and the Pod Identity agent;
- a Pod Identity role for `default/xr-router` that may invoke the workload's endpoints and read the
  table, or, with `-c caller_eks_assume_role_arn=<invoker role>`, only assume that role in the
  inference account;
- a check image built from `infra/eks` (netcheck, then 20 router calls: these run the model) and
  the Job manifest that runs it, as the `CheckJobManifest` output.

```bash
# caller_eks_transit_gateway: your TGW in the callers' Region (the stack attaches the VPC and routes the endpoint VPCs)
# caller_eks_endpoint_urls:   the XrOverflowNet-* EndpointUrl outputs, for XR_ENDPOINT_URLS
# caller_eks_admin_principals: IAM roles given edit access to namespace default
cd infra && cdk deploy XrOverflowCallerEks-eks -c caller_eks=eks \
  -c caller_eks_transit_gateway=tgw-… \
  -c caller_eks_endpoint_urls='{"eu-north-1": "https://vpce-…"}' \
  -c caller_eks_admin_principals=arn:aws:iam::…:role/ops

# then, from a host that reaches the private API (VPN, bastion, or a Lambda in the VPC):
aws cloudformation describe-stacks --stack-name XrOverflowCallerEks-eks \
  --query "Stacks[0].Outputs[?OutputKey=='CheckJobManifest'].OutputValue" --output text | kubectl apply -f -
kubectl logs job/xr-router-check
```

It needs Docker where you run `cdk deploy`, and costs the cluster, one node and the interface
endpoints while it exists: destroy it after the check. Tested in round 12 with the cluster in a
second account: both Regions reached from the pod, 20 of 20 calls served, and with the Transit
Gateway route to the far Region removed, every call served at home.

## High availability of the controller

- **No state in the controller between polls.** Each poll reads the workload's item from DynamoDB
  (decision state: phase, timers, which Region is hunted or spilled, version), re-observes every
  endpoint in SageMaker, decides, and writes. The Lambda only caches boto3 clients and a
  "quotas checked" flag. SageMaker is the source of truth for capacity; DynamoDB for decisions.
- **Write first, then act.** The decision is written with a condition on the version read. A
  second controller that read the same version fails the write, skips the workload
  (`stale_write` metric), and changes nothing in SageMaker. Every action is safe to repeat:
  creates ignore "already exists", deletes and releases are retried until they take effect.
- **A missed poll is harmless.** The next poll picks up from the stored state.
- **If the controller stops**, routers keep the last weights for `stale_seconds` (300), then send
  100% to home. Run the controller in a Region other than the home Region, so a home Region outage
  does not take the controller with it.
- **Standby.** Run a second controller in another Region with its schedule disabled, and enable it
  if the primary Region fails: deploy the same stack there with
  `-c existing_table=true -c schedule_enabled=false` (the Region must be in the primary's
  `replica_regions`), then enable the EventBridge rule to take over. A rule you disabled by hand
  stays disabled through later `cdk deploy` runs: enabling it stays an explicit step. Do not run both at once:
  DynamoDB global tables resolve concurrent writes in different Regions by last writer wins, so the
  version check only protects writers that use the same Region's replica.
- **Router state** (in-flight counts, circuits) is per process and rebuilt in seconds.

## Run the tests

```bash
scripts/check.sh config.toml                 # everything below, in order, plus account checks and plan
python3 -m unittest discover -s tests -v    # unit tests only: Python 3.11+, stdlib only, no AWS access
```

## Deploy with CDK

`infra/` holds a CDK app (Python) that creates:

- the DynamoDB global table `xr-overflow-state` (partition key `workload_id`, point-in-time
  recovery on, deletion protection, retained if the stack is deleted), replicated to
  `replica_regions`. DynamoDB adds or removes **one replica per stack update**: when you change
  `replica_regions` by more than one Region, deploy once per added or removed Region. To delete
  the table after `cdk destroy`, turn deletion protection off in **every** replica Region, remove
  the replicas one at a time, then delete the table;
- the controller Lambda (Python 3.14, arm64, reserved concurrency 1, no retries), with your config
  bundled as `config.toml`;
- an EventBridge rule at `rate(1 minute)`;
- an IAM role generated from the config. It can describe only the configured endpoints and
  inference components. In dry-run mode it has **no** permission to change capacity. Otherwise it
  can change min capacity in the configured Regions, create endpoints, endpoint configs and models
  only under the on-demand endpoint names, and delete only those endpoints. It does not delete models
  or endpoint configs: one of each per blueprint digest stays in the account until you delete it. `iam:PassRole` is limited to the
  blueprint's execution role, passed to SageMaker.

With `-c dashboard=true` it also creates the hosted dashboard: a Cognito user pool, a private S3
bucket and CloudFront distribution for the page, and an API Gateway HTTP API with a read-only
Lambda behind a Cognito JWT authorizer ([docs/ui.md](docs/ui.md),
[docs/security.md](docs/security.md#dashboard)).

The Lambda bundle includes boto3 at the version pinned in `infra/requirements-lambda.txt`. The
boto3 in the Lambda Python runtime did not know `ProductionVariant.InstancePools` in November 2026.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r infra/requirements.txt
cp config.example.toml config.toml        # then edit it
cd infra
cdk bootstrap                             # once per account and Region
cdk deploy -c replica_regions=us-east-1   # dry run by default; add the Regions where routers run
```

The stack deploys to the account and Region of your AWS profile. Context options: `config`
(path relative to the repository root, default `config.toml`), `dry_run` (default `true`),
`replica_regions`, `table_name`, `skip_validation`, and for the dashboard `dashboard` (default
`false`), `dashboard_mfa` (`required`, `optional` or `off`; default `required`),
`dashboard_domain_prefix` and `dashboard_router_metrics_region`, and for production
`scoped_scaling`, `dashboard_waf`, `dashboard_allowed_cidrs`, `dashboard_access_logs`,
`dashboard_domain_name` and `dashboard_certificate_arn`
([docs/path-to-production.md](docs/path-to-production.md), [docs/ui.md](docs/ui.md)), and for
networks `caller_network`, `caller_eks` and `private_controller`.

**A controller with no internet path (optional).** Add a `[controller_network]` table (`region`
= the stack's Region, `cidr`, `transit_gateways` for that Region and every other workload Region,
optional `endpoint_vpc_cidrs`), deploy `XrOverflowCtlNet-*` with `-c private_controller=true -c
controller_endpoints_only=true`, then the controller with `-c private_controller=true -c
controller_service_urls=…`. The Lambda then runs in a VPC with no internet or NAT gateway and reaches
each Region's SageMaker, Application Auto Scaling, CloudWatch and Service Quotas through interface
endpoints over your Transit Gateways, with no Route 53 zone. Design, cost and test results:
[docs/security.md](docs/security.md#network-path).

Every config change needs a redeploy because
the config is bundled with the function. Watch the `XrOverflow` CloudWatch namespace in dry-run mode
first, then redeploy with `-c dry_run=false`.

### Config validation

Before synth, the CDK app checks every on-demand fallback against your account using your
credentials. It only reads. Errors stop the deploy:

| Check | Error when | Warning when |
|---|---|---|
| quota | the SageMaker quota `<type> for endpoint usage` is missing or 0 in that Region | it is below `max_instances` |
| offering | – | EC2 does not offer the type in that Region |
| image | the image is not in that Region's registry | it could not be checked |
| model | the bucket does not exist or the prefix is empty | there is no `config.json` |
| role | the execution role does not exist | it could not be checked |

The quota check matters most: SageMaker accepts `CreateEndpoint` for a type with no quota and only
fails it at the provisioning timeout, reported as insufficient capacity. Run the checks on their
own with `python -m xr_overflow.validate config.toml` (from `src/`), or skip them with
`-c skip_validation=true`. The controller repeats the quota check on its first poll and logs any
problem as a warning, because quotas can change after a deploy. Service Quotas shows the limit, not
how much of it other endpoints already use.

Synth checks, no AWS access needed: `cd infra && python -m unittest test_stack test_caller_network test_caller_eks test_controller_network -v`.

## Deploy manually

For SageMaker AI workloads only: the IAM JSON files below have no EKS or HyperPod statements, and
the CDK stack generates those from the config.

1. Create a DynamoDB table `xr-overflow-state` with partition key `workload_id` (String).
2. Package `src/xr_overflow/` plus your `config.toml` and boto3 at the version pinned in
   `infra/requirements-lambda.txt` (`pip install --target`), and create a Python 3.14 Lambda
   function with handler `xr_overflow.handler.handler`.
3. Set `XR_TABLE=xr-overflow-state`. The handler defaults to dry run; set `XR_DRY_RUN=false` to go
   live (step 6).
4. Attach `iam/controller-policy-dry-run.json` (read-only: describe, list, metrics and the table)
   while in dry run, and `iam/controller-policy.json` for live mode, plus
   `AWSLambdaBasicExecutionRole` for logs. In both, replace `ACCOUNT_ID`, `CONTROLLER_REGION`, the
   example endpoint and inference component names and Regions with yours; in the live policy also
   `ON_DEMAND_NAME`, `ON_DEMAND_REGION` and `EXECUTION_ROLE_ARN`, or remove the on-demand statements
   if you have no on-demand fallback. Application Auto
   Scaling checks that the caller of `RegisterScalableTarget` also holds
   `sagemaker:UpdateInferenceComponentRuntimeConfig` and the CloudWatch alarm permissions. The
   SageMaker check has no resource, so that grant is on `*` within the Region list. Alarm writes
   are limited to `alarm:TargetTracking-*`, the alarms Application Auto Scaling creates.
   The JSON covers cold fallbacks and one on-demand endpoint without a blueprint VPC, network
   isolation, `scaling_metric` or `per_copy_capacity_by_type`; for those, use the CDK stack, which
   generates the statements from your config.
5. Set reserved concurrency to **1**, then add an EventBridge schedule `rate(1 minute)`.
6. Watch the `XrOverflow` CloudWatch namespace (`spill_open`, `overflow_share`, `hunting_regions`,
   `hunt_timeout`, `no_fallback_candidates`, `workload_error`), then attach the live policy and set
   `XR_DRY_RUN=false`. With the
   saturation signal it also publishes `demand`, `capacity_home` and `capacity_total`, and
   `home_unhealthy` with `[workloads.health]`, and
   `running_units` per Region (dimensions `Workload`, `Region`). `overflow_share` is everything
   not sent home, across all overflow Regions.

Prerequisites in every fallback Region: the service quota for each instance type in its Instance
Pool has been raised. For cold fallbacks, the endpoint and inference component exist with the same
model and container, and the autoscaling policy is registered. For on-demand fallbacks, the image
and the model files are in that Region (`{region}` in the blueprint).

## Limitations and trade-offs

- **A second Region is a second chance at capacity, not an assurance of capacity.** Shortages of a GPU family are
  often correlated across Regions. For capacity that must be there at all times, use a capacity
  reservation in the home Region. Mixing instance families across Regions helps more than adding Regions.
- **Cold and on-demand standbys take minutes.** In our tests an on-demand SageMaker AI endpoint
  served 7 to 10 minutes after the hunt began when capacity was available, and waking a cold
  inference component was not faster. On EKS a pod on a new GPU node was Ready in about 2.5 to 7
  minutes, depending on the image, the weights and a kernel cache ([docs/eks.md](docs/eks.md)).
  Requests during that window still depend on the home Region. Keep one warm fallback
  (`min = 1`) if you cannot accept that, at the cost of an instance that runs all the time.
- **No lazy image loading for SageMaker AI endpoints.** The vLLM DLCs also come with a `-soci` tag (Seekable OCI,
  which starts a container before the whole image is pulled). `CreateModel` rejects it for
  endpoints: `Unsupported manifest media type application/vnd.oci.image.index.v1+json`. AWS
  documents SOCI for SageMaker Studio, [training jobs](https://docs.aws.amazon.com/sagemaker/latest/dg/train-soci-indexed-images.html)
  and [processing jobs](https://docs.aws.amazon.com/sagemaker/latest/dg/processing-job-soci-indexed-images.html),
  not for hosting. The 10 GB
  image pull stays in every cold and on-demand start (round 12 of the test report).
- **A SageMaker AI endpoint cannot start empty.** `CreateEndpointConfig` requires `InitialInstanceCount >= 1`
  even with `MinInstanceCount = 0`, so creating a cold fallback needs capacity once.
- **An abandoned SageMaker AI create keeps running until it settles.** `DeleteEndpoint` is rejected
  while an endpoint is `Creating`. If the hunt ends first, the endpoint is billed until it is `InService` or
  `Failed` and the controller's retry deletes it.
- **Closing can be premature without the saturation signal.** Once traffic spills, the home Region
  looks healthier. `cooldown_minutes` and `clean_windows` damp flapping. With
  `[workloads.saturation]`, demand includes the overflow's load, so this does not happen.
- **The instance cap is per config.** `[limits] max_total_instances` covers the workloads of one
  controller deployment. Several deployments in one account each have their own cap, and the
  account's SageMaker quotas are the shared backstop: the controller cannot change them, and
  SageMaker refuses anything above them.
- **`per_copy_capacity` must be right.** Utilization, the overflow share and growth all depend on it.
  Measure it with `xr_overflow.capacity` for each model, container setting and instance type (on
  EKS and HyperPod, with a load tool against one replica: [docs/eks.md](docs/eks.md#tooling)).
- **Workloads do not coordinate.** Two workloads hunting the same instance type in the same Region
  compete for it.
- **Polling, not events.** Application Auto Scaling has no push event for failed activities, so
  detection lags by up to one poll interval. A trigger metric adds CloudWatch's own delay (about 1–2
  minutes for 60-second metrics).
- **Data transfer.** Requests served cross-Region incur inter-Region data transfer charges.
- **Error failover is statistical, not per request.** A request that fails on the model is not
  retried unless you opt in (`retry_model_errors`, for idempotent work): the model may have run it.
  The routers move the Region's share once its failure rate stands out (seconds, per process) and the
  controller follows with the weights (`[workloads.health]`, 1–3 minutes); a probe share keeps testing
  the Region, so a few percent of requests still reach it while it fails.
- **Accounts.** SageMaker AI endpoints must be in the controller's account. EKS and HyperPod
  clusters can be in another account (`role_arn` on the endpoint entry).
- **Clusters are not created on demand.** On EKS and HyperPod, on-demand means a Deployment on a
  cluster that already exists ([docs/eks.md](docs/eks.md#limits)).

## Security

[docs/security.md](docs/security.md) describes what runs where, the network path, data, permissions,
the hosted dashboard's exposure, scanner exceptions and scan results.
[docs/threat-model.md](docs/threat-model.md) lists the assets, trust boundaries and threats with the
mitigation for each and what is left to you. To report a security issue, see
[CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications).

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file. Third-party dependencies and the container images the manifests name are listed in [THIRD-PARTY-LICENSES](THIRD-PARTY-LICENSES).
