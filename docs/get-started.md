# Get started with your own workloads

Every step from an empty account to a live controller, for endpoints or clusters you already run.
To see the sample work first, without an endpoint of your own, deploy the
[demo workload](../demo/README.md).

## Steps

Do these in order. Steps 1–4 change nothing in your account. Run steps 5 and 6 in a
non-production account first. The steps are the same on every platform, with two differences for
Amazon EKS and SageMaker HyperPod: write the config from `config.eks.example.toml` instead of
running onboarding (step 2), and grant the controller access to each cluster
(`python -m xr_overflow.eks_access grant`). `capacity` (step 5b) is SageMaker-only for now; check,
plan and drill work on all three ([eks.md](eks.md#tooling)).

| Step | Command | What it does | Changes your account? |
|---|---|---|---|
| 1. Install | `python3 -m venv .venv && source .venv/bin/activate && pip install -r infra/requirements.txt` | Python 3.11+, boto3, CDK libraries | no |
| 2. Configure | `PYTHONPATH=src python -m xr_overflow.onboard` | Asks every question and writes `config.toml`: home endpoint, allowed Regions (residency), fallback kind per Region, blueprint, spill signals, timings. With credentials it reads your home endpoint to propose the image, model location, role, instance types and concurrency limit. | no (read-only) |
| 3. Check | `scripts/check.sh config.toml` | Unit tests, CDK synth tests, config load, account checks (quotas, images, model files, role, and with a blueprint VPC: subnets, security groups, S3 path, role permissions), then **plan**: what the controller would decide right now, from the config and the live endpoints (without the stored state) | no AWS changes, but not offline: it runs `npm install` and `mvn test` (which download packages) when npm or Maven is installed |
| 4. Explain | `PYTHONPATH=src python -m xr_overflow.plan config.toml` | Re-run at any time: per Region what the controller sees, and what it would do | no (read-only) |
| 5. Rehearse a fallback | `PYTHONPATH=src python -m xr_overflow.drill config.toml --workload W --region R` | Brings up one standby with the controller's own code, waits until it serves, sends one request, prints the time to serve, then removes it. Proves image, model, quotas, role and request format in that Region. Disable the controller's EventBridge rule first: a live controller deletes an on-demand standby it is not using. | **yes**: launches an instance or node (usually GPU) for some minutes |
| 5b. Measure capacity (optional) | `PYTHONPATH=src python -m xr_overflow.capacity --region R --endpoint E [--inference-component C] --body request.json` | Only with `[workloads.saturation]`, and only if you have not measured it already. Ramps concurrent requests against **a test endpoint** with your model, container settings and instance type, and reports `per_copy_capacity`: the most concurrent requests one copy serves before latency rises. Onboarding (step 2) can run it for you, or just asks for the numbers you already have. See [Measuring per_copy_capacity](configuration.md#measuring-per_copy_capacity). | **sends load** to the endpoint you name (about 10–15 min) |
| 6. Deploy in dry run | `cd infra && cdk deploy -c replica_regions=<router Regions>` | Controller runs every minute but only logs capacity changes (read-only role). Watch the `XrOverflow` metrics and `plan` output for a few days, including a busy period. | yes: Lambda, table, schedule |
| 6b. Move your application to the router | code change in your application ([migrating.md](migrating.md)) | Replace `invoke_endpoint` (or the call to the cluster URL) with `Router.invoke`, one service at a time. In dry run the routing item says 100% home, so nothing changes yet; check that `res.region` is home. | your application only |
| 6c. Callers without internet access (if any) | `cd infra && cdk deploy -c caller_network=true 'XrOverflowNet-<id>-*'` or `XrOverflowEgress-<id>`, then `python -m xr_overflow.netcheck` from inside that VPC | For SageMaker endpoints, per Region, an interface endpoint on your Transit Gateway (`mode = "private"`), or a firewall allow list for your NAT gateway (`mode = "nat"`). Optional: `-c caller_eks=<id>` adds a private EKS test caller that runs the check as a pod. See [Callers in a VPC without internet access](private-callers.md#callers-in-a-vpc-without-internet-access). | yes: VPCs and endpoints, or one firewall rule group; the test caller adds a cluster and a node |
| 7. Go live | `cd infra && cdk deploy -c dry_run=false` | The controller may now pre-warm, create and delete standbys | yes |
| Operate | `PYTHONPATH=src python -m xr_overflow.ui config.toml --table-region R` | Read-only dashboard on http://127.0.0.1:8765: phase, weights, utilization, every Region's endpoint, what the controller would do now, its metrics and recent decisions. See [ui.md](ui.md). Add `-c dashboard=true` to the deploy to host it behind CloudFront and Amazon Cognito sign-in (admin-created users, an operators group, MFA required by default: `-c dashboard_mfa=optional` or `off` to relax). | no (read-only) |

## Before step 7 in production

- **Alarms:** alarm on the AWS Lambda function's `Errors`, `XrOverflow` `workload_error`, `hunt_timeout`, `no_fallback_candidates` and `spill_open`.
- **Placement:** run the controller in a Region other than the home Region (see [High availability](how-it-works.md#high-availability-of-the-controller)).
- **Account isolation:** without `-c scoped_scaling=true`, the live role can register scalable targets and scaling policies of any Application Auto Scaling target in the configured Regions, not only SageMaker ones (see [security](security.md)). Keep unrelated SageMaker workloads in other accounts.
- **Callers:** every caller of the workload must use the router before you go live ([migrating.md](migrating.md)). A caller left on the plain SDK keeps loading home during a spill. The router reads the table replica in its own Region.
- **Game day:** in the non-production account, force a stall (for example, cap the home's managed instance scaling, or its NodePool, at its current count and ask for one more copy) and watch a full spill and close.

[The test report](test-report.md) has the timings measured in our tests.

For a production layout (a dedicated inference account, tag-scoped permissions, guardrails, and the stages from sandbox to live), see [path-to-production.md](path-to-production.md).
