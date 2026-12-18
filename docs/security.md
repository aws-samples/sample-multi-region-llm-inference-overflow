# Security overview

This is sample code, not a production-ready solution. Review it against your own security
requirements before you deploy it.

The threats, the mitigation for each and the residual risks are in [threat-model.md](threat-model.md).

## What runs where

| Component | Runs in | Reachable from | Authenticates with |
|---|---|---|---|
| Controller (Lambda) | your account, one Region | nothing: invoked only by an EventBridge schedule | IAM role generated from the config |
| State table (DynamoDB global table) | your account | IAM principals you grant | IAM (SigV4) |
| Router (Python, TypeScript or Java library) | inside your callers | not a service: it opens no port | the caller's own IAM credentials |
| Test caller (optional, `-c caller_eks=<id>`) | your account: a private EKS cluster, one node | its own VPC only: private-only API endpoint, no internet or NAT gateway | IAM access entries (no creator admin); the check pod uses EKS Pod Identity |
| SageMaker endpoints | your account | `InvokeEndpoint` with IAM | IAM (SigV4) |
| Dashboard, local (`python -m xr_overflow.ui`) | the operator's machine | 127.0.0.1 only | the operator's own AWS credentials |
| Dashboard, hosted (optional, `-c dashboard=true`) | your account: CloudFront, S3, API Gateway, Lambda, Cognito | **the internet**, behind Cognito sign-in | Cognito user pool (admin-created users, operators group) |

Without the hosted dashboard, no component listens on a network port or exposes a public URL,
and every call is an AWS API call signed with SigV4. The hosted dashboard is the one exception,
described below.

## Dashboard

Both variants only read. Neither can change the controller, the table or any endpoint.

- **Local:** a Python web server bound to `127.0.0.1`, with no option to change the address. It
  accepts only `GET` and `HEAD`, rejects requests whose `Host` is not `127.0.0.1` or `localhost`
  (DNS rebinding), and sends a strict `Content-Security-Policy` and no CORS headers. From another
  machine, use an SSH tunnel. It has no login of its own: do not expose it.
- **Hosted:** CloudFront in front of a private S3 bucket (origin access control) for the static
  page, and an API Gateway HTTP API for the data.
  - Every API route (`/api/snapshot`, `/api/decisions`, `/api/metrics`) needs a Cognito access
    token. API Gateway checks its signature, issuer, expiry and app client. The Lambda then checks
    membership of the `xr-overflow-operators` group.
  - Users are created by an administrator only (no self sign-up).
  - MFA is `required` by default. `-c dashboard_mfa=optional` or `off` relaxes it, and then a known
    password is enough to read the dashboard.
  - The Lambda role can only read: the state item, the configured endpoints and components and
    their endpoint configs, scaling activities, metrics, and the controller's log group.
  - The page shows container environment names, not their values, only their names, because they can hold
    tokens.
  - Tested in the sandbox: anonymous requests, forged tokens, and tokens from another app client of
    the same pool get `401`; a signed-in user outside the group gets `403`; the bucket refuses
    direct reads.
  - **Production options in the stack:** `dashboard_domain_name` with `dashboard_certificate_arn`
    (aliases and minimum TLS 1.2; the default `*.cloudfront.net` certificate allows older TLS),
    `dashboard_waf` (AWS managed rule groups and a per-IP rate limit), `dashboard_allowed_cidrs`
    (blocks every other address before the rules), and `dashboard_access_logs` (CloudFront
    standard logs). Tested in the sandbox: with an allow list that excluded the tester, CloudFront
    returned 403 for the page and the API; with the tester's address added, the page loaded and the
    API returned Cognito's 401. Not included: identity-provider federation, and Cognito threat
    protection (Plus feature plan). Revoking a user does not end a token already issued: it stays valid for up to
    60 minutes. See [ui.md](ui.md).

## Network path

- **Inbound: nothing.** EventBridge starts the controller through the Lambda service's `Invoke`
  API. That call is authorized by the function's resource policy, which allows only
  `events.amazonaws.com` from the stack's own rule. It reaches the function whether or not the
  function is in a VPC, and no network path leads to the function in either case.
- **Outbound: AWS API calls only**, to SageMaker, Application Auto Scaling, CloudWatch, Service
  Quotas and DynamoDB, in several Regions. Outside a VPC, Lambda sends them from an AWS-managed
  network to the public service endpoints. Traffic between AWS endpoints stays on the AWS global
  network, and every call is TLS and SigV4.
- **What a VPC adds** is network-level control, not a different path:
  - VPC endpoint policies;
  - IAM or SCP conditions such as `aws:SourceVpce` or `aws:SourceVpc`, which make the role's
    credentials useless outside your network;
  - security-group egress rules and VPC flow logs.
- **A controller with no internet path (optional, tested).** VPC interface endpoints only reach their
  own Region, and SageMaker, Application Auto Scaling and CloudWatch are not on the
  [cross-Region PrivateLink](https://docs.aws.amazon.com/vpc/latest/privatelink/aws-services-cross-region-privatelink-support.html)
  list. `[controller_network]` with `-c private_controller=true` builds the rest:
  - in the controller's Region, a VPC with no internet or NAT gateway, interface endpoints for
    `sagemaker.api`, `application-autoscaling`, `monitoring` and `servicequotas` (private DNS on), a
    DynamoDB gateway endpoint, flow logs, and the Lambda in it. Its security group has no ingress;
    egress is HTTPS only, and the route tables have no internet route;
  - per other workload Region, `XrOverflowCtlNet-<region>`: a VPC with the same four endpoints
    (private DNS off) whose security group admits HTTPS only from the controller's CIDR, attached to
    your Transit Gateway there;
  - the controller calls those Regions through the endpoints' own DNS names (`XR_SERVICE_URLS`, set
    by the stack), so no Route 53 private hosted zone is needed.

  Your side: Transit Gateways in those Regions, peered, with static routes both ways. Deploy in two
  steps:

  ```bash
  cdk deploy 'XrOverflowCtlNet-*' -c private_controller=true -c controller_endpoints_only=true
  cdk deploy XrOverflow -c private_controller=true \
      -c controller_service_urls='{"<region>": <ServiceUrls output of XrOverflowCtlNet-<region>>, ...}'
  ```

  Cost: 4 interface endpoints in 2 Availability Zones per Region, plus Transit Gateway attachments
  and peering. For 5 Regions that is 40 endpoint-AZs, on the order of $300 a month at us-east-1
  prices before Transit Gateway and data processing. Prefer it only if your policy requires private
  connectivity. A NAT gateway in a controller VPC is the simpler option, and that traffic also does
  not leave the AWS network. Tested in round 13 of the [test report](test-report.md): polls took
  1.3–1.4 s through the endpoints; with the route to the other Region's endpoint VPC removed, each
  poll logged the failed observation and kept serving from home.
- **Routers** carry the inference payloads, so the same choices apply to them. A caller's VPC can
  reach its own Region's `sagemaker.runtime` endpoint privately. For the other Regions,
  `[[caller_networks]]` deploys one of two patterns (tested; see the README section
  [Callers in a VPC without internet access](private-callers.md#callers-in-a-vpc-without-internet-access)):
  - `mode = "private"`: per Region, a VPC with **no internet or NAT gateway**, VPC flow logs, and a
    `sagemaker.runtime` interface endpoint whose security group admits **only TCP 443 from the
    configured caller CIDRs**, which the config accepts only as private IPv4 ranges (not
    `0.0.0.0/0`). It is reached only over your Transit Gateway. Private DNS is off, so the router
    uses the endpoint's own DNS name instead of a Route 53 private hosted zone. That name is public
    DNS but resolves to private addresses: knowing it gives no network path, and every call is still
    SigV4 and IAM.
  - `mode = "nat"`: an AWS Network Firewall rule group that allows outbound TLS and HTTP only to
    the workload Regions' SageMaker Runtime host names and DynamoDB in the callers' Region. Other
    outbound HTTPS was dropped at the TLS handshake in our test.
  - The optional test caller (`-c caller_eks=<id>`) is an EKS cluster in a VPC with no internet or
    NAT gateway. Its API endpoint is private only, and its interface endpoints and API accept only
    HTTPS from the VPC's CIDR. Access is by IAM access entries only: the stack does not give the
    deploying identity cluster admin, and `caller_eks_admin_principals` get edit rights in one
    namespace. The check pod runs as non-root with a read-only root file system and no added
    capabilities. Its Pod Identity role may invoke only the workload's endpoints and read the
    table, or only assume the invoker role you name. Kubernetes API data is envelope-encrypted by
    EKS by default (1.28 and later).

## Data

- **Inference requests and responses** go from the caller straight to a SageMaker endpoint. The
  controller does not see them, and the router keeps none of them.
- **The state table** holds routing decisions: phase, weights, Region names, endpoint names,
  timestamps. It holds no request data and no secrets.
- **Logs and metrics** hold controller decisions and endpoint names. The dashboard shows the same
  data, plus the configuration without container environment values.
- **Cross-Region traffic.** When a spill is open, requests are served in another Region. The
  config enforces residency: every endpoint Region must be in the workload's `allowed_regions`,
  or the controller refuses to load the config. Choose `allowed_regions` according to your
  data-residency obligations.
- **Model artifacts** are read by SageMaker from S3 buckets you own, using the blueprint's
  execution role.

## Permissions

The CDK stack generates the controller's IAM policy from the config:

- **Dry run** (the default): read-only. Describe the configured endpoints and inference
  components, read scaling activities and metrics, read and write the one state table.
- **Live mode** adds:
  - minimum-capacity changes, in the configured Regions only;
  - create for endpoints (`<name>`), endpoint configs and models (`<name>-<digest>`) named after
    the configured on-demand endpoints, and delete for those endpoints only. Models and endpoint
    configs are not deleted: one of each per blueprint digest accumulates in the account until you
    delete it;
  - `iam:PassRole` for the blueprint's execution role only, with
    `iam:PassedToService = sagemaker.amazonaws.com`;
  - with a blueprint VPC, `CreateModel` only with exactly the configured subnets and security
    groups of that Region (`sagemaker:VpcSubnets`, `sagemaker:VpcSecurityGroupIds`), and only with
    network isolation when it is configured (`sagemaker:NetworkIsolation`). Tested in the sandbox:
    a model without a VPC, with another subnet, with another security group, or without isolation
    was refused. With `network_isolation` and no VPC, only isolated models are allowed.
- The controller deletes or resizes only endpoints carrying its tag `xr:managed-by=xr-overflow`,
  twice over: the code reads the tags before every delete, and the IAM statement for
  `DeleteEndpoint` and `UpdateEndpointWeightsAndCapacities` carries an `aws:ResourceTag` condition
  on that tag. `AddTags` is limited to the controller's own tag keys. The IAM resources are the
  exact on-demand endpoint names; only models and endpoint configs (named `<name>-<digest>`) use a
  wildcard.
- `Resource: "*"` appears only for actions that have no resource-level permissions, for the
  Application Auto Scaling writes (`RegisterScalableTarget`, `DeregisterScalableTarget`,
  `PutScalingPolicy`: scalable-target ARNs contain a generated ID, so a policy cannot name them in
  advance), and for permissions that Application Auto Scaling checks with no resource, each
  limited with an `aws:RequestedRegion` condition. Without `-c scoped_scaling=true`, the
  Application Auto Scaling writes apply to targets of any service in those Regions. When the controller calls `RegisterScalableTarget`, Application Auto Scaling checks
  that it also holds `sagemaker:UpdateInferenceComponentRuntimeConfig` (that grant fails the check
  when scoped to the component's ARN or tag, so it is on `*`) and the CloudWatch alarm permissions
  (writes limited to `alarm:TargetTracking-*`; a write to any other alarm is refused). For
  on-demand endpoints, the check's SageMaker permissions are scoped to the configured endpoints
  and their configs. All of this was tested on real SageMaker targets
  ([test report, round 8](test-report.md)); what remains on `*` is listed in
  [path-to-production.md](path-to-production.md#why-a-dedicated-account).
- **Tag-based scoping (`-c scoped_scaling=true`, tested on SageMaker targets).** Application Auto
  Scaling grants then apply only to targets their owner tagged `xr:managed-by=xr-overflow`, and an
  explicit deny stops the role from tagging or untagging any target. `RegisterScalableTarget` with
  `Tags` is authorized as `TagResource` too, and both checks see the requested tag as the
  resource's tag. So no condition separates creating one's own tagged target from taking over an
  untagged one: the scoped role does not tag. Results and the account guardrails (checked with the
  policy simulator) are in [path-to-production.md](path-to-production.md).
- **Instance cap.** `[limits] max_total_instances` bounds what the controller runs across
  workloads (alarm `AtInstanceCap`). The controller cannot change SageMaker quotas (its only quota
  permission is `servicequotas:ListServiceQuotas`), and SageMaker refuses anything above them.

Before deploying, `cdk synth` checks quotas, images, model files and the execution role, read-only,
with your credentials (`xr_overflow.validate`).

## Deliberate scanner exceptions

These are recorded as resource metadata in the template, with the reasons below:

| Finding | Reason |
|---|---|
| Lambda not in a VPC (CKV_AWS_117, LAMBDA_INSIDE_VPC) | By default it only calls AWS APIs in several Regions and has no inbound path. `-c private_controller=true` puts it in a VPC with endpoints in every Region (above). |
| Private controller: Lambda security group egress to `0.0.0.0/0` on 443 (CKV_AWS_382), ENI permissions on `*` (AwsSolutions-IAM5) | The subnets' route tables have no internet route, so HTTPS reaches only the VPC's endpoints, the DynamoDB gateway endpoint (a prefix list that differs per Region) and the routed endpoint VPCs. `ec2:CreateNetworkInterface` and its companions have no resource-level scoping for Lambda's use; they are what `AWSLambdaVPCAccessExecutionRole` grants. |
| No Lambda dead-letter queue (CKV_AWS_116) | Invoked once a minute with no retries. A missed poll is harmless: the next poll reads the stored state and re-observes SageMaker. |
| Lambda environment not encrypted with a customer key (CKV_AWS_173) | The variables hold the table name, config file name and dry-run flag, no secrets. Lambda encrypts them at rest with an AWS managed key. |
| Log group without a customer KMS key (CKV_AWS_158, CLOUDWATCH_LOG_GROUP_ENCRYPTED) | No customer data or secrets in the logs. CloudWatch Logs encrypts at rest by default. Add a customer managed key if your policy requires one. |
| Wildcards in the IAM policy (AwsSolutions-IAM5) | See Permissions above. This includes `alarm:TargetTracking-*` per Region, which is the narrowest name Application Auto Scaling's check accepts. |
| Not the newest Lambda runtime (AwsSolutions-L1) | Pinned to the newest runtime the code was tested on, Python 3.14. |
| Dashboard bucket without access logs or versioning (CKV_AWS_18, CKV_AWS_21, AwsSolutions-S1) | It holds only the page's static HTML, CSS and JavaScript, no data. |
| Dashboard distribution without WAF, custom certificate or access logs (CKV_AWS_68/86/174/310, CKV2_AWS_32/47, AwsSolutions-CFR1 to CFR4) | Off by default; `dashboard_waf`, `dashboard_allowed_cidrs`, `dashboard_domain_name` + `dashboard_certificate_arn` and `dashboard_access_logs` turn them on. The data is behind the Cognito check at API Gateway either way. |
| Dashboard log bucket without its own access logs (CKV_AWS_18, S3_BUCKET_LOGGING_ENABLED, AwsSolutions-S1) | It receives the distribution's logs; logging it again adds nothing. It is versioned and expires logs after 365 days. |
| Caller network stacks: flow-log role on its log group's streams (AwsSolutions-IAM5), flow-log group without a customer KMS key (CKV_AWS_158, CLOUDWATCH_LOG_GROUP_ENCRYPTED), default security group (CKV2_AWS_12) | The stream names are created by VPC Flow Logs. Flow logs hold addresses and ports, no payloads. Nothing uses the default group, and the VPC has no internet or NAT gateway. The stacks were scanned with ASH on 17 November (both modes synthesized); everything else passed. |
| EKS serving stack (`infra/eks/serving`): AWS managed policies on the cluster and node roles (AwsSolutions-IAM4), no customer key for Kubernetes secrets (CKV_AWS_58), public subnets with public IPs and a route to the internet gateway (SUBNET_AUTO_ASSIGN_PUBLIC_IP_DISABLED, NO_UNRESTRICTED_ROUTE_TO_IGW, CKV_AWS_130), the model reader's object wildcard (AwsSolutions-IAM5) | The policies are the ones EKS Auto Mode documents for these roles. EKS envelope-encrypts all Kubernetes API data by default (1.28+). The public subnets hold only the NAT gateway and internet-facing load balancers; nodes use the private subnets. The reader may only read the listed model buckets, whose object names change with each model version. VPC flow logs are on. |
| Test caller: AWS managed policies on the cluster and node roles (AwsSolutions-IAM4), no customer key for Kubernetes secrets (CKV_AWS_58) | `AmazonEKSClusterPolicy`, `AmazonEKSWorkerNodePolicy`, `AmazonEKS_CNI_Policy` and `AmazonEC2ContainerRegistryPullOnly` are the documented permissions for these roles, and AWS updates them with EKS. EKS envelope-encrypts all Kubernetes API data with an AWS owned key by default; `EncryptionConfig` no longer changes what is encrypted. |
| No Cognito threat protection (AwsSolutions-COG3) | Needs the Plus feature plan. There is no self sign-up, and MFA is required by default. |

## Scan results

[ASH](https://github.com/awslabs/automated-security-helper) 3.8.0, in local mode, on the repository
files plus a template synthesized from `config.example.toml` in live mode **with every option on**
(`scoped_scaling`, the hosted dashboard with WAF allow list, CloudFront logs and a custom domain),
16 November, and again on 17 November after the round 8 IAM changes, with the same result. The
last full runs (17 November) also included both caller network stacks (`mode = "private"` and
`"nat"`), then the test caller stack (`XrOverflowCallerEks-<id>`) and the TypeScript and Java
router ports. That run first reported the Netty version that AWS SDK for Java 2.29 pulls in
(trivy, 36 CVEs in `pom.xml`); the port now uses SDK 2.59.3 (Netty 4.1.138), and trivy and
npm-audit pass. A run on 8 December added the EKS serving stack's template (`XrServing-<cluster>`, with `model_buckets`), with the same result after its exceptions were recorded. A run on 18 November added the private controller's templates (`XrOverflow`
with `-c private_controller=true` and `XrOverflowCtlNet-<region>`), with the same result. cdk-nag cannot evaluate a template whose only resource is a Network Firewall rule group
(`XrOverflowEgress-<id>`: "no plugin reports"); every other scanner evaluated it and passed:

- **Passed:** bandit, cdk-nag, cfn-guard, cfn-lint, checkov, grype, npm-audit, opengrep, semgrep,
  syft, trivy. The exceptions above are suppressed with their reasons. So are the Lambda helpers that
  aws-cdk-lib adds for `BucketDeployment` and bucket auto-delete: they run only during deploy and
  delete, and the library sets their code, runtime and managed policy. cfn-guard's
  `S3_BUCKET_SSL_REQUESTS_ONLY` is suppressed on the dashboard bucket policy because the policy
  already denies every request with `aws:SecureTransport = false`, and the rule reads every
  statement of the policy.
- **Secret detectors (detect-secrets, gitleaks): false positives only.** Every hit is in the
  synthesized templates (3 in the last run): content hashes (S3 keys of CDK assets) and CDK logical IDs or paths with
  long hash suffixes. None is in the repository.

To reproduce:

```bash
pip install git+https://github.com/awslabs/automated-security-helper.git@v3.8.0
ash dependencies install
# dashboard_allowed_cidrs needs the WAF for CloudFront, which exists only in us-east-1: synth there
cd infra && AWS_REGION=us-east-1 cdk synth -c config=config.example.toml -c dry_run=false -c skip_validation=true \
    -c scoped_scaling=true -c dashboard=true -c dashboard_domain_prefix=xr-example-ops \
    -c dashboard_allowed_cidrs=203.0.113.0/24 -c dashboard_access_logs=true \
    -c dashboard_domain_name=ops.example.com \
    -c dashboard_certificate_arn=arn:aws:acm:us-east-1:111122223333:certificate/example -o /tmp/synth
# copy the tracked files plus /tmp/synth/XrOverflow.template.json to a clean folder, then:
ash --mode local --source-dir <folder> --exclude-scanners cfn-nag,zizmor
```

Scan a clean copy: `infra/cdk.out` holds bundled third-party code (boto3) that produces
thousands of unrelated findings.

## Third-party components

- **Python packages:** boto3 and botocore (Apache-2.0) and PyYAML (MIT), bundled into the Lambda.
  The CDK app uses aws-cdk-lib and constructs (Apache-2.0). The full list is in
  [THIRD-PARTY-LICENSES](../THIRD-PARTY-LICENSES).
- **Router ports:** the AWS SDK for JavaScript v3 (Apache-2.0) and TypeScript (Apache-2.0, build
  only); the AWS SDK for Java 2.x (Apache-2.0), with Netty and Apache HttpClient (Apache-2.0), and
  JUnit 5 (EPL-2.0, tests only).
- **Test caller image:** `public.ecr.aws/docker/library/python:3.12-slim` (Debian packages and
  CPython under their own licenses) with boto3.
- **Not distributed with the sample:** the container images (an AWS Deep Learning Container for
  SageMaker; `vllm/vllm-openai` and `aws-cli` in the EKS manifests, Apache-2.0) and the model. The tests used Qwen2.5-7B-Instruct (Apache-2.0) from Hugging Face. Users choose and
  download their own model.
- `docs/render-drawio.js` loads the draw.io viewer script from `viewer.diagrams.net` to render
  the diagrams. It is a documentation tool, not part of the deployed sample.
- **The dashboard page** (`src/xr_overflow/ui_static`) uses no third-party scripts, fonts or
  styles: its `Content-Security-Policy` allows only the site itself (and the Cognito domain, for
  sign-in).
