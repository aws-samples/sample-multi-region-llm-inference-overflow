# Path to production

This sample is not production-ready as it stands. This page describes a production layout that
limits what the controller's role can reach, and the stages to get there. Items marked
**untested** were not run in our tests; check them in a non-production account first.

## Why a dedicated account

In live mode, the controller's role still needs a few write permissions on `Resource: "*"`,
limited to the configured Regions (see [security.md](security.md#permissions)). Each was tested in
the sandbox on real SageMaker targets:

| Permission on `*` | Why it cannot be narrower | What a misused role could do in those Regions |
|---|---|---|
| `application-autoscaling:RegisterScalableTarget`, `DeregisterScalableTarget`, `PutScalingPolicy` | Scalable-target ARNs contain a generated ID, so a policy cannot name them in advance. | Without `scoped_scaling`: change the scaling of any Application Auto Scaling target, of any service. With it: only targets tagged `xr:managed-by=xr-overflow` (below). |
| `sagemaker:UpdateInferenceComponentRuntimeConfig` (only with cold fallbacks) | Application Auto Scaling checks it on the caller with no resource. Grants scoped to the component's ARN, or conditioned on its tag, both failed the check, tagged or not. Only the Region condition is evaluated. | Change the copy count of any inference component. |

The CloudWatch permissions that the same check needs are narrower: `PutMetricAlarm` and
`DeleteAlarms` only on `alarm:TargetTracking-*`, the names of the alarms Application Auto Scaling
creates. A write to any other alarm was refused. A per-target name pattern
(`TargetTracking-<resource id>-*`) is not enough for the check, so a misused role could still
change the target-tracking alarms of other workloads. `DescribeAlarms` stays on `*`; it is
read-only and fails the check when narrowed. For on-demand endpoints, the check's
`DescribeEndpointConfig` and `UpdateEndpointWeightsAndCapacities` are scoped to the configured
endpoints and their configs; a call on another endpoint was refused.

**So the fix is to put the endpoints in their own account.** Tag scoping blocks changes to
scaling targets the controller does not own, but the inference-component permission and the
target-tracking alarms cannot be scoped. In a dedicated account they can only reach this
workload, because nothing else runs there.

## Target layout

```
Caller accounts (one per service, any Region)
   app + router library ── sts:AssumeRole ──┐
   no internet path? [[caller_networks]]:     │
     private: endpoint VPCs on your TGW       │
     nat:     firewall allow list             ▼
Inference account (only this workload's endpoints, all its Regions)
   ├─ invoker role:     sagemaker:InvokeEndpoint* on the workload's endpoints,
   │                    dynamodb:GetItem on the state table
   ├─ controller stack: Lambda + schedule + controller role (in a non-home Region)
   │                    optional read-only dashboard: CloudFront + Cognito + API Gateway
   ├─ state table:      DynamoDB global table, replicas where callers run
   └─ endpoints:        home + warm / cold / on-demand fallbacks, Instance Pools
```

- **One inference account per workload, or per group of workloads you are willing to let share an
  account boundary.** The single-account rule still applies: the controller and the endpoints it
  manages are in the same account.
- **Callers stay in their own accounts.** SageMaker endpoints have no resource-based policy, so
  callers reach them by assuming an invoker role in the inference account and passing that session
  to `Router(session=...)`, which builds its SageMaker runtime, DynamoDB and CloudWatch clients
  from it (tested from a separate invoker role in round 7).
- **The state table** can stay in the inference account, read through the same invoker role.

## Permissions in the inference account

1. **Controller role:** deploy with `-c scoped_scaling=true`. Application Auto Scaling grants then
   apply only to scalable targets tagged `xr:managed-by=xr-overflow`, and an explicit deny stops
   the role from tagging or untagging any target.
   - **Tag every target the controller may change** with `xr:managed-by=xr-overflow` when you
     create it: cold fallbacks' inference components, and on-demand endpoints' targets if you
     autoscale them yourself.
   - **`blueprint.scaling_metric` is rejected in this mode**, because the controller would have to
     create and tag the overflow's target. Without it, the controller sizes on-demand endpoints with
     `UpdateEndpointWeightsAndCapacities`, which is scoped to their endpoint ARNs and needs no
     scalable target.
   - **Why the role does not tag** (sandbox finding on SageMaker targets): `RegisterScalableTarget`
     with `Tags` is also authorized as `TagResource`, and both checks see the requested tag as the
     resource's tag. So no condition can tell "create my own tagged target" from "re-tag someone
     else's". A role that may tag can take over an untagged target.
2. **Home endpoint targets.** Tag them with something other than `xr-overflow`, for example
   `xr:managed-by=owner`. The scoped role then cannot touch them. It cannot touch untagged ones
   either.
3. **Account guardrails (SCP or permission boundary):**
   - deny `sagemaker:DeleteEndpoint` unless `aws:ResourceTag/xr:managed-by = xr-overflow`, so no
     principal in the account can delete the home endpoint by mistake;
   - deny actions outside the workload's `allowed_regions` (except IAM and STS), as a residency
     backstop for the config check;
   - deny `iam:PassRole` of anything but the endpoint execution role.
4. **Humans** get read-only access by default. Changes go through the CDK pipeline.
   Operators use the dashboard, either locally with a read-only role (policy in `docs/ui.md`) or
   hosted, with MFA `required` (the default). Federate the Cognito user pool with your identity
   provider rather than managing passwords in it (see Open work).
5. **Callers** in other accounts assume an invoker role with `sagemaker:InvokeEndpoint` on the
   workload's endpoints and components and `dynamodb:GetItem` on the table, and pass the session to
   `Router(session=...)`.
6. **Callers without internet access** (for example EKS clusters that only use interface
   endpoints) need a network path to every Region's SageMaker Runtime API: `[[caller_networks]]`
   ([README](private-callers.md#callers-in-a-vpc-without-internet-access)). Deploy those stacks in the
   account that owns the callers' network and Transit Gateways, which is usually not the inference
   account. Invocations still cross accounts through the invoker role: the interface endpoint only
   carries the HTTPS call. Round 12 of the [test report](test-report.md) ran this with two
   accounts: the callers' VPC, Transit Gateways and `XrOverflowNet` stack in one, the endpoints
   and state table in the other. Run `python -m xr_overflow.netcheck` from each cluster.

**Tested in the sandbox (16 November)**, with a temporary role holding exactly the stack's scoped
live statements, on real SageMaker scalable targets (an on-demand variant in eu-north-1 and the
home inference component in eu-central-1):

| # | Action by the scoped role | Result |
|---|---|---|
| 1 | create the overflow's target with `Tags` | denied (by design: the role does not tag) |
| 2–3 | update a target its owner tagged `xr-overflow`; put a scaling policy on it | allowed |
| 4–6 | update, register with `Tags`, or `TagResource` the **untagged** home target | denied |
| 7–10 | update, re-tag, register with `Tags`, or deregister the home target tagged `owner` | denied |
| 11 | deregister the owner-tagged `xr-overflow` target | allowed |

An earlier version allowed tagged creates (with `aws:RequestTag`) and denied re-tagging when the
key existed. The deny also blocked the role's own creates (`TagResource` is evaluated with the
requested tag as the resource tag), and with the deny relaxed, `TagResource` on the untagged home
target was allowed. That is why the role now does not tag.

The guardrails were checked with the IAM policy simulator, because an SCP cannot be attached in a
sandbox account: an identity policy allowing everything combined with the deny statements, as an
SCP combines with a broad role. Results: `DeleteEndpoint` was denied on untagged and
`owner`-tagged endpoints and allowed on `xr-overflow`-tagged ones. Calls outside
`allowed_regions` were denied and inside allowed. `PassRole` was denied for any role but the
endpoint execution role. Attach them as a real SCP in a test organization before relying on them.

## Things that are per account

- **Service quotas.** A new account starts with default SageMaker quotas, which may be 0 for GPU
  endpoint types. Request increases in every Region and for every instance type in the Instance
  Pools before anything else; `xr_overflow.validate` reports what is missing.
- **Capacity reservations** belong to the account that uses them. Check with your account team how
  existing reservations and Savings Plans apply to a new account in your organization.
- **Model artifacts and images** must be readable in every Region from the inference account
  (S3 bucket policies or copies, ECR replication).
- **Alarms and dashboards** move with the controller.

## Stages

| Stage | Account | What to do | Exit criteria |
|---|---|---|---|
| 1. Sandbox | any test account | `onboard`, `scripts/check.sh`, `plan`, one `drill` per fallback Region; with the saturation signal, `xr_overflow.capacity` on a test endpoint per instance type, with real requests | every fallback serves; time to serve known per Region; `per_copy_capacity` measured, not guessed |
| 2. Non-production inference account | same layout as production | deploy in **dry run**; callers on the router with `metrics_namespace="XrOverflow/Router"`; callers without internet access: `[[caller_networks]]` stacks and a clean `netcheck` from each cluster; game day: force a stall, a home loss and an overflow loss, and watch them in the dashboard | full spill and close with no failed requests; alarms fire; caller latency stays flat in the dashboard's Trends |
| 3. Production inference account, dry run | production | deploy in dry run for at least a week including a peak; move callers to the router one service at a time ([migrating.md](migrating.md)); compare `plan` and the `XrOverflow` metrics with what happened | no false spills; quotas and validator clean; every caller on the router |
| 4. Production, live | production | every caller already on the router (in dry run, [migrating.md](migrating.md)); then `cdk deploy -c dry_run=false` | the runbook below is in place |

## Runbook items to write before stage 4

- How to stop the controller: disable the schedule. Routers fall back to 100% home after
  `stale_seconds`.
- How to force traffic home now: disable the schedule, then wait `stale_seconds`, or shorten it
  in the callers.
- How to find and delete leftover on-demand endpoints: tag `xr:managed-by=xr-overflow`.
- Who is paged for `workload_error`, `hunt_timeout`, `no_fallback_candidates`, and a spill that
  stays open longer than expected.
- How to fail the controller over to the standby Region
  ([high availability](how-it-works.md#high-availability-of-the-controller)).

## Production settings, all optional

- `[limits] max_total_instances`, with an action on the `AtInstanceCap` alarm. Keep the account's
  SageMaker quotas low as well: they are the one limit that holds even if the config or the code
  is wrong.
- `-c scoped_scaling=true` (above).
- Hosted dashboard: `-c dashboard_domain_name=... -c dashboard_certificate_arn=...` (TLS 1.2),
  `-c dashboard_allowed_cidrs=...` or `-c dashboard_waf=true`, and `-c dashboard_access_logs=true`
  ([ui.md](ui.md)).

## Open work

- **Identity-provider federation for the dashboard.** Adding a SAML or OIDC provider to the user
  pool is standard Cognito. It needs a decision on how a federated user becomes an operator: map
  an IdP group claim to the `xr-overflow-operators` group, or let the API accept a configured
  claim. That decision depends on your IdP.
- **Guardrails as a real SCP** in a test organization (simulated only, above).
- **A custom domain end to end** (synthesized and unit-tested; not deployed here, because there is
  no domain in the sandbox).
