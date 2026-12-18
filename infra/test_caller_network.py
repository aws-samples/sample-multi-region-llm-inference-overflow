# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Synth checks for the optional caller network stacks (no AWS access)."""

import sys
import tempfile
import unittest
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "infra"))

from caller_network import EgressAllowListStack, EndpointVpcStack, egress_domains  # noqa: E402
from xr_overflow.config import parse_config  # noqa: E402

ENV = cdk.Environment(account="111122223333", region="eu-north-1")
WORKLOADS = [{"id": "llm", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1"],
              "endpoints": {"eu-central-1": {"name": "home", "min": 1},
                            "eu-north-1": {"name": "fb", "inference_component": "fb-ic", "min": 0}}}]


def net(**kw):
    raw = {"workloads": WORKLOADS, "caller_networks": [{"id": "eks", "region": "eu-central-1",
                                                         "cidrs": ["10.0.0.0/16", "10.1.0.0/16"], **kw}]}
    return parse_config(raw, {}).caller_networks[0]


def app():
    return cdk.App(outdir=tempfile.mkdtemp())


class PrivateMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        n = net(mode="private", transit_gateways={"eu-north-1": "tgw-0123456789abcdef0"})
        cls.t = Template.from_stack(EndpointVpcStack(app(), "N", net=n, region="eu-north-1", env=ENV))

    def test_no_internet_path(self):
        self.t.resource_count_is("AWS::EC2::InternetGateway", 0)
        self.t.resource_count_is("AWS::EC2::NatGateway", 0)
        self.t.resource_count_is("AWS::EC2::Subnet", 2)
        self.t.has_resource_properties("AWS::EC2::VPC", {"CidrBlock": "10.255.0.0/24"})

    def test_endpoint_without_private_dns(self):
        self.t.has_resource_properties("AWS::EC2::VPCEndpoint", {
            "ServiceName": "com.amazonaws.eu-north-1.sagemaker.runtime", "VpcEndpointType": "Interface",
            "PrivateDnsEnabled": False})

    def test_only_https_from_the_callers(self):
        sgs = self.t.find_resources("AWS::EC2::SecurityGroup", {"Properties": {"GroupDescription": Match.string_like_regexp("caller VPC")}})
        (sg,) = sgs.values()
        ingress = sg["Properties"]["SecurityGroupIngress"]
        self.assertEqual(sorted(r["CidrIp"] for r in ingress), ["10.0.0.0/16", "10.1.0.0/16"])
        self.assertTrue(all(r["FromPort"] == r["ToPort"] == 443 and r["IpProtocol"] == "tcp" for r in ingress))
        self.assertEqual(sg["Properties"]["SecurityGroupEgress"][0]["CidrIp"], "255.255.255.255/32")  # none
        self.t.resource_count_is("AWS::Lambda::Function", 0)  # no custom resource helpers

    def test_attached_and_routed_to_the_transit_gateway(self):
        self.t.has_resource_properties("AWS::EC2::TransitGatewayAttachment", {"TransitGatewayId": "tgw-0123456789abcdef0"})
        routes = self.t.find_resources("AWS::EC2::Route", {"Properties": {"TransitGatewayId": "tgw-0123456789abcdef0"}})
        self.assertEqual(len(routes), 4)  # 2 subnets x 2 caller CIDRs
        self.t.has_output("EndpointUrl", {})
        self.t.resource_count_is("AWS::EC2::FlowLog", 1)


class NatMode(unittest.TestCase):
    def test_allow_list(self):
        n = net(mode="nat", extra_domains=["sts.eu-central-1.amazonaws.com"])
        self.assertEqual(egress_domains(n), ["dynamodb.eu-central-1.amazonaws.com", "runtime.sagemaker.eu-central-1.amazonaws.com",
                                             "runtime.sagemaker.eu-north-1.amazonaws.com", "sts.eu-central-1.amazonaws.com"])
        t = Template.from_stack(EgressAllowListStack(app(), "E", net=n, env=ENV))
        t.has_resource_properties("AWS::NetworkFirewall::RuleGroup", {"Type": "STATEFUL", "RuleGroup": {
            "RulesSource": {"RulesSourceList": {"GeneratedRulesType": "ALLOWLIST",
                                                "TargetTypes": ["TLS_SNI", "HTTP_HOST"],
                                                "Targets": egress_domains(n)}}}})


if __name__ == "__main__":
    unittest.main()
