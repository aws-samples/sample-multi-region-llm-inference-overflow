# Cheatsheet

One page of everything: what the parts are, the commands, the config keys with their defaults, the
deploy options and the numbers measured in the sandbox. Details are in the [README](../README.md).

## The parts

| Part | Where | What it does |
|---|---|---|
| Controller | Lambda, one Region, every minute (`infra/`, `src/xr_overflow/controller.py`) | Observes every endpoint of every workload, decides, writes one routing item per workload. Pre-warms, creates, grows and deletes fallbacks in live mode |
| State table | DynamoDB global table `xr-overflow-state` | One item per workload: phase, weights, serving Regions, targets, `updated_at`. Replicate it where routers run |
| Router | In your application's process | Reads the item, picks a Region by weight, retries once elsewhere only if the model did not run. Python `src/xr_overflow/router.py`, TypeScript `clients/typescript`, Java `clients/java` |
| Dashboard | Local `127.0.0.1:8765`, or hosted (CloudFront + Cognito) | Read only: phase, weights, utilization, endpoints, decisions, network |

**Fallback kinds**, per Region:

| Kind | Config | Cost while idle | Time to serve (measured) |
|---|---|---|---|
| Warm | `min = 1` (or more) | the instances, 24/7 | immediate |
| Cold | `inference_component`, `min = 0` | none once scaled in | ~10 min on g7 (3 wakes), ~20 min on g6e (1 wake) |
| On-demand | `on_demand = true` + `[workloads.blueprint]` | none | 7–10 min when an instance is found at once |

**Phases:** `CLOSED` (100% home) → `HUNTING` (bringing up a fallback) → `SPILLING` (ramped share to
the overflow) → `DRAINING` (overflow at 0, kept for `drain_minutes`) → `CLOSED`.

## Commands

All read-only in AWS unless marked. Run from the repository root with `PYTHONPATH=src`.

| Command | What |
|---|---|
| `python -m xr_overflow.onboard` | Interactive questions → `config.toml` (reads your home endpoint to propose values) |
| `scripts/check.sh config.toml` | Unit tests (Python, TypeScript, Java if installed; runs `npm install` and `mvn`, which download packages), CDK synth tests, config load, account checks, plan without the stored state |
| `python -m xr_overflow.validate config.toml` | Account checks: quotas, offerings, image (not an image index), model files, role, VPC, Transit Gateways |
| `python -m xr_overflow.plan config.toml [--table T --table-region R] [--json]` | What the controller sees and would do now |
| `python -m xr_overflow.capacity --region R --endpoint E [--inference-component C] --body req.json` | Measures `per_copy_capacity`. **Sends load** |
| `python -m xr_overflow.drill config.toml --workload W --region R [--keep] [--yes]` | Brings up one fallback, sends one request, removes it. **Launches an instance.** Disable the controller's rule first, or it deletes the drill endpoint as unused |
| `python -m xr_overflow.eks_access grant config.toml --role-arn <controller role>` | EKS clusters: access entry + RBAC for the controller (needs cluster-admin). **Changes the cluster** |
| `python -m xr_overflow.netcheck --regions R1,R2 [--table T --table-region R]` | From where callers run: DNS, TCP, a signed (unbilled) call per Region, the table read |
| `python -m xr_overflow.ui config.toml --table-region R [--port 8765] [--refresh 15]` | Local dashboard on 127.0.0.1 |
| `cd infra && cdk deploy [-c …]` | Deploy (see options below). Dry run by default |

## Config (`config.toml`)

### `[defaults]` (any key can also be set per workload)

| Key | Default | Meaning |
|---|---|---|
| `stall_minutes` | 4 | home Desired > Current this long opens a hunt |
| `hunt_parallelism` | 2 | cold Regions pre-warmed at the same time |
| `hunt_timeout_minutes` | 15 | give up on a hunting batch, try the next |
| `ramp` | `[0.2, 0.5]` | overflow share steps, one per poll while home stays stalled |
| `cooldown_minutes` | 15 | minimum time spill stays open |
| `clean_windows` | 2 | healthy home polls needed before closing |
| `drain_minutes` | 5 | overflow keeps capacity this long after its weight drops to 0 |
| `ice_lookback_minutes` | 5 | failed scaling activities younger than this count as capacity errors |
| `down_minutes` | 2 | home with no running capacity this long → 100% overflow |
| `unobservable_minutes` | 5 | home unreadable this long counts as down (0 = off) |
| `max_overflow_regions` | 1 | with saturation: Regions serving overflow at once (ignored without saturation); serving warm fallbacks join first, then cold or on-demand ones are hunted |
| `grow_timeout_minutes` | 20 | backstop: an instance-count increase not running after this long counts as failed |

### `[[workloads]]`

| Key | Meaning |
|---|---|
| `id` | names the routing item; the router's first argument |
| `home` | home Region (must be in `allowed_regions`) |
| `allowed_regions` | data residency: every endpoint Region must be listed |
| `model_version` | optional: fallbacks are used only with tag `xr:model-version` = this |
| `[workloads.endpoints.<region>]` | `name`, `variant` or `inference_component`, `min` (default 0 with `inference_component`, else 1), `on_demand`, `instance_types` (on-demand only). Table order = fallback preference |

### `[workloads.blueprint]` (on-demand fallbacks)

| Key | Default | Meaning |
|---|---|---|
| `image` | – | ECR image URI, `{region}` replaced. Single-manifest tag (no DLC `-soci` tags) |
| `execution_role_arn` | – | role SageMaker uses to pull the image and read the model |
| `model_data` | none | S3 prefix ending in `/`, `{region}` replaced |
| `environment` | `{}` | container variables |
| `instance_types` | – | up to 5, priority order; more than one = Instance Pool |
| `inference_ami_version` | none | e.g. `al2023-ami-sagemaker-inference-gpu-4-1` for CUDA 13 |
| `provision_timeout_seconds` | 600 | 300–3600: instance search before the create fails |
| `startup_timeout_seconds` | 1200 | 60–3600: model download and health check |
| `max_instances` | 2 | 1–100: most instances an on-demand endpoint may grow to |
| `scaling_metric`, `scaling_target` | none | let Application Auto Scaling grow it instead of the controller |
| `network_isolation` | `false` | container with no network at all (use with `model_data`) |
| `[workloads.blueprint.vpc.<region>]` | none | `subnets`, `security_group_ids`; all on-demand Regions or none |

### Signals (optional)

| Table | Keys (defaults) | Use |
|---|---|---|
| `[workloads.trigger]` | `namespace`, `metric`, `threshold` (required), `dimensions`, `stat` `Average`, `period` 60, `comparison` `>=` (`>`, `>=`, `<`, `<=`), `region` home | any CloudWatch metric past its threshold for `stall_minutes` opens a hunt (e.g. router `RequestLatency` p90) |
| `[workloads.saturation]` | `per_copy_capacity` (required), `prewarm_at` 0.7, `spill_at` 0.9, `close_at` 0.6, `window_seconds` 60 (10–600), `max_share` 1.0, `max_step` 0.3, `per_copy_capacity_by_type`. Thresholds, `max_share` and `max_step` in (0, 1.5], `close_at < prewarm_at <= spill_at`, `max_share <= 1` | utilization from SageMaker's 10 s concurrency metrics: pre-warm, spill and close on demand, grow and add Regions |

### Account-wide and networks

| Table | Keys | Use |
|---|---|---|
| `[limits]` | `max_total_instances` | cap on instances or copies the controller runs (alarm `AtInstanceCap`) |
| `[[caller_networks]]` | `id`, `region`, `mode` (`private` / `nat`), `cidrs`, `regions`, `transit_gateways`, `endpoint_vpc_cidrs` (default `10.255.<n>.0/24`), `extra_domains` (nat only). Default `regions`: private, every workload Region except the callers' own; nat, every workload Region | callers with no internet path reach every Region (below) |
| `[controller_network]` | `region`, `cidr` (default `10.254.255.0/24`), `transit_gateways`, `endpoint_vpc_cidrs` (default `10.254.<n>.0/24`) | controller with no internet path (below) |

## Deploy options (`cdk deploy -c key=value`)

| Context | Default | Effect |
|---|---|---|
| `config` | `config.toml` | config file, relative to the repository root |
| `dry_run` | `true` | `false` = live: the controller may pre-warm, create, grow and delete |
| `replica_regions` | none | table replicas where routers run |
| `stack_id` | `XrOverflow` | controller stack id (the demo uses `XrOverflow-demo-controller`) |
| `table_name` | `xr-overflow-state` | state table |
| `table_removal` | `retain` | `destroy` deletes the table with the stack and turns off its deletion protection (the demo); `retain` keeps it |
| `schedule_enabled` | `true` | `false` deploys the controller with its schedule off (standby) |
| `existing_table` | `false` | `true` references the table replica instead of creating the table (standby) |
| `skip_validation` | `false` | skip the account checks at synth |
| `scoped_scaling` | `false` | Auto Scaling grants only on targets tagged `xr:managed-by=xr-overflow` |
| `dashboard` | `false` | hosted dashboard (CloudFront, S3, API Gateway, Lambda, Cognito) |
| `dashboard_mfa` | `required` | `optional` or `off` |
| `dashboard_waf`, `dashboard_allowed_cidrs`, `dashboard_access_logs` | off | WAF managed rules + rate limit, IP allow list, CloudFront logs |
| `dashboard_domain_name` + `dashboard_certificate_arn` | none | custom domain, TLS 1.2 minimum |
| `dashboard_domain_prefix`, `dashboard_router_metrics_region` | derived | Cognito domain prefix; where router metrics are |
| `caller_network` | `false` | also define `XrOverflowNet-<id>-<region>` (private) and `XrOverflowEgress-<id>` (nat) |
| `caller_eks` | none | `<caller network id>`: private EKS test caller `XrOverflowCallerEks-<id>` (needs Docker). With `caller_eks_transit_gateway`, `caller_eks_endpoint_urls`, `caller_eks_assume_role_arn`, `caller_eks_admin_principals`, `caller_eks_workload` |
| `private_controller` | `false` | Lambda in a VPC with no internet path. Step 1 `controller_endpoints_only=true` (deploys `XrOverflowCtlNet-*`), step 2 `controller_service_urls=<JSON of their ServiceUrls>` |

## Router

```python
router = Router("chat-eu", table_name="xr-overflow-state", table_region="eu-central-1", max_in_flight=8)
res = router.invoke(payload, content_type="application/json")   # res.body, .region, .retried, .reason
region, chunks = router.invoke_stream(payload)                   # slot held until the stream ends
```

| Option (Python / TypeScript / Java) | Default | Meaning |
|---|---|---|
| `refresh_seconds` / `refreshSeconds` | 10 | item re-read on the first request after this |
| `stale_seconds` / `staleSeconds` | 300 | older item → 100% home |
| `max_in_flight` / `maxInFlight` | none | per Region per process; full → spill instead of queueing |
| `breaker_failures`, `breaker_seconds` / `breakerFailures`, `breakerSeconds` | 3, 30 | consecutive connection, read-timeout or 5xx failures open a Region's circuit; overload neither counts nor resets; after `breaker_seconds` one probe request decides (half-open) |
| `outlier_window_seconds`, `outlier_min_requests`, `outlier_rate`, `outlier_gap`, `outlier_probe_share`, `outlier_slow_seconds` / camelCase | 60, 20, 0.2, 0.15, 0.05, none | a Region failing at ≥ rate and ≥ gap above the healthiest other Region (min requests in the window) keeps the probe share of its weight, the rest goes to the other serving Regions; doubles back per clear window; 0 disables |
| `retry_model_errors` / `retryModelErrors` | false | also retry a `ModelError` 5xx once elsewhere (idempotent workloads only) |
| `default_targets` + `default_home` / `defaultTargets` + `defaultHome` / Java `defaults(home, targets)` | none | used only when no routing item was ever read (table unreachable from the start, or no item): 100% home |
| `session` / `credentials` / `credentialsProvider` | default chain | e.g. the inference account's invoker role |
| `endpoint_urls` / `endpointUrls` | `XR_ENDPOINT_URLS` | per-Region interface endpoint URLs (private callers) |
| `metrics_namespace`, `metrics_region`, `metrics_interval` / `metricsNamespace`, `metricsRegion`, `metricsIntervalSeconds` | off, table Region, 60 s | publish `RequestLatency`, `TimeToFirstByte`, `Requests`, `Shed`, `Errors`, `Retries`, `OutlierShift`, `CircuitOpen`, `OutlierActive` |
| `metrics_client` / `metricsSink` | CloudWatch client in `metrics_region` | Python: the CloudWatch client to send with; TypeScript and Java: a function that receives each batch of metric data instead |

**Retried once elsewhere** (the model did not run): throttling, `ModelNotReadyException`,
`ServiceUnavailable`, `InternalDependencyException`, connection and connect-timeout errors,
`ModelError` 429/503, `ValidationError` "no capacity". **Not retried:** read timeouts, other
`ModelError`, other `ValidationError`.

IAM for callers: `dynamodb:GetItem` on the table, `sagemaker:InvokeEndpoint`
(`…WithResponseStream` if streaming) on every Region's endpoints. Cross-account from EKS Pod
Identity: `sts:AssumeRole` **and** `sts:TagSession`, and a `region` in the profile.

## Networks at a glance

| Situation | What to use |
|---|---|
| Callers have internet or NAT | nothing to add |
| Callers have NAT, egress must be restricted | `[[caller_networks]] mode = "nat"`: Network Firewall allow list |
| Callers have no internet path | `mode = "private"`: per Region an interface endpoint VPC on your Transit Gateway; router uses `XR_ENDPOINT_URLS` (no Route 53) |
| Container must reach your VPC | `[workloads.blueprint.vpc.<region>]` |
| Container must have no network | `network_isolation = true` |
| Controller must have no internet path | `[controller_network]` + `-c private_controller=true` |

Cross-Region PrivateLink does not support SageMaker Runtime or DynamoDB today, hence the Transit
Gateway designs.

## Numbers from the sandbox

| What | Measured |
|---|---|
| On-demand create to serving, capacity available | 7–10 min (g7.2xlarge 8–9 min in 5 of 5 Regions) |
| Create that finds no capacity, no timeout set | fails after ~31 min (600 s timeout by default now) |
| Cold wake (min 0 → 1) | 579–583 s on g7 (3 wakes); 1215 s on g6e (1 wake) |
| Router requests lost, round 1 scenarios | 0 of 9,045 (S1, S2, S3, S5, S6) |
| Private caller, endpoint URLs | 10 + 10 served at 50/50; far Region cut: all served at home |
| Private controller poll | 1.2–1.4 s; one Region unreachable: 4.5–16.7 s |
| SOCI (`-soci`) DLC tags | rejected by `CreateModel` for endpoints |
| Router overhead vs plain SDK | no measurable difference (p50 ±1.3 ms); CPU 0.3–5.3 µs per request |
| Cross-Region distance from eu-west-1 | +21 ms to eu-central-1, +68 ms to us-east-1 per request |

## Limits worth remembering

- Fallbacks take minutes; requests in that window depend on home. Keep one warm fallback if you
  can't accept that.
- An endpoint cannot start empty, and a `Creating` endpoint cannot be deleted.
- Routers only route if your application calls them: plain `invoke_endpoint` keeps going home.
- In-flight counts and circuits are per process.
- Endpoints must be in the controller's account; callers may be anywhere.
- Cross-Region traffic is billed as inter-Region data transfer.

## Where to read more

[README](../README.md) · [migrating to the router](migrating.md) · [security](security.md) ·
[path to production](path-to-production.md) · [dashboard](ui.md) · [latency](latency.md) · [with the Inference Router](inference-router.md) · [test report](test-report.md) ·
diagrams: [architecture](architecture-1-architecture.png),
[state machine](architecture-2-controller-state-machine.png),
[scenarios](architecture-3-scenarios-tested.png), [HA](architecture-4-controller-high-availability.png),
[networking](architecture-5-networking.png)
