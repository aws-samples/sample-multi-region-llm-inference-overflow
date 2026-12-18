# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""One Region of the EKS serving side, as a reference: a VPC and an EKS Auto Mode cluster ready for
the controller (API authentication, built-in load balancing, block storage, the general-purpose and
system NodePools). GPU NodePools, the model Deployment and the entry point are Kubernetes objects;
see manifests/ next to this file and docs/eks.md.

Deploy once per Region:

    cd infra/eks/serving
    cdk deploy -c cluster_name=ai-euc1 -c allow_cidrs=203.0.113.4/32   # who may reach the API endpoint
               [-c model_buckets=my-models-eu-central-1]                # S3 weights: Pod Identity role for llm/model-reader

This is the sandbox and test shape. A production cluster has its own VPC design, private API endpoint,
logging, and add-ons (CloudWatch Observability for the vLLM metrics, Pod Identity, ...).
"""

from __future__ import annotations

from aws_cdk import CfnOutput, RemovalPolicy, Stack, Tags
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_eks as eks
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from constructs import Construct


class ServingStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, cluster_name: str, allow_cidrs: list[str],
                 model_buckets: list[str] = (), model_namespace: str = "llm", model_service_account: str = "model-reader",
                 kubernetes_version: str | None = None, **kw) -> None:
        super().__init__(scope, cid, **kw)

        vpc = ec2.Vpc(self, "Vpc", max_azs=2, nat_gateways=1,
                      subnet_configuration=[
                          ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=20),
                          ec2.SubnetConfiguration(name="private", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=20)])
        for s in vpc.public_subnets:   # Auto Mode's load balancing discovers subnets by these tags
            Tags.of(s).add("kubernetes.io/role/elb", "1")
        for s in vpc.private_subnets:
            Tags.of(s).add("kubernetes.io/role/internal-elb", "1")
        for s in vpc.public_subnets:   # scanner exceptions, with the reason (read by cfn-guard and checkov)
            s.node.default_child.add_metadata("guard", {"SuppressedRules": ["SUBNET_AUTO_ASSIGN_PUBLIC_IP_DISABLED"]})
            s.node.default_child.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_130", "comment": _PUBLIC_SUBNET}]})
            route = s.node.try_find_child("DefaultRoute")   # 0.0.0.0/0 to the internet gateway, on the route resource
            if route is not None:
                route.add_metadata("guard", {"SuppressedRules": ["NO_UNRESTRICTED_ROUTE_TO_IGW"]})
        _flow_logs(self, vpc)

        cluster_role = iam.Role(self, "ClusterRole", assumed_by=iam.ServicePrincipal("eks.amazonaws.com"),
                                managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(n) for n in (
                                    "AmazonEKSClusterPolicy", "AmazonEKSComputePolicy", "AmazonEKSBlockStoragePolicy",
                                    "AmazonEKSLoadBalancingPolicy", "AmazonEKSNetworkingPolicy")])
        # Auto Mode needs sts:TagSession on the cluster role's trust policy.
        cluster_role.assume_role_policy.add_statements(iam.PolicyStatement(
            actions=["sts:TagSession"], principals=[iam.ServicePrincipal("eks.amazonaws.com")]))
        node_role = iam.Role(self, "NodeRole", assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
                             managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(n) for n in (
                                 "AmazonEKSWorkerNodeMinimalPolicy", "AmazonEC2ContainerRegistryPullOnly")])
        for role in (cluster_role, node_role):
            role.node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{"id": "AwsSolutions-IAM4", "reason": (
                "The AWS managed policies EKS Auto Mode documents for its cluster role and node role; EKS updates "
                "them as Auto Mode gains features.")}]})

        cluster = eks.CfnCluster(
            # No version pinned by default: EKS creates the current default (standard support). A pinned minor
            # goes to extended support within about 14 months and costs 6x per cluster-hour (the 1.33 notice).
            self, "Cluster", name=cluster_name, version=kubernetes_version, role_arn=cluster_role.role_arn,
            access_config=eks.CfnCluster.AccessConfigProperty(
                authentication_mode="API", bootstrap_cluster_creator_admin_permissions=True),
            compute_config=eks.CfnCluster.ComputeConfigProperty(
                enabled=True, node_pools=["general-purpose", "system"], node_role_arn=node_role.role_arn),
            kubernetes_network_config=eks.CfnCluster.KubernetesNetworkConfigProperty(
                elastic_load_balancing=eks.CfnCluster.ElasticLoadBalancingProperty(enabled=True)),
            storage_config=eks.CfnCluster.StorageConfigProperty(
                block_storage=eks.CfnCluster.BlockStorageProperty(enabled=True)),
            resources_vpc_config=eks.CfnCluster.ResourcesVpcConfigProperty(
                # Private subnets only: Auto Mode's built-in NodeClass places nodes in the cluster's subnets,
                # and a node in a public subnet gets a public IP and leaves through it instead of the NAT
                # gateway (round 18: pods in the home cluster reached the other Region's ALB from a node
                # address, not the NAT address the ALB allowed). Load balancers find the public subnets by
                # the kubernetes.io/role/elb tag above, not through this list.
                subnet_ids=[s.subnet_id for s in vpc.private_subnets],
                endpoint_public_access=True, endpoint_private_access=True, public_access_cidrs=allow_cidrs),
            logging=eks.CfnCluster.LoggingProperty(cluster_logging=eks.CfnCluster.ClusterLoggingProperty(
                enabled_types=[eks.CfnCluster.LoggingTypeConfigProperty(type=t) for t in ("api", "audit", "authenticator")])),
            tags=[{"key": "xr:managed-by", "value": "xr-overflow-serving"}])
        cluster.node.add_dependency(cluster_role)
        cluster.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_58", "comment": (
            "EKS envelope-encrypts all Kubernetes API data, Secrets included, by default (KMS provider v2 with an "
            "AWS owned key, Kubernetes 1.28+). Add encryption_config with a customer managed key if your policy "
            "requires one.")}]})

        if model_buckets:
            # Model weights from S3 (k8s/vllm.yaml with [workloads.eks_blueprint] model_s3): the blueprint's pods run
            # as `model_service_account` in `model_namespace`; EKS Pod Identity (built into Auto Mode) gives them
            # this role, which may only read the listed buckets.
            arns = [f"arn:aws:s3:::{b}" for b in model_buckets]
            reader = iam.Role(self, "ModelReaderRole", assumed_by=iam.ServicePrincipal("pods.eks.amazonaws.com"),
                              description="Reads model weights for the vLLM pods of this cluster")
            reader.assume_role_policy.add_statements(iam.PolicyStatement(
                actions=["sts:TagSession"], principals=[iam.ServicePrincipal("pods.eks.amazonaws.com")]))
            reader.add_to_policy(iam.PolicyStatement(sid="ReadModelWeights", actions=["s3:GetObject"],
                                                     resources=[f"{a}/*" for a in arns]))
            reader.add_to_policy(iam.PolicyStatement(sid="ListModelBuckets", actions=["s3:ListBucket", "s3:GetBucketLocation"],
                                                     resources=arns))
            reader.node.find_child("DefaultPolicy").node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{
                "id": "AwsSolutions-IAM5", "reason": "Read-only access to the objects of the listed model buckets; the "
                "weights are many objects whose names change with each model version."}]})
            assoc = eks.CfnPodIdentityAssociation(self, "ModelReader", cluster_name=cluster_name, namespace=model_namespace,
                                                  service_account=model_service_account, role_arn=reader.role_arn)
            assoc.node.add_dependency(cluster)
            CfnOutput(self, "ModelReaderRoleArn", value=reader.role_arn)

        CfnOutput(self, "ClusterName", value=cluster_name)
        CfnOutput(self, "ClusterEndpoint", value=cluster.attr_endpoint)
        CfnOutput(self, "ClusterArn", value=cluster.attr_arn)
        CfnOutput(self, "VpcId", value=vpc.vpc_id)
        CfnOutput(self, "PublicSubnets", value=",".join(s.subnet_id for s in vpc.public_subnets))
        # For manifests/gpu-nodeclass.yaml (a NodeClass that selects a capacity reservation): the node role
        # Auto Mode uses and the private subnets the nodes belong in.
        CfnOutput(self, "NodeRoleName", value=node_role.role_name)
        CfnOutput(self, "PrivateSubnets", value=",".join(s.subnet_id for s in vpc.private_subnets))


_PUBLIC_SUBNET = ("Public subnets hold only the NAT gateway and internet-facing load balancers (kubernetes.io/role/elb); "
                  "the cluster and its nodes use the private subnets.")


def _flow_logs(scope: Construct, vpc: ec2.Vpc) -> None:
    """VPC flow logs to CloudWatch Logs, one month."""
    group = logs.LogGroup(scope, "FlowLogs", retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.DESTROY)
    group.node.default_child.add_metadata("checkov", {"skip": [
        {"id": "CKV_AWS_158", "comment": "Flow logs hold addresses and ports only; CloudWatch Logs encrypts at rest."}]})
    group.node.default_child.add_metadata("guard", {"SuppressedRules": ["CLOUDWATCH_LOG_GROUP_ENCRYPTED"]})
    role = iam.Role(scope, "FlowLogRole", assumed_by=iam.ServicePrincipal("vpc-flow-logs.amazonaws.com"))
    role.add_to_policy(iam.PolicyStatement(
        actions=["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
        resources=[group.log_group_arn, f"{group.log_group_arn}:*"]))
    role.node.find_child("DefaultPolicy").node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{
        "id": "AwsSolutions-IAM5", "reason": "Log streams of this flow log group only: stream names are created by "
        "the VPC Flow Logs service."}]})
    ec2.CfnFlowLog(scope, "Flow", resource_id=vpc.vpc_id, resource_type="VPC", traffic_type="ALL",
                   log_destination_type="cloud-watch-logs", log_group_name=group.log_group_name,
                   deliver_logs_permission_arn=role.role_arn)
