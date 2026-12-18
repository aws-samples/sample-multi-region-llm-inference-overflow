# Overflow for models on Amazon EKS and Amazon SageMaker HyperPod

The controller and the routers work the same way when the model runs as a Deployment on EKS instead
of a SageMaker endpoint. An endpoint with `kind = "eks"` is a Deployment (vLLM or any
OpenAI-compatible server) on one cluster in that Region, reached by callers through an HTTPS entry
point. A workload may mix kinds: a SageMaker home with an EKS standby, or the reverse.

| | SageMaker endpoint | EKS Deployment |
|---|---|---|
| Unit of capacity | instance or inference-component copy | ready replica (a GPU node under it) |
| Warm / cold / on-demand | `min >= 1` / component at 0 copies / endpoint created from the blueprint | `replicas >= 1` / Deployment at 0 replicas / Deployment applied from `eks_blueprint` |
| "Can't add capacity" | `Desired > Current` for `stall_minutes`; failed scaling activity with InsufficientCapacity | a pod Pending for `stall_minutes`; Warning event `InsufficientCapacityError` on the pods or on a NodeClaim (Karpenter deletes the NodeClaim, the event stays) |
| Saturation | CloudWatch `ConcurrentRequestsPerCopy` | vLLM `num_requests_running + num_requests_waiting` per ready replica, read with CloudWatch Metrics Insights from the namespace the CloudWatch agent scrapes into |
| Shedding | vLLM `--max-num-queued-reqs` → `ModelError` 503 | the same flag → HTTP 503 |
| Invoke | `InvokeEndpoint[WithResponseStream]` | `POST <url>` (JSON; SSE when streaming) |
| Caller identity | IAM, for every call | IAM only through VPC Lattice (`auth = "sigv4:vpc-lattice-svcs"`) or API Gateway REST (`sigv4:execute-api`); otherwise mTLS or none |
| Ownership mark | tags `xr:managed-by`, `xr:workload` | labels `xr.aws/managed-by`, `xr.aws/workload`, `xr.aws/model-version` |

## Configuration

```toml
[workloads.endpoints.eu-north-1]
kind = "eks"
cluster = "ai-eun1"                 # EKS cluster name in that Region
namespace = "llm"
deployment = "gemma-9b"             # the Deployment; for on_demand, the name the blueprint creates
url = "https://gemma-9b.llm.ai-eun1.lattice.example/v1/chat/completions"   # what routers POST to
auth = "sigv4:vpc-lattice-svcs"     # or "sigv4:execute-api", "mtls", "none"
min = 0                             # 0 = cold (pre-warmed to 1), >= 1 = warm (left as is); absent for on_demand
node_pool = "gpu-warm"              # optional: static Karpenter NodePool scaled 0/1 with the Deployment
# on_demand = true                  # created from [workloads.eks_blueprint], deleted on release
# role_arn = "arn:aws:iam::444455556666:role/xr-overflow-cluster-access"   # cluster in another account
# hyperpod = true                   # SageMaker HyperPod cluster (see below)
# hyperpod_cluster = "hp-eun1"      # with hyperpod_instance_group: the GPU group the controller scales 0/1
# hyperpod_instance_group = "gpu"   # with the model (UpdateCluster); without it the group must already hold a node
# spot_fraction = 0.5               # share of the copies on Spot (EKS: a twin Deployment pinned to Spot nodes;
#                                   # HyperPod: hyperpod_spot_instance_group); see "Spot and reserved capacity"
# spot_fallback_minutes = 4         # Spot copies still Pending after this move to On-Demand
# spot_retry_minutes = 30           # after a fallback, one copy goes back to Spot every so often (0 = off)
# spot_deployment = "gemma-9b-spot" # EKS: the Spot twin's name (default "<deployment>-spot")
# hyperpod_spot_instance_group = "gpu-spot"   # HyperPod: the group created with CapacityRequirements Spot
# capacity_reservation = "cr-0123456789abcdef0"  # EKS: the ODCR the cluster's NodeClass selects (reported only)

[workloads.eks_blueprint]           # on_demand EKS endpoints only
manifest = "k8s/vllm.yaml"          # template: {name} {namespace} {region} {replicas} {workload} {model_version} {model}
max_replicas = 2                    # how far the controller grows an on-demand Deployment
startup_timeout_seconds = 900
node_pool_replicas = 0              # static NodePool replicas requested while the on-demand Deployment runs
model_s3 = "s3://my-models-{region}/qwen2.5-7b/v7/"   # weights from S3 (init container); or model = "<Hugging Face id>"
# model_path = "/models"            # where the init container puts them; what {model} becomes
```

**Secrets.** For ease of use, the sample passes the Hugging Face token (`HF_TOKEN`) and the routers' mTLS
client certificate and key (`XR_CLIENT_CERT`, `XR_CLIENT_KEY`) as environment variables or plain files.
Real deployments should keep tokens, private keys and certificates in AWS Secrets Manager and hand them
to the pod at run time, for example with the AWS Secrets and Configuration Provider (ASCP) for the
Kubernetes Secrets Store CSI Driver, rather than writing them into a manifest or an image.

**Model weights.** `{model}` in the template is what vLLM's `--model` receives. With `model` it is a
Hugging Face id (the pod downloads from the Hub at start; a gated model needs `HF_TOKEN` in the
manifest). With `model_s3` the controller adds to the Deployment an init container that runs
`aws s3 sync <prefix> <model_path>` (with the CLI's CRT transfer client) into an `emptyDir` mounted in
every container, and `{model}` becomes `model_path`: the image stays any vLLM image, the weights come from a bucket in the Region
(`{region}` in the bucket name, one bucket per Region as the SageMaker blueprint does), and nothing
leaves the account. The pod runs as the `model-reader` service account (`k8s/vllm.yaml`); the serving
stack's `-c model_buckets=<bucket>[,<bucket>]` creates the IAM role that may read those buckets and
the EKS Pod Identity association for `llm/model-reader` (Auto Mode ships the Pod Identity agent;
`manifests/00-cluster.yaml` creates the service account). `validate` lists the prefix in each
on-demand Region and fails when it is empty or unreadable.

**Where the time goes on a cold GPU node.** Round 30 measured a cold `g7.2xlarge` (Qwen2.5-7B bf16,
15.2 GB in the Region's bucket, `vllm/vllm-openai:v0.34.0`, the controller's own `create_on_demand`):

| Phase | Time | Notes |
|---|---|---|
| Node | 40–55 s | from the pod's creation to the node Ready (when capacity was there) |
| Image pull (10 GB) | 57 s from a private ECR repository in the Region, 67–69 s from Docker Hub | SOCI parallel pull, on the instance store |
| Weights, `model_s3` copy | 20–22 s, then 11 s for vLLM to load them | init container, CRT client |
| Weights, Run:ai streamer (`model = "s3://…"`, `--load-format runai_streamer`) | 7.5–8.5 s, no copy | the stock `vllm-openai` image has the streamer |
| vLLM engine start | **147 s**, of which 63 s CUDA graph capture and 10 s `torch.compile` | first-use kernel compilation on a fresh node |
| Pod Ready | 281–307 s with the streamer and ECR; 397–404 s with Docker Hub and the copy (that run also waited for capacity) | |

**The node volume does not matter on GPU instances.** Every G and P instance has NVMe instance store,
and EKS Auto Mode puts `/var/lib/containerd`, `/var/lib/kubelet` (so every `emptyDir`) and
`/var/lib/soci-snapshotter` on it, whatever the NodeClass's `ephemeralStorage` says (checked on the
nodes in round 30). The volume limits only instances without instance store: round 29 measured on
`m5.2xlarge` that the Auto Mode default volume (about 170 MB/s) took 86 s for the copy and 4 min 13 s
for the image, against 20 s (CRT client) and 2 min 38 s with `ephemeralStorage` at 1,000 MB/s. On the
default volume neither the CRT client nor a higher `max_concurrent_requests` helps; on a fast disk the
CRT client is 2.4 times faster than the default one, which is why the init container sets it. When it
fails, the container runs the copy again with the default client, which finishes it or names the cause
(the CRT client prints an empty line for missing credentials).

**The largest cost is vLLM compiling kernels on a fresh node, and it can be cached.** Of the 147 s, about
2 minutes went into CUDA's just-in-time compilation of GPU kernels on first use, and the result lands in
the container's `/root/.nv` (CUDA compute cache, 69 MB) and `/root/.cache/vllm` (`torch.compile`
artifacts, 36 MB). Round 30 copied both (a 20 MB archive) from a warm pod to the model bucket and
restored them with an init container into the same paths of a new pod on a new node: the engine started
in **4 s instead of 147 s** (graph capture 1 s instead of 63 s) and the pod was Ready **145 s** after it
was created instead of 281 s, with the same throughput afterwards (51 tokens/s for one stream, 393 for
eight). The cache is valid only for the same image, GPU type, model and vLLM arguments: build it once
per combination (start one pod, archive the two directories, upload) and rebuild it when any of them
changes. The init container needs `tar`, which the `aws-cli` image lacks (download with `aws-cli`,
unpack with `busybox`). `--enforce-eager` is not a substitute: it skips graph capture but moves the
compilation to the first requests (73 s for the first two). The round ran on a Blackwell GPU
(RTX PRO 4500, `g7`); older families may compile less.

The alternative that skips the
copy is vLLM's Run:ai Model Streamer (`model = "s3://…"` with `--load-format runai_streamer` in the
manifest and no `model_s3`): it streams the safetensors straight to the GPU and needs the same IAM.
`vllm/vllm-openai:v0.34.0` includes it (round 30: 7.5–8.5 s for the 15 GB, against 20–22 s of copy plus
11 s of loading); older images need the `vllm[runai]` extra. With the streamer, `validate` does not
check the prefix (it checks only `model_s3`). On HyperPod the model's `InferenceEndpointConfig`
takes the weights from S3 itself (`modelSourceConfig.modelSourceType: s3`, `k8s/hyperpod-model.yaml`);
the cluster's execution role must read the bucket.

`config.eks.example.toml` is a full example. `k8s/vllm.yaml` is the reference blueprint: a Deployment
with one GPU per pod, a bounded queue, a NodePool selector, and a Service. The controller labels every
object it applies and sets `spec.replicas`; a Deployment under the configured name that does **not**
carry the labels is not deleted or resized (the same rule as untagged SageMaker endpoints).

## What the controller needs on each cluster

1. **Network reach** to the cluster's API endpoint from the controller Lambda: a public endpoint
   (restrict its CIDRs), or a private one through the sample's `[controller_network]` VPC with
   Transit Gateway or peering to the cluster VPC.
2. **An EKS access entry** mapping the controller role to the Kubernetes group
   `xr-overflow-controller` (or `xr-overflow-readonly` for a dry-run controller), and the RBAC in
   `k8s/rbac.yaml`: read nodes, events and NodeClaims cluster-wide; patch NodePools; per namespace,
   read Deployments, pods, Services, events, and write `deployments/scale`, create/patch/delete
   Deployments and Services (on-demand), patch `inferenceendpointconfigs/scale` and KEDA
   ScaledObjects (HyperPod). Both are created by:

   ```bash
   PYTHONPATH=src python -m xr_overflow.eks_access grant config.toml --role-arn <controller role ARN>
   PYTHONPATH=src python -m xr_overflow.eks_access grant config.toml --role-arn <dry-run role ARN> --readonly
   ```

   For HyperPod standbys whose instance groups the controller scales, also run
   `python -m xr_overflow.eks_access prepare-hyperpod config.toml` (see "Keep the GPU nodes for the
   model" below).

   With the dashboard on, run it a third time with `--readonly` for the dashboard's API role (stack output
   `DashboardApiRoleArn`): the page observes the clusters the way the controller does, and without the
   access entry every EKS Region shows "cannot be observed" (round 22).

   Run it with credentials that have `eks:CreateAccessEntry` and cluster-admin on the cluster. The
   cluster's authentication mode must be `API` or `API_AND_CONFIG_MAP`. The CDK stack grants the
   controller role `eks:DescribeCluster` on the configured clusters and `sts:AssumeRole` on the
   `role_arn`s; it cannot create access entries, which live in each cluster's Region.
3. **vLLM metrics in CloudWatch** when `[workloads.saturation]` is set: the CloudWatch Observability
   add-on with a second agent (`mode: deployment`, one replica) whose Prometheus scrape config reads
   the pods' `/metrics` in the model namespace and whose EMF processor publishes
   `vllm:num_requests_running` and `vllm:num_requests_waiting` into `ContainerInsights/Prometheus`
   with the dimensions `ClusterName`, `Namespace`, `PodName` (relabel `__meta_kubernetes_pod_name` →
   `PodName`). The controller averages each pod's series over the saturation window and sums the pods
   (one Metrics Insights query per metric). `infra/eks/serving/manifests/cloudwatch-addon-values.json`
   is the add-on configuration used in the tests; the agent's DaemonSet must not scrape the same
   targets, or every node would report them.
4. **Karpenter or EKS Auto Mode** with a GPU NodePool whose requirements list the acceptable instance
   types in order of preference (the Instance Pool equivalent). For a cold standby that must start in
   seconds rather than minutes, a static NodePool (`spec.replicas`) named in `node_pool` keeps one node
   warm while the Deployment is pre-warmed.

## Entry points and authentication

The router picks the Region, so each Region needs one reachable, authenticated URL. Which one depends
on who calls:

| Callers | Default | Alternative |
|---|---|---|
| Other AWS accounts | **VPC Lattice** service per Region with an `AWS_IAM` auth policy; routers sign with SigV4 (`auth = "sigv4:vpc-lattice-svcs"`), callers keep an IAM identity as with SageMaker. Lattice is Regional: a caller reaches another Region's service through the caller's own network path (Transit Gateway, Cloud WAN, peering). Idle timeout up to 600 s, connection lifetime 10 min | cross-Region PrivateLink to an NLB with mTLS (`auth = "mtls"`; no request-level identity) |
| Same account, VPC-connected | internal ALB (AWS Load Balancer Controller or EKS Auto Mode's) with mTLS or JWT; raise the idle timeout above the longest generation | VPC Lattice |
| Internet | API Gateway REST API with response streaming and IAM auth (`auth = "sigv4:execute-api"`) | CloudFront VPC origin + WAF with JWT at an in-cluster gateway |

The test rounds used a simpler shape that is **not** one of these: `infra/eks/serving/manifests/fi-entry.yaml`, an
internet-facing ALB with no authentication, protected only by a CIDR allow list for the test host
(`auth = "none"` in the config). It is test scaffolding. vLLM itself has no authentication, so whatever entry
point you adopt must add it, and should stay private where your callers allow; follow your own security
requirements before any real use.

API Gateway HTTP APIs do not fit (30 s integration timeout). Global Accelerator is L4 and keeps
established connections on a failed Region. Nothing managed does weighted, health-aware cross-Region
routing for private callers on plain EKS; that is what this sample's router does.

HTTP statuses map onto the router's rules: 429 and 503 are overload (retried elsewhere at once,
neutral for the circuit), 502 is retried and counts as a failure, 504 and other 5xx count but are not
retried (the model may have run), 4xx are the request's fault. Connection failures are retried and
count; read timeouts count.

## SageMaker HyperPod clusters

A HyperPod cluster with EKS orchestration is an EKS cluster whose models are `InferenceEndpointConfig`
objects owned by the HyperPod Inference operator. Set `hyperpod = true` on the endpoint; `deployment`
is the config's name (the operator's Deployment has the same name). The controller then:

- observes the operator's Deployment and pods as on plain EKS;
- pre-warms and releases by scaling the operator's Deployment directly and recording the same count
  on `inferenceendpointconfigs/<name>/scale`. Round 19 measured the operator (v3.x, December 2026):
  it applies `spec.replicas` only when it first creates the Deployment, a later change to the config
  is logged as "No changes to InferenceEndpointConfig CR", and it leaves a direct scale of its
  Deployment alone (0 replicas for 12 minutes, no revert). The config patch keeps the recorded intent
  honest and covers an operator version that does reconcile it. KEDA, when the config has an
  `autoScalingSpec`, is paused at the pre-warmed count (`autoscaling.keda.sh/paused-replicas`);
- adds the node when told to: with `hyperpod_cluster` and `hyperpod_instance_group` set, a pre-warm first
  raises that instance group's target count to 1 (`UpdateCluster`, every other group re-sent unchanged),
  then scales the Deployment; a release scales the Deployment to 0 and the group back to 0. HyperPod's own
  provisioning only fills a group up to its target count, so without this a standby group at 0 would leave
  the pre-warmed pod Pending for good. While the group scales, a HyperPod provisioning failure for lack of
  capacity (an Error event on the cluster, `ListClusterEvents`) counts as ICE, as a Karpenter event does.
  The controller role gets `sagemaker:DescribeCluster`/`UpdateCluster`, `BatchAddClusterNodes`/
  `BatchDeleteClusterNodes` (an `UpdateCluster` that changes a count is authorized as those too; without
  them it is denied, while an unchanged update passes) and `ListClusterEvents`/`DescribeClusterEvent` on the
  Region's HyperPod clusters, and `iam:PassRole` to SageMaker for the groups' execution roles.

The URL for a HyperPod model is normally its SageMaker endpoint (`spec.endpointName` on the config):
`https://runtime.sagemaker.<region>.amazonaws.com/endpoints/<name>/invocations` with
`auth = "sigv4:sagemaker"`. The operator's own ALB is internal to the cluster's VPC. The SageMaker
endpoint stays `InService` while the Deployment is at 0; an invocation then returns 424 with the
model's status in the message, which the routers map to the same shed/failure classes as a direct
response (fix 39). For a stream, the routers call the runtime's response-stream API on that URL
(`/invocations-response-stream`) and decode its event-stream frames, so chunks arrive as the model
produces them; the plain `/invocations` path returns a stream whole once the model has finished.

Setup notes from round 19 (the official CloudFormation main stack with the inference feature): the
operator's init check wants the FSx CSI driver even without FSx (install the `aws-fsx-csi-driver`
add-on); the stack created neither the cluster's IAM OIDC provider nor the ALB controller's service
account and role (`eksctl utils associate-iam-oidc-provider`, then a role for
`kube-system/aws-load-balancer-controller` with the stack's `*-lbc-policy`); the operator role lacked
`acm:AddTagsToCertificate`; HyperPod nodes start with the one-ENI pod limit (14 pods) until the VPC
CNI is at 1.23.3 or later, and the system components alone fill two small nodes.

**Keep the GPU nodes for the model.** A node the controller adds to a GPU group starts empty, and the
cluster's helper pods (KEDA, the monitoring agent, the CloudWatch controllers) move in within seconds;
with 14 slots per node the model pod then stays Pending with `Too many pods` (rounds 19 and 24, ten
minutes lost each time). The sample's answer has three parts, all needed:

1. `python -m xr_overflow.eks_access prepare-hyperpod config.toml` puts the taint
   `nvidia.com/gpu=model:NoSchedule` on every instance group the config names
   (`KubernetesConfig.Taints`, through `UpdateCluster`); nodes created from then on carry it. The
   controller's own `UpdateCluster` calls re-send that config correctly (fix 52). The key is
   `nvidia.com/gpu` and not a custom one because HyperPod's NVIDIA device-plugin daemonset tolerates
   only that key: with any other taint the node advertises no GPU and the model pod reports
   `Insufficient nvidia.com/gpu` (round 25). Helper pods request no GPU and carry no such
   toleration, so they stay off.
2. The model's `InferenceEndpointConfig` tolerates it under `spec.kubernetes.tolerations`
   ([k8s/hyperpod-model.yaml](../k8s/hyperpod-model.yaml) is a reference). Put it there, not on the
   operator's Deployment: the operator re-renders the Deployment when scaled and drops a hand patch.
3. The system group has pod room for the helpers: three `ml.c5.2xlarge` were full in round 24 and the
   helpers, pinned to `system`, stayed Pending too; a fourth node fixed it. `validate --only eks`
   warns when the model lacks the toleration or when every non-GPU node is at its pod limit.

**HyperPod Global Inference Gateway.** With the gateway in front of the clusters, callers use its
single SigV4 endpoint instead of this sample's router, and the gateway picks a member cluster per
request and fails over on its own. What it does not do is make capacity exist: it routes to member
clusters that have a ready pod for the model, so a standby at 0 replicas is not a candidate until
something starts it. The controller keeps that job: it pre-warms the standby cluster when home is short
and releases it after. The routing item the controller writes is then unused by callers; the dashboard
and metrics still apply. This mirrors the SageMaker side, where the managed Inference Router is the
default and the sample covers the capacity gap. Set the gateway up per its documentation (publisher
role, `GlobalRoutingAccess` on the gateway controller role, add-on `metricsPublisher`,
`globalRouting.enabled` on the gateway config, execution role with an access entry in group
`sagemaker-global-inference-gateway` on each member). The HyperPod stack's add-on path
(`EnableHPInferenceAddonFeature=true`, `EnableInferenceGateway=true`) creates the OIDC provider,
service accounts and roles that the Helm path leaves out; size the gateway's endpoint-picker pods
(`podDefaults.resources`, `schedulers[].replicas`) for nodes that also run the model.

## Tooling

| Command | On EKS |
|---|---|
| `python -m xr_overflow.validate config.toml` | check `eks`: cluster ACTIVE with API authentication, Deployment present (not on-demand), blueprint renders |
| `python -m xr_overflow.plan config.toml` | the same explanation of what the controller would do now |
| `python -m xr_overflow.drill config.toml --workload W --region R` | scales the cold Deployment to 1 (or applies the blueprint), waits for a ready replica, POSTs one request to the URL, undoes. Disable the controller's rule first |
| `python -m xr_overflow.eks_access grant\|revoke\|render` | access entries and RBAC (above) |
| `python -m xr_overflow.capacity` and `onboard` | SageMaker only for now; measure `per_copy_capacity` on EKS with a load tool against one replica, reading `vllm:num_requests_running` |

**The reference clusters** (`infra/eks/serving`, one EKS Auto Mode cluster per Region, nodes in private
subnets, public and internal load balancing, the CloudWatch Observability add-on):

```
cd infra/eks/serving
cdk deploy XrServing-<name> -c cluster_name=<name> -c allow_cidrs=<your cidr>[,<cidr>]   # per Region
kubectl apply -f manifests/...                                                          # the model
```

The stack does not pin a Kubernetes version: EKS creates its current default, which is in standard
support. Pin one with `-c kubernetes_version=1.37` only when something needs it, and watch the
"end of standard support" notices: a minor in extended support costs six times the cluster-hour
(the sandbox's 1.33 clusters drew that notice in December 2026). The stack and `cdk destroy` take the
Region from `CDK_DEFAULT_REGION` / `AWS_DEFAULT_REGION`: set it to the cluster's Region, or a destroy
in the wrong Region reports success on a stack that does not exist there.

Tearing down, in this order: delete the model namespace first (its Ingress objects own the load
balancers; CloudFormation cannot delete a VPC that still has them), then
`cdk destroy XrServing-<name> -c cluster_name=<name> -c allow_cidrs=<cidr>`, then the controller with
`cdk destroy XrOverflow -c skip_validation=true` (validation would otherwise fail on the Deployments
that are already gone). Security groups created outside the stack (your own, the cluster's
`eks-cluster-sg-*` once the cluster is deleted) and the `/aws/eks/<cluster>/cluster` and
`/aws/containerinsights/<cluster>/*` log groups are not the stack's and stay until you delete them.

## Spot and reserved capacity

Three capacity kinds exist on both platforms: **reserved** (bought ahead), **on-demand**, **spot**
(cheap, reclaimable with a 2-minute notice). The controller keeps one decision per Region (how many
copies) and lets the config say what kind of node they run on.

**EKS Auto Mode.** Karpenter picks the cheapest capacity type the pod allows, and Auto Mode
fills a selected capacity reservation first. There is no native "x% Spot": a share needs pods that
*must* run on Spot and pods that must not. With `spot_fraction` the controller keeps two Deployments
per Region: the configured one (its pods are pinned to `karpenter.sh/capacity-type In [reserved,
on-demand]` only if you say so in the blueprint; by default they take whatever the NodePool allows)
and a twin `<deployment>-spot`, rendered from the same blueprint with a required node affinity on
`karpenter.sh/capacity-type: spot`. A count of N copies becomes `floor(N × spot_fraction)` on the twin
and the rest on the original, so a single copy is on-demand. Observation sums both (copies,
pods, events); the Regions tab shows the running copies per capacity type. The GPU NodePool must allow
the capacity types involved (`manifests/gpu-nodepool.yaml`, `{capacity_types}`): Auto Mode then puts
reserved nodes first, Spot where the twin asks for it, on-demand otherwise.

A Spot copy that stays Pending for `spot_fallback_minutes` (no Spot capacity for the families the pool
allows) is moved: the twin is lowered to what it managed to start and the difference added to the
original (`SpotFallback(...)` on the Decisions tab). A Spot shortage therefore does not fail the
Region's hunt; only the on-demand pods' capacity events count as the Region's `InsufficientCapacity`.
A reclaimed Spot node shows as `current < desired`; Karpenter replaces it (Spot again, or on-demand
when the pool allows both and Spot is gone), and the next `SetInstanceCount` restores the share.

The fallback is not one-way. `spot_retry_minutes` (default 30, 0 = off) after the last fallback,
while a Region holds fewer Spot copies than its share says, one Spot copy is added with On-Demand left
as it is (`SpotRetry(spot=1->2, on_demand=3 kept ...)` on the Decisions tab). Once that copy serves, one
On-Demand copy is released (a second `SpotRetry` line) and the Region is back at its share. A Spot pool
still short leaves the new copy Pending for at most `spot_fallback_minutes`, then the fallback drops it
(`..., retry dropped`) and the clock restarts: a failed probe costs a Pending pod, not a serving copy.
(Round 25 ran the first version, which swapped the two at once: the ReplicaSet removed the On-Demand
copy that was still loading its model, and the Region sat one copy short through every retry.) The
clock lives on the cluster side (annotations on the twin, tags on the HyperPod cluster), so each Region
keeps its own and a controller restart changes nothing: a Region whose Spot came back returns to its
share while another stays on On-Demand.

For an **EC2 On-Demand Capacity Reservation** the cluster needs a NodeClass that selects it
(`manifests/gpu-nodeclass.yaml`, `capacityReservationSelectorTerms`) and a NodePool that allows
`reserved`; the controller does nothing special: Auto Mode launches into the reservation first and
labels those nodes `reserved`, which the dashboard shows. `capacity_reservation` in the config names
the reservation (a `cr-` id) so the controller can read how much of it is in use
(`DescribeCapacityReservations`): the Regions tab shows `reservation 1 / 2 in use`, red when full, and
the metrics `reservation_used` / `reservation_total` are published per Region. A SageMaker on-demand
endpoint with `ml_reservation_arn` shows the same from `DescribeEndpoint`. Note the Auto Mode rule:
once any NodeClass in a cluster selects reservations, open ODCRs stop matching automatically for the
whole cluster.

The same NodeClass selector covers **EC2 Capacity Blocks for ML** (a reservation of GPU instances for a
window, `capacity-reservation-type: capacity-block`) and **interruptible capacity reservations** (unused
reservation capacity another team lends out, reclaimed with a 2-minute notice, label
`eks.amazonaws.com/capacity-reservation-interruptible: "true"`). Both are selected by id or tags like
an ODCR; Auto Mode drains a node from an interruptible reservation when the notice comes, so to the
controller it looks like a Spot reclaim: `current < desired`, the replacement `creating`, the spill
kept. Treat an interruptible reservation as Spot in the config (pin the Spot twin to it with a
`nodeAffinity` on that label if you want the share to come from the lent capacity rather than the Spot
market) and a Capacity Block as reserved capacity with a start and an end: outside its window the
nodes are gone and the controller falls through to on-demand or Spot like any other shortage.

**HyperPod.** `CapacityRequirements` (Spot or On-Demand) is a property of an **instance group**, fixed
at creation, and needs `NodeProvisioningMode: Continuous`. The share is therefore at the node level:
two groups, `hyperpod_instance_group` (On-Demand) and `hyperpod_spot_instance_group` (Spot), both
usually at 0 for a standby. The controller splits the node count between them on every pre-warm and
release (`UpdateCluster`, both groups in one call) and the operator's single Deployment fills whatever
nodes come. A Spot group short of its target with a capacity Error event in the last
`spot_fallback_minutes` hands the shortfall to the On-Demand group; `spot_retry_minutes` later the Spot
group asks for one more node, and once it is present the On-Demand group gives one back (two
`UpdateCluster` calls; the pod on the released node reschedules onto the Spot one).

Make the groups **flexible** (`InstanceRequirements.InstanceTypes`, several types in priority order,
April 2026) rather than single-type: HyperPod then falls back to the next type on its own when the
first is short, which is the shortage round 24 met for every G6 family in one Region. The controller
re-sends a described flexible group correctly (`DesiredInstanceTypes` folded back to `InstanceTypes`)
and `validate --only eks` says so when a group the controller scales has a single type, is the wrong
capacity kind for its role, or the cluster lacks Continuous provisioning for a Spot group. Per-type
capacity for the saturation signal comes from the node labels as on EKS (`instance_mix`). HyperPod itself handles the Spot
interruption (taint, evict, replace). Reserved capacity on HyperPod is **not** an EC2 ODCR: `ml.*`
instances draw on SageMaker capacity, reserved through a Flexible Training Plan (`TrainingPlanArn` on
the group; GPU families limited to p and trn) or a SageMaker Capacity Reservation that SageMaker
associates with the account's clusters; neither is a config key here.

**SageMaker endpoints** have no Spot. An on-demand endpoint can be pinned to an ML capacity
reservation (a SageMaker Capacity Reservation's or a training plan's ML reservation ARN):
`ml_reservation_arn` on the endpoint puts `CapacityReservationConfig` with
`capacity-reservations-only` on the variant, with one instance type.

## Tested

Rounds 17 and 18 of the [test report](test-report.md) ran this provider against two EKS Auto Mode
clusters. Round 17 on CPU: pre-warm of a cold Deployment, spill, drain and release; an on-demand
Deployment created from the blueprint and deleted; the ownership guards; the saturation signal through
the CloudWatch agent; the Python router over HTTPS ALBs with shedding and streams; the drill; access
entries and RBAC. Round 18 on GPU with vLLM: VPC Lattice with IAM as the home entry point (SSE streams
pass unbuffered); the Python, TypeScript and Java routers from inside the cluster; a real
InsufficientInstanceCapacity shortage in eu-north-1, classed from the events within seconds, the hunt
retried after `cooldown_minutes` and succeeding once the NodePool offered another family; a cold
Deployment serving 6–7 minutes after the request on a fresh node (most of it the image pull). Round 19
put the standby on a SageMaker HyperPod cluster (EKS orchestration, the Inference operator, the model
as an `InferenceEndpointConfig` reached through its SageMaker endpoint): pre-warm by scaling the
operator's Deployment, spill through the SageMaker endpoint, drain and release to 0. Round 20 had
the controller pre-warm and release HyperPod standbys with the inference add-on installed. Round 22 had the controller scale a HyperPod instance group 0/1: 9.5 minutes from the pre-warm
decision to the standby serving (3.5 node, 3 image, 2.5 vLLM and endpoint), 6 minutes to retire the node
on release, 14.5 minutes from the home falling to the standby carrying everything; it also opened the
dashboard on EKS and HyperPod data (the model-queue chart, the Regions tab, `ScaleInstanceGroup`
decisions). Round 23 grew an on-demand Deployment to 2 replicas under load (served requests 170 → 262 per
minute, weights by capacity), released it, and measured the router against a direct call and a kept
connection (the transport now keeps one connection per thread). The test report's
[capabilities table](test-report.md#capabilities-and-limitations-sagemaker-endpoints-eks-hyperpod)
sets the three providers side by side. Round 24 ran Spot and reserved capacity live: an EC2 capacity
reservation used first by EKS Auto Mode (reserved node 11 s after the pod), a Spot share whose Pending
copies the fallback moved to On-Demand after 4 minutes (Spot g5/g6/g6e had no capacity that morning),
and a HyperPod Spot instance group provisioned in 10 s; it found that the configured half must be
pinned to reserved/on-demand too, that a NodePool edit drifts and replaces running GPU nodes, and that
HyperPod describes a group's `KubernetesConfig` in a shape `UpdateCluster` rejects (fixes 49–52).
Round 25 ran what followed end to end: the GPU taint on HyperPod groups (`prepare-hyperpod` live on a
group, the stack-created node, the controller-created node, all clean of helpers once the key was the
device plugin's `nvidia.com/gpu`), the retry back to Spot (rewritten after it swapped a loading copy
out: add first, release when the Spot copy serves), reservation usage on the Regions tab, a flexible
instance group (`InstanceRequirements` g5.xlarge then g5.2xlarge) scaled 0 → 1 → 0 by the controller
(node in 5 minutes, model 6 more), and the Python, TypeScript and Java routers against a HyperPod model
through its SageMaker endpoint (20/20 each, p50 535–550 ms; streams buffered on the `/invocations`
path, as the SDK's event-stream API does not) (fix 53).
Since round 28 the routers use that event-stream API for a stream to a runtime URL: chunks of a
2-second stream arrived every 400 ms in the three routers. Round 29 measured the copy from S3 and the
image pull against the node's volume (the table under Model weights) and lost a Spot node under a
Deployment with a Spot twin: Auto Mode had the replacement Spot node in 21 s and the pod Running in
29 s, and the controller read `current 1, creating` for one cycle and did nothing. A Spot interruption
cannot be injected with AWS FIS on Auto Mode nodes (EC2 refuses `SendSpotInstanceInterruptions` on
them); deleting the NodeClaim takes the same drain-and-replace path. Round 30 took a cold GPU Deployment
apart phase by phase on `g7.2xlarge` (the table under Model weights): 2 min 25 s from creation to Ready
with the image in ECR, the weights streamed and a restored compile cache, 4 min 41 s without the cache.

## What to expect, and what to measure

- Time to serve a cold Deployment is dominated by image pull and weight loading, not EC2: AWS
  documents about 2 minutes for an 8B model on EKS Auto Mode with SOCI image loading and streamed
  weights, against 8–10 minutes for a SageMaker g7 endpoint in this sample's tests. Measured in round
  18 without SOCI: 6 min 10 s to 6 min 34 s for Qwen2.5-1.5B on a fresh g4dn.xlarge, of which 35 s was
  the node, about 4 minutes the 10 GB `vllm/vllm-openai` image and the rest the model download and
  vLLM start. Larger images and models have no published numbers; run the drill in each Region before
  setting `stall_minutes` and `startup_timeout_seconds`. Round 30 on `g7.2xlarge` (above, Model weights):
  145 s from the pod's creation to Ready with the compile cache restored, the image in ECR and the weights
  streamed; 281 s without the cache.
- EKS Auto Mode puts the `InsufficientCapacityError` Warning event on the pending pod and on the
  NodeClaim 7–10 s after the pod is created (round 18), so a capacity shortage is known in the next
  controller tick, not after `stall_minutes`. The controller counts a NodeClaim's event only when that
  NodeClaim was nominated for one of the Deployment's pods, so an event left by an earlier attempt or by
  another Deployment does not fail a hunt. Without any event, the stall rule (a pending pod for
  `stall_minutes`) still opens the hunt, later and without telling capacity from a quota.
- Keep the NodePool's instance-type list wide (several families and sizes): in round 18 g6 and g6e
  xlarge/2xlarge were out of capacity in both eu-north-1 AZs for 20 minutes while g4dn was available.
- VPC Lattice passes SSE unbuffered (26-chunk streams in round 18). It refuses signed payloads: the
  routers send `x-amz-content-sha256: UNSIGNED-PAYLOAD` for `auth = "sigv4:vpc-lattice-svcs"`. Put the
  `AWS_IAM` auth policy on the service network as well as on the service, or callers get 403s for the
  first minute and intermittently after. Lattice is Regional: a caller in another Region reaches the
  service through its own network path, or through that Region's public entry point.
- Nodes belong in private subnets: the serving stack passes only private subnets to the cluster, so
  pods leave through the NAT gateway and an ALB in another Region can allow that one address.

## Limits

- Clusters are not created on demand (15+ minutes, networking, add-ons); on-demand means a Deployment
  on an existing cluster.
- Growth of an on-demand Deployment is replica by replica up to `eks_blueprint.max_replicas` (SageMaker
  on-demand endpoints use `blueprint.max_instances`); an HPA or KEDA on the Deployment is left alone (the
  `ConfigureScaling` action is a no-op on EKS). Before round 23 the growth check read only the SageMaker
  blueprint, so an EKS-only workload did not grow its Deployment.
- The CloudWatch Metrics Insights query assumes the `ContainerInsights/Prometheus` namespace with
  `ClusterName` and `Namespace` dimensions. Amazon Managed Prometheus is not read yet.
