# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Optional network for callers in a VPC without internet access ([[caller_networks]], -c caller_network=true).

mode = "private": one stack per Region to reach. Each has a small VPC with no internet gateway and no
NAT, an interface endpoint for SageMaker Runtime in two Availability Zones, and an attachment to your
Transit Gateway in that Region. The endpoint's security group admits HTTPS only from the callers'
CIDRs. Private DNS is off: callers use the endpoint's own DNS name (a public record that resolves to
its private addresses), so no Route 53 zone is needed. The stack outputs that URL for XR_ENDPOINT_URLS.
Your side: route the endpoint VPC's CIDR from the callers' VPC to the Transit Gateway, and between
Transit Gateways if the Regions differ (peering attachment with static routes).

mode = "nat": one stack in the callers' Region with an AWS Network Firewall rule group that allows
outbound TLS and HTTP only to the SageMaker Runtime host names of the workload's Regions (plus the
DynamoDB table and any extra_domains). Add it to the firewall policy in front of your NAT gateway.
"""

from __future__ import annotations

import ipaddress

from aws_cdk import CfnOutput, CfnTag, Fn, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_networkfirewall as nfw
from constructs import Construct

from xr_overflow.config import CallerNetwork


def egress_domains(net: CallerNetwork) -> list[str]:
    """Host names a NAT-mode caller needs: every Region's SageMaker Runtime, its DynamoDB replica."""
    return sorted({*(f"runtime.sagemaker.{r}.amazonaws.com" for r in net.regions),
                   f"dynamodb.{net.region}.amazonaws.com", *net.extra_domains})


def endpoint_vpc(scope: Construct, *, name: str, cidr: str, region: str, tgw: str, allowed: tuple[str, ...],
                 services: dict[str, str], who: str, sg_description: str) -> dict[str, ec2.CfnVPCEndpoint]:
    """A VPC with no internet or NAT gateway, interface endpoints (private DNS off) that admit HTTPS only
    from `allowed`, flow logs, and an attachment to `tgw` with routes back to `allowed`.

    `services` maps a logical ID to an endpoint service suffix (for example "sagemaker.runtime")."""
    vpc = ec2.CfnVPC(scope, "Vpc", cidr_block=cidr, enable_dns_support=True, enable_dns_hostnames=True,
                     tags=[CfnTag(key="Name", value=name)])
    subnets, tables = [], []
    for i, sub in enumerate(ipaddress.ip_network(cidr).subnets(prefixlen_diff=1)):
        sn = ec2.CfnSubnet(scope, f"Subnet{i}", vpc_id=vpc.ref, cidr_block=str(sub),
                           availability_zone=Fn.select(i, Fn.get_azs()),
                           tags=[CfnTag(key="Name", value=f"{name}-{i}")])
        rt = ec2.CfnRouteTable(scope, f"RouteTable{i}", vpc_id=vpc.ref, tags=[CfnTag(key="Name", value=f"{name}-{i}")])
        ec2.CfnSubnetRouteTableAssociation(scope, f"Assoc{i}", subnet_id=sn.ref, route_table_id=rt.ref)
        subnets.append(sn)
        tables.append(rt)
    flow_logs(scope, vpc)
    sg = ec2.CfnSecurityGroup(
        scope, "EndpointSg", vpc_id=vpc.ref, group_description=sg_description,
        security_group_ingress=[ec2.CfnSecurityGroup.IngressProperty(
            ip_protocol="tcp", from_port=443, to_port=443, cidr_ip=c, description=f"HTTPS from {who} {c}")
            for c in allowed],
        # No egress: the interface endpoints only answer; replies to allowed requests pass statefully.
        security_group_egress=[ec2.CfnSecurityGroup.EgressProperty(
            ip_protocol="icmp", from_port=252, to_port=86, cidr_ip="255.255.255.255/32", description="no egress")],
        tags=[CfnTag(key="Name", value=name)])
    endpoints = {logical: ec2.CfnVPCEndpoint(
        scope, logical, vpc_id=vpc.ref, vpc_endpoint_type="Interface", service_name=f"com.amazonaws.{region}.{svc}",
        private_dns_enabled=False, subnet_ids=[x.ref for x in subnets], security_group_ids=[sg.ref])
        for logical, svc in services.items()}
    attachment = ec2.CfnTransitGatewayAttachment(scope, "TgwAttachment", transit_gateway_id=tgw, vpc_id=vpc.ref,
                                                 subnet_ids=[x.ref for x in subnets],
                                                 tags=[CfnTag(key="Name", value=name)])
    for i, rt in enumerate(tables):
        for k, c in enumerate(allowed):  # return traffic goes back over the Transit Gateway
            route = ec2.CfnRoute(scope, f"ToCallers{i}x{k}", route_table_id=rt.ref, destination_cidr_block=c,
                                 transit_gateway_id=tgw)
            route.node.add_dependency(attachment)
    vpc.add_metadata("checkov", {"skip": [{"id": "CKV2_AWS_12", "comment": (
        "Nothing uses the default security group, and the VPC has no internet or NAT gateway.")}]})
    CfnOutput(scope, "EndpointVpcCidr", value=cidr, description="route this CIDR from the callers' VPC to the TGW")
    CfnOutput(scope, "TransitGatewayAttachmentId", value=attachment.ref)
    return endpoints


def endpoint_url(endpoint: ec2.CfnVPCEndpoint) -> str:
    """The first DNS entry is the Regional endpoint-specific name: "<hosted zone id>:<name>"."""
    return Fn.join("", ["https://", Fn.select(1, Fn.split(":", Fn.select(0, endpoint.attr_dns_entries)))])


def flow_logs(scope: Construct, vpc: ec2.CfnVPC) -> None:
    flow = logs.LogGroup(scope, "FlowLogs", retention=logs.RetentionDays.ONE_MONTH,
                         removal_policy=RemovalPolicy.DESTROY)
    flow.node.default_child.add_metadata("checkov", {"skip": [
        {"id": "CKV_AWS_158", "comment": "Flow logs hold addresses and ports only; CloudWatch Logs encrypts at rest."}]})
    flow.node.default_child.add_metadata("guard", {"SuppressedRules": ["CLOUDWATCH_LOG_GROUP_ENCRYPTED"]})
    flow_role = iam.Role(scope, "FlowLogRole", assumed_by=iam.ServicePrincipal("vpc-flow-logs.amazonaws.com"))
    flow_role.add_to_policy(iam.PolicyStatement(
        actions=["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
        resources=[flow.log_group_arn, f"{flow.log_group_arn}:*"]))
    flow_role.node.find_child("DefaultPolicy").node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{
        "id": "AwsSolutions-IAM5", "reason": "Log streams of this flow log group only: stream names are created by "
        "the VPC Flow Logs service."}]})
    ec2.CfnFlowLog(scope, "Flow", resource_id=vpc.ref, resource_type="VPC", traffic_type="ALL",
                   log_destination_type="cloud-watch-logs", log_group_name=flow.log_group_name,
                   deliver_logs_permission_arn=flow_role.role_arn)


class EndpointVpcStack(Stack):
    """mode = private: a SageMaker Runtime interface endpoint in `region`, reachable over your Transit Gateway.

    Plain CloudFormation resources with Fn::GetAZs, so synth needs no AWS access (no AZ lookup)."""

    def __init__(self, scope: Construct, construct_id: str, *, net: CallerNetwork, region: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        eps = endpoint_vpc(self, name=f"xr-overflow-{net.id}-{region}", cidr=net.endpoint_vpc_cidrs[region],
                           region=region, tgw=net.transit_gateways[region], allowed=net.cidrs,
                           services={"SageMakerRuntime": "sagemaker.runtime"}, who=f"callers {net.id}",
                           sg_description="SageMaker Runtime endpoint: HTTPS from the caller VPC only")
        CfnOutput(self, "EndpointUrl", value=endpoint_url(eps["SageMakerRuntime"]),
                  description=f"XR_ENDPOINT_URLS entry for {region}")


class EgressAllowListStack(Stack):
    """mode = nat: a Network Firewall rule group allowing only the SageMaker Runtime (and table) host names."""

    def __init__(self, scope: Construct, construct_id: str, *, net: CallerNetwork, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        domains = egress_domains(net)
        group = nfw.CfnRuleGroup(
            self, "AllowSageMakerRuntime", type="STATEFUL", capacity=max(100, 4 * len(domains)),
            rule_group_name=f"xr-overflow-{net.id}-egress",
            description="xr-overflow callers: HTTPS only to these SageMaker Runtime and DynamoDB host names",
            rule_group=nfw.CfnRuleGroup.RuleGroupProperty(
                rule_variables=nfw.CfnRuleGroup.RuleVariablesProperty(
                    ip_sets={"HOME_NET": nfw.CfnRuleGroup.IPSetProperty(definition=list(net.cidrs))}),
                rules_source=nfw.CfnRuleGroup.RulesSourceProperty(
                    rules_source_list=nfw.CfnRuleGroup.RulesSourceListProperty(
                        generated_rules_type="ALLOWLIST", target_types=["TLS_SNI", "HTTP_HOST"], targets=domains))))
        CfnOutput(self, "RuleGroupArn", value=group.attr_rule_group_arn,
                  description="add to the stateful rule groups of the firewall policy in front of your NAT gateway")
        CfnOutput(self, "AllowedDomains", value=", ".join(domains))


def _mask(cidr: str) -> int:
    return int(cidr.split("/")[1]) + 1  # two subnets, one per Availability Zone


def caller_network_stacks(app, config, account: str | None) -> list[Stack]:
    from aws_cdk import Environment
    stacks: list[Stack] = []
    for net in config.caller_networks:
        if net.mode == "private":
            for region in net.regions:
                stacks.append(EndpointVpcStack(app, f"XrOverflowNet-{net.id}-{region}", net=net, region=region,
                                               env=Environment(account=account, region=region),
                                               description=f"xr-overflow: SageMaker Runtime endpoint in {region} for "
                                                           f"callers {net.id} over Transit Gateway"))
        else:
            stacks.append(EgressAllowListStack(app, f"XrOverflowEgress-{net.id}", net=net,
                                               env=Environment(account=account, region=net.region),
                                               description=f"xr-overflow: NAT egress allow list for callers {net.id}"))
    return stacks
