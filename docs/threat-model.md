# Threat model

This is a threat model of the sample as shipped, for a review before you deploy it. It follows the
four questions of the [Threat Modeling Manifesto](https://www.threatmodelingmanifesto.org/): what are
we working on, what can go wrong, what are we going to do about it, and did we do a good job. The
controls are described in more detail in [security.md](security.md); this page links each threat to
them.

This is sample code, for non-production usage. The mitigations below are what the sample does; the
residual risks are yours to accept or to close in your own deployment.

## What are we working on

**Purpose.** A controller watches LLM inference capacity in several AWS Regions and writes routing
weights; routers inside the callers read the weights and send each request to a Region. The serving
side is SageMaker AI real-time endpoints, SageMaker HyperPod clusters, or Amazon EKS clusters.

**Assets.**

| Asset | Why it matters |
|---|---|
| Inference requests and responses | Customer data. They go from the caller straight to a serving endpoint; the controller does not see them. |
| Routing weights (DynamoDB item) | Decide which Region serves the requests, so they decide where data is processed. |
| Controller IAM role | Can create and delete endpoints, scale clusters, and change Kubernetes Deployments in the configured Regions. |
| Model weights (S3 buckets) | The customer's model, read by SageMaker or by the EKS pods. |
| Configuration (`config.toml`) | Names the Regions allowed for each workload (data residency), the endpoints and the clusters. |
| Dashboard data | Endpoint names, decisions, metrics. No request data. |

**Trust boundaries.**

1. Callers to serving endpoints: SigV4 (SageMaker, VPC Lattice, API Gateway) or mTLS, over TLS.
2. Controller to AWS APIs and Kubernetes API servers: SigV4, and EKS access entries mapped to a
   Kubernetes RBAC group.
3. Operators to the hosted dashboard (optional): the internet, Cognito sign-in, a group check.
4. Pods to S3 for model weights (EKS, optional): EKS Pod Identity, read-only on named buckets.
5. The deployer to the account: CDK deploy with the deployer's own credentials.

**Data flows.**

```
callers ── router (in-process) ──TLS+SigV4/mTLS──▶ serving endpoint, Region A or B
              │ reads weights (SigV4)
              ▼
        DynamoDB global table ◀── controller Lambda (EventBridge, 1/min)
                                      │ SigV4: SageMaker, CloudWatch, Service Quotas, EKS
                                      └── Kubernetes API (access entry + RBAC) ── EKS / HyperPod
operators ──HTTPS──▶ CloudFront ─▶ API Gateway (Cognito JWT) ─▶ read-only Lambda   (optional)
EKS pods ── Pod Identity ──▶ S3 model bucket (read-only)                          (optional)
```

## What can go wrong, and what the sample does about it

| # | Threat (STRIDE) | Where | Mitigation in the sample | Residual risk / your decision |
|---|---|---|---|---|
| T1 | **Tampering** with the routing weights sends traffic to a Region the workload must not use | DynamoDB item | Routers use only Regions listed in the workload's `allowed_regions`; the controller refuses a config whose endpoints are outside it. Writes need IAM on the table; only the controller role writes. | Anyone you grant `dynamodb:PutItem` on the table can move traffic between allowed Regions. Keep write access to the controller role. |
| T2 | **Elevation of privilege** through the controller role | IAM | The policy is generated from the config: exact endpoint names, a tag condition (`xr:managed-by`) on deletes and resizes, `iam:PassRole` for the blueprint role only with `PassedToService`, Region conditions on actions without resource scoping. Dry run is the default and read-only. | Some Application Auto Scaling actions have no resource-level permissions and stay on `*` within the configured Regions; `-c scoped_scaling=true` narrows them by tag. See [path-to-production.md](path-to-production.md). |
| T3 | **Elevation of privilege** in a Kubernetes cluster | EKS, HyperPod | The controller's access entry maps to a group bound by `k8s/rbac.yaml`: read cluster-wide; write only Deployments, Services, scale subresources and ScaledObjects in the configured namespaces; patch NodePools. It deletes or resizes only objects that carry its labels. | The controller can create Deployments in its namespaces, so it can run a pod there. Keep the namespaces for the model only. |
| T4 | **Information disclosure** of inference data | callers to endpoints | Requests go straight to the endpoint over TLS with SigV4 or mTLS; the controller and the table do not hold them; routers keep none. EKS entry points: VPC Lattice with IAM, internal ALB with mTLS, or API Gateway with IAM. `auth = "none"` is accepted by the config for an entry point you protect elsewhere. | An EKS entry point you configure with `auth = "none"` must be protected by the network or a gateway in front of it. The sandbox tests used open ALBs with CIDR allow lists; do not copy that shape. |
| T5 | **Information disclosure** across Regions (data residency) | spill | `allowed_regions` per workload, checked when the config loads; the dashboard shows where traffic goes. | Choosing the allowed Regions is a compliance decision. |
| T6 | **Spoofing** an operator on the hosted dashboard | dashboard | Cognito, admin-created users only, MFA required by default, JWT checked by API Gateway, group checked by the Lambda; WAF, an IP allow list and a custom domain with TLS 1.2 are options. The dashboard only reads. | Relaxing MFA (`dashboard_mfa=optional/off`) makes a known password enough. Tokens stay valid up to 60 minutes after a user is removed. |
| T7 | **Information disclosure** of secrets through the dashboard | dashboard | The page shows container environment variable names, not values. | None known. |
| T8 | **Tampering** with model weights | S3, EKS | The pod role reads only the listed buckets (Pod Identity, `s3:GetObject`/`ListBucket`). The weights stay in the account and the Region. | Write access to the model bucket is write access to what the model answers. Restrict it and consider object versioning or Object Lock. |
| T9 | **Tampering** with container images | EKS manifests | The reference manifests name public images by tag (`vllm/vllm-openai:v0.34.0`, `aws-cli:2.33.1`). | Pin images by digest or copy them to your own ECR repository with image scanning before production (round 30 used a private ECR copy). |
| T10 | **Denial of service**: the controller creates capacity without bound (cost) | controller | `[limits] max_total_instances` caps the instances it runs across workloads, with an alarm; it cannot change quotas. | Set the cap to what you are willing to pay for. |
| T11 | **Denial of service**: a bad controller decision removes capacity | controller | The controller deletes only what it created (tag and label checks), releases only after the home has served for `cooldown_minutes`, and a failed observation keeps the last weights. | Test the drill (`scripts/drill.sh`) in your account before going live. |
| T12 | **Denial of service**: a failing Region keeps receiving traffic | routers | Circuit breaker and outlier detection in each router; `[workloads.health]` in the controller. | Thresholds are defaults (20% failures over 60 s); a partial failure after a healthy minute takes about 35 s to detect. |
| T13 | **Spoofing** the controller to a Kubernetes API server | network | The controller calls the API server over TLS with the cluster's CA from `DescribeCluster` and an IAM token; EKS checks the access entry. | The reference serving stack opens the API endpoint to the CIDRs you pass (`allow_cidrs`). A Lambda outside a VPC has no fixed address: use the private controller network or a private endpoint in production. |
| T14 | **Repudiation** of controller actions | controller | Every decision is logged (CloudWatch Logs) and recorded on the dashboard; AWS API calls are in CloudTrail; Kubernetes audit logs are on in the reference serving stack. | Log retention is yours to set. |
| T15 | **Information disclosure** of the deployer's or operator's credentials | local tools | The local dashboard binds to 127.0.0.1 only and rejects other `Host` headers; tools use the caller's own credentials and store none. | None known. |

## What the sample does not cover

- Your callers' own authentication and authorization of end users.
- Network design of a production EKS cluster (private API endpoint, egress controls). The reference
  serving stack is a test shape and says so.
- Model safety (prompt injection, harmful output). The sample routes requests; it does not inspect them.
- Customer managed KMS keys for logs, the table, EKS secrets and S3. The sample uses AWS managed or
  AWS owned keys and lists each as a deliberate exception in [security.md](security.md).

## Did we do a good job

- Scanners: ASH (bandit, cdk-nag, cfn-guard, cfn-lint, checkov, detect-secrets, gitleaks, grype,
  npm-audit, opengrep, semgrep, syft, trivy) on the repository and on synthesized templates of the
  controller stack (every option on) and the EKS serving stack; gitleaks on the history. Results and
  the reasons for each suppressed finding are in [security.md](security.md).
- Live tests in sandbox accounts, including IAM denies, forged dashboard tokens and network
  isolation: [test-report.md](test-report.md).
