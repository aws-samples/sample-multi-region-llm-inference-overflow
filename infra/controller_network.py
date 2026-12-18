# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Optional: a controller with no internet path ([controller_network], -c private_controller=true).

The controller calls SageMaker, Application Auto Scaling, CloudWatch and Service Quotas in every
workload Region, and DynamoDB in its own. With this option:

- XrOverflowCtlNet-<region>, one stack per workload Region other than the controller's: a VPC with no
  internet or NAT gateway, interface endpoints for those four services (private DNS off) that admit
  HTTPS only from the controller's VPC, flow logs, and an attachment to your Transit Gateway there.
  Its output ServiceUrls is that Region's entry of XR_SERVICE_URLS.
- In the controller stack: a VPC with the same four interface endpoints for its own Region (private
  DNS on), a DynamoDB gateway endpoint, an attachment to your Transit Gateway in that Region with
  routes to the other Regions' endpoint VPCs, and the Lambda in it. The controller uses the other
  Regions' endpoint-specific DNS names (XR_SERVICE_URLS), so no Route 53 zone is needed.

Your side: peer the Transit Gateways and add static routes both ways (endpoint VPC CIDRs toward the
peering in the controller's Region, the controller's CIDR toward it in the others).

Plain CloudFormation resources with Fn::GetAZs, so synth needs no AWS access.
"""

from __future__ import annotations

import ipaddress
import json

from aws_cdk import CfnOutput, CfnTag, Fn, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from constructs import Construct

from caller_network import endpoint_url, endpoint_vpc, flow_logs
from xr_overflow.config import CONTROLLER_SERVICES, ControllerNetwork


def _logical(svc: str) -> str:
    return "".join(p.title() for p in svc.replace("-", ".").split("."))


class ControllerEndpointsStack(Stack):
    """The controller's interface endpoints in one other Region, reachable over your Transit Gateway."""

    def __init__(self, scope: Construct, construct_id: str, *, net: ControllerNetwork, region: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        eps = endpoint_vpc(self, name=f"xr-overflow-controller-{region}", cidr=net.endpoint_vpc_cidrs[region],
                           region=region, tgw=net.transit_gateways[region], allowed=(net.cidr,),
                           services={_logical(s): s for s in CONTROLLER_SERVICES.values()}, who="the controller",
                           sg_description="xr-overflow controller endpoints: HTTPS from the controller VPC only")
        urls = {boto: endpoint_url(eps[_logical(svc)]) for boto, svc in CONTROLLER_SERVICES.items()}
        # One JSON object for -c controller_service_urls: {"<region>": <this>}.
        CfnOutput(self, "ServiceUrls", description=f"XR_SERVICE_URLS entry for {region}",
                  value=Fn.join("", ["{"] + sum(([("," if i else "") + json.dumps(k) + ':"', v, '"']
                                                  for i, (k, v) in enumerate(urls.items())), []) + ["}"]))


def controller_vpc(scope: Stack, net: ControllerNetwork) -> tuple[list[str], str]:
    """The controller's own VPC. Returns (subnet IDs, security group ID) for the Lambda."""
    region, cidr, name = net.region, net.cidr, "xr-overflow-controller"
    vpc = ec2.CfnVPC(scope, "ControllerVpc", cidr_block=cidr, enable_dns_support=True, enable_dns_hostnames=True,
                     tags=[CfnTag(key="Name", value=name)])
    vpc.add_metadata("checkov", {"skip": [{"id": "CKV2_AWS_12", "comment": (
        "Nothing uses the default security group, and the VPC has no internet or NAT gateway.")}]})
    subnets, tables = [], []
    for i, sub in enumerate(ipaddress.ip_network(cidr).subnets(prefixlen_diff=1)):
        sn = ec2.CfnSubnet(scope, f"ControllerSubnet{i}", vpc_id=vpc.ref, cidr_block=str(sub),
                           availability_zone=Fn.select(i, Fn.get_azs()), tags=[CfnTag(key="Name", value=f"{name}-{i}")])
        rt = ec2.CfnRouteTable(scope, f"ControllerRouteTable{i}", vpc_id=vpc.ref,
                               tags=[CfnTag(key="Name", value=f"{name}-{i}")])
        ec2.CfnSubnetRouteTableAssociation(scope, f"ControllerAssoc{i}", subnet_id=sn.ref, route_table_id=rt.ref)
        subnets.append(sn)
        tables.append(rt)
    flow_logs(_Scoped(scope, "ControllerVpcFlow"), vpc)

    endpoint_sg = ec2.CfnSecurityGroup(
        scope, "ControllerEndpointSg", vpc_id=vpc.ref, group_description="Controller endpoints: HTTPS from this VPC only",
        security_group_ingress=[ec2.CfnSecurityGroup.IngressProperty(
            ip_protocol="tcp", from_port=443, to_port=443, cidr_ip=cidr, description="HTTPS from the controller VPC")],
        security_group_egress=[ec2.CfnSecurityGroup.EgressProperty(
            ip_protocol="icmp", from_port=252, to_port=86, cidr_ip="255.255.255.255/32", description="no egress")],
        tags=[CfnTag(key="Name", value=f"{name}-endpoints")])
    for svc in CONTROLLER_SERVICES.values():
        ec2.CfnVPCEndpoint(scope, f"ControllerEp{_logical(svc)}", vpc_id=vpc.ref, vpc_endpoint_type="Interface",
                           service_name=f"com.amazonaws.{region}.{svc}", private_dns_enabled=True,
                           subnet_ids=[s.ref for s in subnets], security_group_ids=[endpoint_sg.ref])
    ec2.CfnVPCEndpoint(scope, "ControllerEpDynamodb", vpc_id=vpc.ref, vpc_endpoint_type="Gateway",
                       service_name=f"com.amazonaws.{region}.dynamodb", route_table_ids=[t.ref for t in tables])

    # The subnets have no internet route: HTTPS can only reach this VPC's endpoints, the DynamoDB gateway
    # endpoint (a prefix list per Region, so not named here) and the routed endpoint VPCs.
    lambda_sg = ec2.CfnSecurityGroup(
        scope, "ControllerLambdaSg", vpc_id=vpc.ref, group_description="Controller Lambda: no ingress, HTTPS out",
        security_group_egress=[ec2.CfnSecurityGroup.EgressProperty(
            ip_protocol="tcp", from_port=443, to_port=443, cidr_ip="0.0.0.0/0",
            description="HTTPS to AWS endpoints only: the route tables have no internet route")],
        tags=[CfnTag(key="Name", value=f"{name}-lambda")])
    lambda_sg.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_382", "comment": (
        "Egress is HTTPS only, from subnets whose route tables have no internet or NAT route.")}]})

    if net.endpoint_vpc_cidrs:
        tgw = net.transit_gateways[region]
        attachment = ec2.CfnTransitGatewayAttachment(scope, "ControllerTgwAttachment", transit_gateway_id=tgw,
                                                     vpc_id=vpc.ref, subnet_ids=[s.ref for s in subnets],
                                                     tags=[CfnTag(key="Name", value=name)])
        for i, rt in enumerate(tables):
            for r, c in sorted(net.endpoint_vpc_cidrs.items()):
                route = ec2.CfnRoute(scope, f"ControllerTo{r.replace('-', '')}{i}", route_table_id=rt.ref,
                                     destination_cidr_block=c, transit_gateway_id=tgw)
                route.node.add_dependency(attachment)
        CfnOutput(scope, "ControllerTgwAttachmentId", value=attachment.ref)
    CfnOutput(scope, "ControllerVpcCidr", value=cidr,
              description="route this CIDR toward the controller's Region in the other Regions' Transit Gateways")
    return [s.ref for s in subnets], lambda_sg.ref


class _Scoped(Construct):
    """A child scope so the flow-log resources get their own logical IDs in the controller stack."""


def put_in_vpc(fn, role: iam.Role, subnets: list[str], sg: str, service_urls: dict) -> None:
    """Attach the controller Lambda to its VPC and give it the other Regions' endpoint URLs."""
    cfn = fn.node.default_child
    cfn.vpc_config = {"subnetIds": subnets, "securityGroupIds": [sg]}
    cfn.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_116", "comment": (
        "Invoked once a minute with no retries; a missed poll is harmless.")}, {"id": "CKV_AWS_173", "comment": (
        "The variables hold names, a flag and endpoint URLs, no secrets.")}]})
    fn.add_environment("XR_SERVICE_URLS", json.dumps(service_urls, separators=(",", ":"), sort_keys=True))
    # The ENI permissions Lambda needs to run in a VPC (AWSLambdaVPCAccessExecutionRole without logs), in a
    # policy of their own so the scanner exception below covers only them.
    eni = iam.Policy(fn, "VpcNetworkInterfaces", roles=[role], statements=[iam.PolicyStatement(
        sid="LambdaVpcNetworkInterfaces",
        actions=["ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
                 "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses"],
        resources=["*"])])
    reason = ("Lambda creates the function's network interfaces with these actions; they are what "
              "AWSLambdaVPCAccessExecutionRole grants.")
    eni.node.default_child.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_111", "comment": reason},
                                                             {"id": "CKV_AWS_290", "comment": reason}]})
    eni.node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{"id": "AwsSolutions-IAM5",
                                                                           "reason": reason}]})
    fn.node.add_dependency(eni)  # the ENIs are created at deploy, before the first invoke


def check_service_urls(net: ControllerNetwork, raw: str | None) -> dict:
    """-c controller_service_urls: the ServiceUrls outputs of every XrOverflowCtlNet-<region> stack."""
    urls = json.loads(raw) if raw else {}
    missing = [f"{r}.{s}" for r in sorted(net.endpoint_vpc_cidrs) for s in CONTROLLER_SERVICES
               if not str(urls.get(r, {}).get(s, "")).startswith("https://")]
    if missing:
        raise SystemExit("-c private_controller=true needs -c controller_service_urls='{\"<region>\": <ServiceUrls "
                         "output of XrOverflowCtlNet-<region>>, ...}'; deploy those stacks first. Missing: "
                         + ", ".join(missing))
    return {r: urls[r] for r in sorted(net.endpoint_vpc_cidrs)}


def controller_endpoint_stacks(app, net: ControllerNetwork, account: str | None) -> list[Stack]:
    from aws_cdk import Environment
    return [ControllerEndpointsStack(app, f"XrOverflowCtlNet-{r}", net=net, region=r,
                                     env=Environment(account=account, region=r),
                                     description=f"xr-overflow: controller endpoints in {r} over Transit Gateway")
            for r in sorted(net.endpoint_vpc_cidrs)]
