# Callers in a VPC without internet access

How callers with no internet path reach SageMaker AI endpoints in other Regions. Back to the [README](../README.md).

## Callers in a VPC without internet access

This section is about SageMaker AI Regions. EKS and HyperPod Regions are reached through their own
entry points, private where your callers allow ([docs/eks.md](eks.md#entry-points-and-authentication)).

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

Tested in the sandbox ([test report, round 11](test-report.md)):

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
