# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Synth checks for the demo stacks. From the repo root: python -m unittest discover -s demo/tests -p test_stack.py"""
import sys
import tempfile
import unittest
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo")]

from constants import ROLE_NAME  # noqa: E402
from stack import DemoRegionStack  # noqa: E402
from profiles import CPU, GPU  # noqa: E402


def synth(kind="home", create_role=True, region="us-east-1", profile=GPU):
    app = cdk.App(outdir=tempfile.mkdtemp(prefix="xr-demo-test-"))
    s = DemoRegionStack(app, "T", profile=profile, kind=kind, role_name=ROLE_NAME, create_role=create_role,
                        env=cdk.Environment(account="111122223333", region=region))
    return Template.from_stack(s)


class DemoStack(unittest.TestCase):
    def test_home_is_capped_at_one_instance(self):
        t = synth()
        t.has_resource_properties("AWS::SageMaker::EndpointConfig", {"ProductionVariants": [Match.object_like({
            "ManagedInstanceScaling": {"Status": "ENABLED", "MinInstanceCount": 1, "MaxInstanceCount": 1},
            "InstancePools": [{"InstanceType": "ml.g6.2xlarge", "Priority": 1},
                              {"InstanceType": "ml.g6e.2xlarge", "Priority": 2},
                              {"InstanceType": "ml.g7.2xlarge", "Priority": 3}],
            "InferenceAmiVersion": "al2023-ami-sagemaker-inference-gpu-4-1"})]})

    def test_home_is_fixed_at_one_copy_without_policy(self):
        # A second copy cannot fit on the one instance; a pending scale-out never completes and the
        # controller would read home as stalled forever, so the spill would never close.
        t = synth()
        t.has_resource_properties("AWS::ApplicationAutoScaling::ScalableTarget",
                                  {"MinCapacity": 1, "MaxCapacity": 1,
                                   "ScalableDimension": "sagemaker:inference-component:DesiredCopyCount"})
        t.resource_count_is("AWS::ApplicationAutoScaling::ScalingPolicy", 0)

    def test_cold_scales_from_zero(self):
        t = synth(kind="cold", create_role=False, region="us-east-2")
        t.has_resource_properties("AWS::ApplicationAutoScaling::ScalableTarget", {"MinCapacity": 0})
        t.resource_count_is("AWS::IAM::Role", 0)

    def test_everything_is_tagged_and_destroyed_with_the_stack(self):
        t = synth()
        for rtype in ("AWS::SageMaker::Endpoint", "AWS::SageMaker::EndpointConfig", "AWS::SageMaker::Model",
                      "AWS::SageMaker::InferenceComponent", "AWS::IAM::Role"):
            found = t.find_resources(rtype)
            self.assertTrue(found, rtype)
            for r in found.values():
                self.assertIn(r.get("DeletionPolicy", "Delete"), ("Delete",), rtype)
                self.assertNotIn(r.get("DeletionPolicy"), ("Retain", "Snapshot", "RetainExceptOnCreate"), rtype)
                self.assertIn({"Key": "xr:demo", "Value": "true"}, r["Properties"]["Tags"], rtype)

    def test_cold_fallback_idles_at_zero_instances_and_home_keeps_one(self):
        cold = synth(kind="cold", create_role=False, region="us-east-2")
        cold.has_resource_properties("AWS::SageMaker::EndpointConfig", {"ProductionVariants": [Match.object_like({
            "ManagedInstanceScaling": {"Status": "ENABLED", "MinInstanceCount": 0, "MaxInstanceCount": 1}})]})
        home = synth()
        home.has_resource_properties("AWS::SageMaker::EndpointConfig", {"ProductionVariants": [Match.object_like({
            "ManagedInstanceScaling": {"Status": "ENABLED", "MinInstanceCount": 1, "MaxInstanceCount": 1}})]})

    def test_cpu_profile(self):
        t = synth(profile=CPU)
        t.has_resource_properties("AWS::SageMaker::EndpointConfig", {"ProductionVariants": [Match.object_like({
            "InstanceType": "ml.m5.2xlarge",
            "InstancePools": Match.absent(), "InferenceAmiVersion": Match.absent()})]})
        t.has_resource_properties("AWS::SageMaker::InferenceComponent", {"Specification": Match.object_like({
            "ComputeResourceRequirements": Match.object_like({"NumberOfCpuCoresRequired": 6})})})

    def test_warm_is_fixed_at_one_without_policy_or_role(self):
        t = synth(kind="warm", create_role=False, region="us-west-2")
        t.has_resource_properties("AWS::ApplicationAutoScaling::ScalableTarget", {"MinCapacity": 1, "MaxCapacity": 1})
        t.resource_count_is("AWS::ApplicationAutoScaling::ScalingPolicy", 0)
        t.resource_count_is("AWS::IAM::Role", 0)
        self.assertNotIn("RoleArn", t.to_json().get("Outputs", {}))

    def test_cold_has_no_policy_or_role_output(self):
        t = synth(kind="cold", create_role=False, region="us-east-2")
        t.resource_count_is("AWS::ApplicationAutoScaling::ScalingPolicy", 0)
        self.assertNotIn("RoleArn", t.to_json().get("Outputs", {}))

    def test_outputs(self):
        t = synth()
        for o in ("EndpointName", "InferenceComponentName", "RoleArn"):
            t.has_output(o, {})


if __name__ == "__main__":
    unittest.main()
