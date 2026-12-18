# Configuration

Every config key: defaults, endpoints, the blueprint, signals, growth and the instance cap. EKS and HyperPod keys are in [eks.md](eks.md#configuration). Back to the [README](../README.md).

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
an EKS or HyperPod entry (`kind = "eks"`) has its own keys, listed in [docs/eks.md](eks.md#configuration):

| Key | Meaning |
|---|---|
| `name` | endpoint name |
| `variant` | production variant (default `AllTraffic`); scaling target is `DesiredInstanceCount` |
| `inference_component` | use instead of `variant` to scale `DesiredCopyCount`; **required for `min = 0`** (scale to zero) |
| `min` | `>= 1` = warm, left as is; `0` = cold, pre-warmed on demand. Default `0` with `inference_component`, `1` otherwise |
| `on_demand` | `true` = created when hunted, deleted when released; `name` is at most 54 characters; not for the home Region |
| `instance_types` | on-demand only: overrides the blueprint's list for this Region |
| `ml_reservation_arn` | on-demand only: an ML capacity reservation (SageMaker Capacity Reservation or training plan) the instances launch into, and nowhere else (`capacity-reservations-only`); one instance type |
| `kind` | `sagemaker` (default) or `eks`: a Deployment on an EKS or SageMaker HyperPod cluster in that Region, with `cluster`, `namespace`, `deployment`, `url`, `auth` and optional `node_pool`, `role_arn`, `hyperpod`; on-demand ones need `[workloads.eks_blueprint]` (`manifest`, `max_replicas`, `model` or `model_s3` for the weights). See [docs/eks.md](eks.md) |

Fallback preference follows the order of the endpoint tables after the home Region. A workload may mix
kinds (a SageMaker home with an EKS standby, or the reverse).

### Blueprint (needed for on-demand SageMaker AI endpoints)

`[workloads.blueprint]` describes how to build an on-demand SageMaker AI endpoint (on EKS,
`[workloads.eks_blueprint]` names a Deployment manifest instead: [docs/eks.md](eks.md#configuration)). `{region}` in `image` and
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
  Runtime API ([docs/migrating.md](migrating.md)).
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
vLLM's running and waiting requests per ready replica ([docs/eks.md](eks.md)); on SageMaker AI it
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
