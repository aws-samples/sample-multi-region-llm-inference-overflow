# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Synth checks for the optional test caller stack (private EKS cluster). No AWS access, no Docker."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "infra"))

from caller_eks import CallerEksStack, job_manifest  # noqa: E402
from xr_overflow.config import parse_config  # noqa: E402

ENV = cdk.Environment(account="111122223333", region="eu-central-1")
RAW = {"workloads": [{"id": "llm", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1"],
                      "endpoints": {"eu-central-1": {"name": "Home", "inference_component": "home-ic", "min": 1},
                                    "eu-north-1": {"name": "fb", "min": 1}}}],
       "caller_networks": [{"id": "eks", "region": "eu-central-1", "mode": "private", "cidrs": ["10.40.0.0/16"],
                            "transit_gateways": {"eu-north-1": "tgw-0123456789abcdef0"}},
                           {"id": "batch", "region": "eu-central-1", "mode": "nat", "cidrs": ["10.50.0.0/16"]}]}
CONFIG = parse_config(RAW, {})


def stack(**kw):
    return CallerEksStack(cdk.App(outdir=tempfile.mkdtemp()), "E", net=CONFIG.caller_networks[0], config=CONFIG,
                          table_name="xr-overflow-state", env=ENV, **kw)


class SameAccount(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = Template.from_stack(stack(transit_gateway="tgw-0aaaaaaaaaaaaaaaa",
                                          endpoint_urls={"eu-north-1": "https://vpce-1.example"},
                                          admin_principals=("arn:aws:iam::111122223333:role/ops",)))

    def test_no_internet_path(self):
        for kind in ("AWS::EC2::InternetGateway", "AWS::EC2::NatGateway", "AWS::EC2::EIP"):
            self.t.resource_count_is(kind, 0)

    def test_cluster_api_is_private(self):
        self.t.has_resource_properties("AWS::EKS::Cluster", {
            "ResourcesVpcConfig": {"EndpointPrivateAccess": True, "EndpointPublicAccess": False},
            "AccessConfig": {"AuthenticationMode": "API", "BootstrapClusterCreatorAdminPermissions": False}})

    def test_endpoints_a_private_cluster_needs(self):
        names = [json.dumps(r["Properties"]["ServiceName"]) for r in
                 self.t.find_resources("AWS::EC2::VPCEndpoint").values()]
        for svc in ("ec2", "ecr.api", "ecr.dkr", "sts", "eks", "eks-auth", "sagemaker.runtime", "s3", "dynamodb"):
            self.assertTrue(any(f"eu-central-1.{svc}\"" in n for n in names), svc)

    def test_https_only_from_the_vpc(self):
        sgs = self.t.find_resources("AWS::EC2::SecurityGroup")
        for sg in sgs.values():
            for rule in sg["Properties"].get("SecurityGroupIngress", []):
                self.assertEqual((rule["CidrIp"], rule["FromPort"], rule["ToPort"]), ("10.40.0.0/16", 443, 443))

    def test_pod_role_invokes_only_the_workload(self):
        policies = self.t.find_resources("AWS::IAM::Policy")
        doc = json.dumps([p["Properties"]["PolicyDocument"] for p in policies.values()])
        self.assertIn("endpoint/home", doc)                      # lower case, as in SageMaker ARNs
        self.assertIn("inference-component/home-ic", doc)
        self.assertIn("table/xr-overflow-state", doc)
        self.assertNotIn("sts:AssumeRole\"", doc)
        self.t.has_resource_properties("AWS::EKS::PodIdentityAssociation",
                                       {"Namespace": "default", "ServiceAccount": "xr-router"})

    def test_routes_to_endpoint_vpcs_over_the_tgw(self):
        self.t.has_resource_properties("AWS::EC2::Route", {"DestinationCidrBlock": "10.255.0.0/24",
                                                           "TransitGatewayId": "tgw-0aaaaaaaaaaaaaaaa"})

    def test_admin_access_is_namespace_scoped(self):
        self.t.has_resource_properties("AWS::EKS::AccessEntry", {"AccessPolicies": [{
            "PolicyArn": Match.string_like_regexp("AmazonEKSEditPolicy"),
            "AccessScope": {"Type": "namespace", "Namespaces": ["default"]}}]})


class OtherAccount(unittest.TestCase):
    def test_pod_role_only_assumes_the_invoker_role(self):
        t = Template.from_stack(stack(assume_role_arn="arn:aws:iam::444455556666:role/xr-invoker"))
        doc = json.dumps([p["Properties"]["PolicyDocument"] for p in t.find_resources("AWS::IAM::Policy").values()])
        self.assertIn("arn:aws:iam::444455556666:role/xr-invoker", doc)
        self.assertNotIn("sagemaker:InvokeEndpoint", doc)
        self.assertNotIn("dynamodb:GetItem", doc)


class Manifest(unittest.TestCase):
    def test_job_is_locked_down(self):
        m = job_manifest("img", {"A": "1"})
        pod = m["items"][1]["spec"]["template"]["spec"]
        c = pod["containers"][0]
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
        self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])

    def test_nat_mode_is_refused(self):
        with self.assertRaises(ValueError):
            CallerEksStack(cdk.App(outdir=tempfile.mkdtemp()), "E", net=CONFIG.caller_networks[1], config=CONFIG,
                           table_name="t", env=ENV)


if __name__ == "__main__":
    unittest.main()
