# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Optional test caller: a private Amazon EKS cluster that calls the workload through the router.

Deployed with -c caller_eks=<caller network id> (a [[caller_networks]] entry with mode = "private").
It stands in for your application, to check the whole path before you move real callers:

- a VPC with the callers' CIDR in the network's Region, two private subnets, no internet gateway and
  no NAT gateway;
- the interface endpoints a private cluster needs (EC2, ECR, STS, EKS, EKS Auth) and SageMaker
  Runtime for the home Region, with private DNS; gateway endpoints for Amazon S3 and DynamoDB;
- an EKS cluster whose API endpoint is private only, one managed node, the Pod Identity agent;
- a Pod Identity role for service account default/xr-router. It may invoke the workloads'
  endpoints and read the state table, or, with -c caller_eks_assume_role_arn, only assume the
  inference account's invoker role (callers in another account);
- a check image (infra/eks: netcheck, then router calls) and the Job manifest that runs it, as an
  output. Apply it with kubectl from a host that reaches the private API.

Optional context: caller_eks_transit_gateway (your Transit Gateway in this Region: the stack attaches
the VPC and routes the other Regions' endpoint VPC CIDRs to it), caller_eks_endpoint_urls (JSON, the
XrOverflowNet-* EndpointUrl outputs, for XR_ENDPOINT_URLS), caller_eks_admin_principals (comma-separated
IAM role ARNs given namespace-scoped edit access to the cluster), caller_eks_workload (default: the first
workload), table_name.

Plain CloudFormation resources with Fn::GetAZs, so synth needs no AWS access.
"""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path

from aws_cdk import CfnOutput, CfnTag, Fn, IgnoreMode, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_eks as eks
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from constructs import Construct

from xr_overflow.config import CallerNetwork, Config

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE, SERVICE_ACCOUNT = "default", "xr-router"
INTERFACE_SERVICES = ("ec2", "ecr.api", "ecr.dkr", "sts", "eks", "eks-auth", "sagemaker.runtime")


def endpoint_arns(config: Config, account: str) -> list[str]:
    """InvokeEndpoint resources: every endpoint and inference component of every workload."""
    arns = set()
    for w in config.workloads:
        for e in w.endpoints.values():
            # SageMaker ARNs carry the endpoint name in lower case.
            arns.add(f"arn:aws:sagemaker:{e.region}:{account}:endpoint/{e.name.lower()}")
            if e.inference_component:
                arns.add(f"arn:aws:sagemaker:{e.region}:{account}:inference-component/{e.inference_component.lower()}")
    return sorted(arns)


class CallerEksStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, net: CallerNetwork, config: Config,
                 table_name: str, workload_id: str | None = None, transit_gateway: str | None = None,
                 endpoint_urls: dict[str, str] | None = None, assume_role_arn: str | None = None,
                 admin_principals: tuple[str, ...] = (), **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if net.mode != "private":
            raise ValueError(f"caller_eks needs a caller network with mode = 'private' ('{net.id}' is {net.mode})")
        workload = next((w for w in config.workloads if w.id == workload_id), None) if workload_id else config.workloads[0]
        if workload is None:
            raise ValueError(f"caller_eks_workload '{workload_id}' is not a workload of the config")
        region, cidr, name = net.region, net.cidrs[0], f"xr-overflow-caller-{net.id}"

        # ---------------------------------------------------------------- network
        vpc = ec2.CfnVPC(self, "Vpc", cidr_block=cidr, enable_dns_support=True, enable_dns_hostnames=True,
                         tags=[CfnTag(key="Name", value=name)])
        vpc.add_metadata("checkov", {"skip": [{"id": "CKV2_AWS_12", "comment": (
            "Nothing uses the default security group, and the VPC has no internet or NAT gateway.")}]})
        subnets, tables = [], []
        net_ = ipaddress.ip_network(cidr)
        for i, sub in enumerate(list(net_.subnets(prefixlen_diff=min(4, 28 - net_.prefixlen)))[:2]):
            sn = ec2.CfnSubnet(self, f"Subnet{i}", vpc_id=vpc.ref, cidr_block=str(sub),
                               availability_zone=Fn.select(i, Fn.get_azs()),
                               tags=[CfnTag(key="Name", value=f"{name}-{i}"),
                                     CfnTag(key="kubernetes.io/role/internal-elb", value="1")])
            rt = ec2.CfnRouteTable(self, f"RouteTable{i}", vpc_id=vpc.ref, tags=[CfnTag(key="Name", value=f"{name}-{i}")])
            ec2.CfnSubnetRouteTableAssociation(self, f"Assoc{i}", subnet_id=sn.ref, route_table_id=rt.ref)
            subnets.append(sn)
            tables.append(rt)
        subnet_ids = [s.ref for s in subnets]
        self._flow_logs(vpc)

        https = ec2.CfnSecurityGroup(
            self, "VpcHttpsSg", vpc_id=vpc.ref, group_description="HTTPS from inside this VPC only",
            security_group_ingress=[ec2.CfnSecurityGroup.IngressProperty(
                ip_protocol="tcp", from_port=443, to_port=443, cidr_ip=cidr, description="HTTPS from the VPC")],
            security_group_egress=[ec2.CfnSecurityGroup.EgressProperty(
                ip_protocol="icmp", from_port=252, to_port=86, cidr_ip="255.255.255.255/32", description="no egress")],
            tags=[CfnTag(key="Name", value=f"{name}-https")])
        for svc in INTERFACE_SERVICES:
            ec2.CfnVPCEndpoint(self, "Ep" + "".join(p.title() for p in svc.replace("-", ".").split(".")),
                               vpc_id=vpc.ref, vpc_endpoint_type="Interface", service_name=f"com.amazonaws.{region}.{svc}",
                               private_dns_enabled=True, subnet_ids=subnet_ids, security_group_ids=[https.ref])
        for svc in ("s3", "dynamodb"):
            ec2.CfnVPCEndpoint(self, f"Ep{svc.title()}", vpc_id=vpc.ref, vpc_endpoint_type="Gateway",
                               service_name=f"com.amazonaws.{region}.{svc}", route_table_ids=[t.ref for t in tables])

        if transit_gateway:
            attachment = ec2.CfnTransitGatewayAttachment(self, "TgwAttachment", transit_gateway_id=transit_gateway,
                                                         vpc_id=vpc.ref, subnet_ids=subnet_ids,
                                                         tags=[CfnTag(key="Name", value=name)])
            for i, rt in enumerate(tables):
                for r, c in sorted(net.endpoint_vpc_cidrs.items()):
                    route = ec2.CfnRoute(self, f"To{r.replace('-', '')}{i}", route_table_id=rt.ref,
                                         destination_cidr_block=c, transit_gateway_id=transit_gateway)
                    route.node.add_dependency(attachment)
            CfnOutput(self, "TransitGatewayAttachmentId", value=attachment.ref)

        # ---------------------------------------------------------------- cluster
        cluster_role = iam.Role(self, "ClusterRole", assumed_by=iam.ServicePrincipal("eks.amazonaws.com"),
                                managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name("AmazonEKSClusterPolicy")])
        managed = {"rules_to_suppress": [{"id": "AwsSolutions-IAM4", "reason": (
            "The AWS managed EKS policies are the documented permissions for cluster and node roles; "
            "AWS updates them with EKS.")}]}
        cluster_role.node.default_child.add_metadata("cdk_nag", managed)
        cluster = eks.CfnCluster(
            self, "Cluster", name=name, role_arn=cluster_role.role_arn,
            resources_vpc_config=eks.CfnCluster.ResourcesVpcConfigProperty(
                subnet_ids=subnet_ids, security_group_ids=[https.ref],
                endpoint_private_access=True, endpoint_public_access=False),
            access_config=eks.CfnCluster.AccessConfigProperty(
                authentication_mode="API", bootstrap_cluster_creator_admin_permissions=False),
            logging=eks.CfnCluster.LoggingProperty(cluster_logging=eks.CfnCluster.ClusterLoggingProperty(
                enabled_types=[eks.CfnCluster.LoggingTypeConfigProperty(type=t)
                               for t in ("api", "audit", "authenticator")])),
            tags=[CfnTag(key="Name", value=name)])
        cluster.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_58", "comment": (
            "EKS envelope-encrypts all Kubernetes API data by default (1.28 and later, AWS owned KMS key); "
            "EncryptionConfig no longer changes what is encrypted.")}]})
        eks.CfnAddon(self, "PodIdentityAgent", cluster_name=cluster.ref, addon_name="eks-pod-identity-agent",
                     resolve_conflicts="OVERWRITE")

        node_role = iam.Role(self, "NodeRole", assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"), managed_policies=[
            iam.ManagedPolicy.from_aws_managed_policy_name(p) for p in
            ("AmazonEKSWorkerNodePolicy", "AmazonEKS_CNI_Policy", "AmazonEC2ContainerRegistryPullOnly")])
        node_role.node.default_child.add_metadata("cdk_nag", managed)
        eks.CfnNodegroup(self, "Nodes", cluster_name=cluster.ref, node_role=node_role.role_arn, subnets=subnet_ids,
                         ami_type="AL2023_x86_64_STANDARD", instance_types=["t3.medium"], disk_size=20,
                         scaling_config=eks.CfnNodegroup.ScalingConfigProperty(min_size=1, desired_size=1, max_size=2),
                         tags={"Name": f"{name}-node"})

        # ---------------------------------------------------------------- the pod's identity
        pod_role = iam.Role(self, "RouterPodRole", assumed_by=iam.ServicePrincipal("pods.eks.amazonaws.com"),
                            description=f"{name}: pods of service account {NAMESPACE}/{SERVICE_ACCOUNT}")
        pod_role.assume_role_policy.add_statements(iam.PolicyStatement(
            actions=["sts:TagSession"], principals=[iam.ServicePrincipal("pods.eks.amazonaws.com")]))
        if assume_role_arn:
            # Pod Identity sessions carry transitive session tags, so chaining into another role also
            # needs sts:TagSession (here, and in the invoker role's trust policy).
            pod_role.add_to_policy(iam.PolicyStatement(actions=["sts:AssumeRole", "sts:TagSession"],
                                                       resources=[assume_role_arn]))
        else:
            pod_role.add_to_policy(iam.PolicyStatement(
                actions=["sagemaker:InvokeEndpoint", "sagemaker:InvokeEndpointWithResponseStream"],
                resources=endpoint_arns(config, self.account)))
            pod_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:GetItem"], resources=[f"arn:aws:dynamodb:{region}:{self.account}:table/{table_name}"]))
        eks.CfnPodIdentityAssociation(self, "RouterPodIdentity", cluster_name=cluster.ref, namespace=NAMESPACE,
                                      service_account=SERVICE_ACCOUNT, role_arn=pod_role.role_arn)

        for i, arn in enumerate(admin_principals):
            eks.CfnAccessEntry(self, f"Admin{i}", cluster_name=cluster.ref, principal_arn=arn, access_policies=[
                eks.CfnAccessEntry.AccessPolicyProperty(
                    policy_arn="arn:aws:eks::aws:cluster-access-policy/AmazonEKSEditPolicy",
                    access_scope=eks.CfnAccessEntry.AccessScopeProperty(type="namespace", namespaces=[NAMESPACE]))])

        # ---------------------------------------------------------------- check image and Job
        image = ecr_assets.DockerImageAsset(
            self, "CheckImage", directory=str(ROOT), file="infra/eks/Dockerfile",
            platform=ecr_assets.Platform.LINUX_AMD64, ignore_mode=IgnoreMode.DOCKER,
            exclude=["*", "!src/xr_overflow/*.py", "!infra/eks/*"])
        env = {
            "XR_WORKLOAD": workload.id, "XR_TABLE": table_name, "XR_TABLE_REGION": region,
            "XR_CHECK_REGIONS": ",".join(workload.allowed_regions or sorted(workload.endpoints)),
            "XR_ENDPOINT_URLS": json.dumps(endpoint_urls or {}, separators=(",", ":")),
            "XR_ASSUME_ROLE_ARN": assume_role_arn or "", "XR_CHECK_COUNT": "20",
            "AWS_REGION": region, "AWS_STS_REGIONAL_ENDPOINTS": "regional",
        }
        CfnOutput(self, "ClusterName", value=cluster.ref)
        CfnOutput(self, "ClusterEndpoint", value=cluster.attr_endpoint)
        CfnOutput(self, "RouterPodRoleArn", value=pod_role.role_arn)
        CfnOutput(self, "CheckImageUri", value=image.image_uri)
        CfnOutput(self, "CheckJobManifest", description="kubectl apply -f - (from a host that reaches the private API)",
                  value=json.dumps(job_manifest(image.image_uri, env), separators=(",", ":")))

    def _flow_logs(self, vpc: ec2.CfnVPC) -> None:
        flow = logs.LogGroup(self, "FlowLogs", retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.DESTROY)
        flow.node.default_child.add_metadata("checkov", {"skip": [
            {"id": "CKV_AWS_158", "comment": "Flow logs hold addresses and ports only; CloudWatch Logs encrypts at rest."}]})
        flow.node.default_child.add_metadata("guard", {"SuppressedRules": ["CLOUDWATCH_LOG_GROUP_ENCRYPTED"]})
        role = iam.Role(self, "FlowLogRole", assumed_by=iam.ServicePrincipal("vpc-flow-logs.amazonaws.com"))
        role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
            resources=[flow.log_group_arn, f"{flow.log_group_arn}:*"]))
        role.node.find_child("DefaultPolicy").node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{
            "id": "AwsSolutions-IAM5", "reason": "Log streams of this flow log group only: stream names are created by "
            "the VPC Flow Logs service."}]})
        ec2.CfnFlowLog(self, "Flow", resource_id=vpc.ref, resource_type="VPC", traffic_type="ALL",
                       log_destination_type="cloud-watch-logs", log_group_name=flow.log_group_name,
                       deliver_logs_permission_arn=role.role_arn)


def job_manifest(image: str, env: dict[str, str]) -> dict:
    """A List with the service account and a Job that runs the check once (kept 1 h after it ends)."""
    return {"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": SERVICE_ACCOUNT, "namespace": NAMESPACE},
         "automountServiceAccountToken": False},
        {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "xr-router-check", "namespace": NAMESPACE},
         "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 3600, "template": {"spec": {
             "serviceAccountName": SERVICE_ACCOUNT, "automountServiceAccountToken": False, "restartPolicy": "Never",
             "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
             "containers": [{
                 "name": "check", "image": image,
                 "env": [{"name": k, "value": v} for k, v in env.items()],
                 "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"memory": "256Mi"}},
                 "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                     "capabilities": {"drop": ["ALL"]}},
                 # The root file system is read-only; /tmp is the pod's own emptyDir.
                 "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}]}],  # nosec B108 - /tmp is a per-pod emptyDir, not a shared host path
             "volumes": [{"name": "tmp", "emptyDir": {}}]}}}}]}


def caller_eks_stack(app, config: Config, account: str | None, ctx) -> Stack:
    from aws_cdk import Environment
    nid = str(ctx("caller_eks"))
    net = next((n for n in config.caller_networks if n.id == nid), None)
    if net is None:
        raise SystemExit(f"-c caller_eks={nid}: no [[caller_networks]] entry with that id")
    urls = json.loads(ctx("caller_eks_endpoint_urls") or "{}")
    if not isinstance(urls, dict) or not all(str(v).startswith("https://") for v in urls.values()):
        raise SystemExit("-c caller_eks_endpoint_urls must be a JSON object of Region to https:// URL")
    admins = tuple(a.strip() for a in str(ctx("caller_eks_admin_principals") or "").split(",") if a.strip())
    return CallerEksStack(
        app, f"XrOverflowCallerEks-{net.id}", net=net, config=config,
        table_name=ctx("table_name") or "xr-overflow-state", workload_id=ctx("caller_eks_workload"),
        transit_gateway=ctx("caller_eks_transit_gateway"), endpoint_urls=urls,
        assume_role_arn=ctx("caller_eks_assume_role_arn"), admin_principals=admins,
        env=Environment(account=account, region=net.region),
        description=f"xr-overflow: test caller, private EKS cluster in {net.region} for callers {net.id}")
