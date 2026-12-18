# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Synth checks for the private controller ([controller_network], -c private_controller=true). No AWS access."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "infra"))

from controller_network import ControllerEndpointsStack, check_service_urls  # noqa: E402
from xr_overflow.config import load_config  # noqa: E402
from xr_overflow_stack import XrOverflowStack  # noqa: E402

TOML = """
[controller_network]
region = "eu-west-1"
[controller_network.transit_gateways]
eu-west-1 = "tgw-0123456789abcdef0"
eu-north-1 = "tgw-0123456789abcdef2"
eu-central-1 = "tgw-0123456789abcdef1"

[[workloads]]
id = "llm"
home = "eu-central-1"
allowed_regions = ["eu-central-1", "eu-north-1"]
[workloads.endpoints.eu-central-1]
name = "home"
min = 1
[workloads.endpoints.eu-north-1]
name = "fb"
inference_component = "fb-ic"
min = 0
"""
SERVICES = ("sagemaker", "application-autoscaling", "cloudwatch", "service-quotas")
URLS = {r: {s: f"https://vpce-{r}-{s}.example" for s in SERVICES} for r in ("eu-central-1", "eu-north-1")}


def config():
    path = Path(tempfile.mkdtemp()) / "config.toml"
    path.write_text(TOML)
    return load_config(str(path), env={}), path


def app():
    return cdk.App(outdir=tempfile.mkdtemp())


class ControllerStack(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c, path = config()
        cls.t = Template.from_stack(XrOverflowStack(app(), "X", config=c, config_path=path, dry_run=False,
                                                    private_controller_urls=URLS,
                                                    env=cdk.Environment(account="111122223333", region="eu-west-1")))

    def _controller(self):
        fns = [f for f in self.t.find_resources("AWS::Lambda::Function").values()
               if f["Properties"].get("Handler") == "xr_overflow.handler.handler"]
        return fns[0]["Properties"]

    def test_lambda_in_the_vpc_with_the_urls(self):
        p = self._controller()
        self.assertEqual(len(p["VpcConfig"]["SubnetIds"]), 2)
        self.assertEqual(json.loads(p["Environment"]["Variables"]["XR_SERVICE_URLS"]), URLS)

    def test_no_internet_path(self):
        for kind in ("AWS::EC2::InternetGateway", "AWS::EC2::NatGateway", "AWS::EC2::EIP"):
            self.t.resource_count_is(kind, 0)

    def test_own_region_endpoints_with_private_dns(self):
        eps = self.t.find_resources("AWS::EC2::VPCEndpoint")
        names = {e["Properties"]["ServiceName"]: e["Properties"].get("PrivateDnsEnabled") for e in eps.values()}
        for svc in ("sagemaker.api", "application-autoscaling", "monitoring", "servicequotas"):
            self.assertTrue(names[f"com.amazonaws.eu-west-1.{svc}"], svc)
        self.assertIn("com.amazonaws.eu-west-1.dynamodb", names)

    def test_endpoints_admit_https_from_the_vpc_only_and_nothing_admits_anything_else(self):
        for sg in self.t.find_resources("AWS::EC2::SecurityGroup").values():
            for rule in sg["Properties"].get("SecurityGroupIngress", []):
                self.assertEqual((rule["CidrIp"], rule["FromPort"], rule["ToPort"]), ("10.254.255.0/24", 443, 443))

    def test_routes_to_the_other_regions_endpoint_vpcs(self):
        for cidr in ("10.254.0.0/24", "10.254.1.0/24"):
            self.t.has_resource_properties("AWS::EC2::Route", {"DestinationCidrBlock": cidr,
                                                               "TransitGatewayId": "tgw-0123456789abcdef0"})

    def test_eni_permissions(self):
        doc = json.dumps([p["Properties"]["PolicyDocument"] for p in self.t.find_resources("AWS::IAM::Policy").values()])
        self.assertIn("ec2:CreateNetworkInterface", doc)


class EndpointStack(unittest.TestCase):
    def test_four_endpoints_without_private_dns_and_https_from_the_controller_only(self):
        c, _ = config()
        t = Template.from_stack(ControllerEndpointsStack(app(), "N", net=c.controller_network, region="eu-north-1",
                                                         env=cdk.Environment(account="111122223333",
                                                                             region="eu-north-1")))
        eps = t.find_resources("AWS::EC2::VPCEndpoint").values()
        self.assertEqual(sorted(e["Properties"]["ServiceName"] for e in eps), sorted(
            f"com.amazonaws.eu-north-1.{s}" for s in ("sagemaker.api", "application-autoscaling", "monitoring",
                                                      "servicequotas")))
        self.assertTrue(all(e["Properties"]["PrivateDnsEnabled"] is False for e in eps))
        (sg,) = t.find_resources("AWS::EC2::SecurityGroup").values()
        self.assertEqual([r["CidrIp"] for r in sg["Properties"]["SecurityGroupIngress"]], ["10.254.255.0/24"])
        t.has_resource_properties("AWS::EC2::TransitGatewayAttachment", {"TransitGatewayId": "tgw-0123456789abcdef2"})
        self.assertIn("ServiceUrls", t.find_outputs("*"))


class ServiceUrls(unittest.TestCase):
    def test_every_region_and_service_is_required(self):
        c, _ = config()
        self.assertEqual(check_service_urls(c.controller_network, json.dumps(URLS)), URLS)
        partial = {"eu-north-1": URLS["eu-north-1"]}
        with self.assertRaises(SystemExit) as e:
            check_service_urls(c.controller_network, json.dumps(partial))
        self.assertIn("eu-central-1.sagemaker", str(e.exception))


if __name__ == "__main__":
    unittest.main()
