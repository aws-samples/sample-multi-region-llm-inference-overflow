# How it works

The controller's loop, standby kinds, the state machine, the safety rules and high availability. Back to the [README](../README.md).

## How it works

Diagrams: [architecture](architecture-1-architecture.png), [state machine](architecture-2-controller-state-machine.png), [tested scenarios](architecture-3-scenarios-tested.png), [controller HA](architecture-4-controller-high-availability.png), [networking](architecture-5-networking.png) (no VPC, VPC per Region, network isolation, and how callers reach each Region). Source: `docs/architecture.drawio`. To re-render the PNGs: `npm install playwright && npx playwright install chromium`, then `node docs/render-drawio.js docs/architecture.drawio docs architecture` (headless Chromium with the draw.io viewer script from `viewer.diagrams.net`, so it needs internet access).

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
call it a *fallback* (for example `no_fallback_candidates`); these pages use both for the same thing.

Standby kinds, set per endpoint entry (per platform in [Three platforms, one controller](../README.md#three-platforms-one-controller)):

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
home as unobservable and changes nothing. Compare with the routers' outlier detection ([router.md](router.md)): the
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
