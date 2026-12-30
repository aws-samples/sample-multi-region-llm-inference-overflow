# Deploy and test

Tests, the CDK stack and its options, config validation, and a manual deploy. Back to the [README](../README.md).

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
Lambda behind a Cognito JWT authorizer ([docs/ui.md](ui.md),
[docs/security.md](security.md#dashboard)).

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
`replica_regions`, `table_name`, `skip_validation`, `stack_id` (default `XrOverflow`) and
`table_removal` (`retain`, the default, or `destroy`, which the [demo](../demo/README.md) uses), and for the dashboard `dashboard` (default
`false`), `dashboard_mfa` (`required`, `optional` or `off`; default `required`),
`dashboard_domain_prefix` and `dashboard_router_metrics_region`, and for production
`scoped_scaling`, `dashboard_waf`, `dashboard_allowed_cidrs`, `dashboard_access_logs`,
`dashboard_domain_name` and `dashboard_certificate_arn`
([docs/path-to-production.md](path-to-production.md), [docs/ui.md](ui.md)), and for
networks `caller_network`, `caller_eks` and `private_controller`.

**A controller with no internet path (optional).** Add a `[controller_network]` table (`region`
= the stack's Region, `cidr`, `transit_gateways` for that Region and every other workload Region,
optional `endpoint_vpc_cidrs`), deploy `XrOverflowCtlNet-*` with `-c private_controller=true -c
controller_endpoints_only=true`, then the controller with `-c private_controller=true -c
controller_service_urls=…`. The Lambda then runs in a VPC with no internet or NAT gateway and reaches
each Region's SageMaker, Application Auto Scaling, CloudWatch and Service Quotas through interface
endpoints over your Transit Gateways, with no Route 53 zone. Design, cost and test results:
[docs/security.md](security.md#network-path).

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
