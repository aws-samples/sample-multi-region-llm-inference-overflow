# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Onboarding with scripted answers: the written TOML must load as a valid config."""

import io
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow import onboard  # noqa: E402
from xr_overflow.config import parse_config  # noqa: E402


def scripted(answers):
    it = iter(answers)

    def ask(prompt):
        try:
            return next(it)
        except StopIteration:
            raise AssertionError(f"no scripted answer for: {prompt}")
    return ask


class OnboardTests(unittest.TestCase):
    def run_answers(self, answers, networks=("n",)):
        out = io.StringIO()
        config = onboard.run(scripted(list(answers) + list(networks)), out, discover=False)
        text = onboard.to_toml(config)
        return parse_config(tomllib.loads(text), {}), text, out.getvalue()

    def test_on_demand_and_cold_with_saturation_and_trigger(self):
        answers = [
            "chat-eu",                           # workload id
            "eu-central-1",                      # home
            "eu-central-1, eu-north-1 eu-south-2",  # allowed
            "chat-euc1",                         # home endpoint
            "y", "chat-euc1-ic",                 # inference component
            "chat-v7",                           # model version
            "",                                  # eu-north-1: on-demand (default)
            "",                                  # default name
            "n",                                 # same instance types
            "2", "chat-eus2", "",                # eu-south-2: cold, component name default
            # blueprint
            "123456789012.dkr.ecr.{region}.amazonaws.com/vllm:0.33",
            "arn:aws:iam::123456789012:role/sm-exec",
            "s3://models-{region}/chat/",
            "",                                  # default instance types
            "y", "",                             # needs AMI, default
            "",                                  # max instances
            "y",                                 # containers in a VPC
            "subnet-0123456789abcdef0, subnet-0123456789abcdef1",  # eu-north-1 subnets
            "sg-0123456789abcdef0",              # eu-north-1 security group
            "y",                                 # network isolation
            # signals
            "y", "n", "32", "n",                 # saturation, not measured yet, 32, default thresholds
            "y", "1", "8",                       # trigger: ModelLatency p90 > 8 s
            "y",                                 # default timings
            "n",                                 # unobservable off
            "n",                                 # no more workloads
            "y", "",                             # instance cap, suggested value
        ]
        cfg, text, out = self.run_answers(answers)
        w = cfg.workloads[0]
        self.assertEqual(w.home, "eu-central-1")
        self.assertEqual(w.allowed_regions, ("eu-central-1", "eu-north-1", "eu-south-2"))
        self.assertTrue(w.endpoints["eu-north-1"].on_demand)
        self.assertEqual(w.endpoints["eu-north-1"].name, "chat-eu-eunorth1-od")
        self.assertEqual(w.endpoints["eu-south-2"].inference_component, "chat-eus2-ic")
        self.assertEqual(w.endpoints["eu-south-2"].min, 0)
        self.assertEqual(w.blueprint.instance_types, tuple(onboard.GPU_DEFAULT_TYPES))
        self.assertEqual(w.blueprint.vpc["eu-north-1"].subnets, ("subnet-0123456789abcdef0", "subnet-0123456789abcdef1"))
        self.assertEqual(w.blueprint.vpc["eu-north-1"].security_group_ids, ("sg-0123456789abcdef0",))
        self.assertTrue(w.blueprint.network_isolation)
        self.assertEqual(w.saturation.per_copy_capacity, 32)
        self.assertEqual(cfg.max_total_instances, 1 * 2 + 1)  # 1 on-demand Region x max_instances 2 + 1 cold
        self.assertEqual(w.trigger.threshold, 8_000_000)
        self.assertEqual(dict(w.trigger.dimensions), {"InferenceComponentName": "chat-euc1-ic"})
        self.assertIn("Nothing is created or changed", out)

    def test_caller_networks_private_and_nat(self):
        answers = [
            "chat-eu", "eu-central-1", "eu-central-1, eu-north-1", "chat-euc1", "y", "chat-euc1-ic", "",
            "2", "chat-eun1", "",                 # eu-north-1: cold
            "n", "n", "y", "n", "n",             # no saturation, no trigger, default timings, unobservable off, no more
            "n",                                 # no instance cap
        ]
        networks = [
            "y", "eks", "eu-central-1", "10.0.0.0/16, 10.1.0.0/16", "1",
            "tgw-0123456789abcdef0",             # Transit Gateway in eu-north-1
            "y", "batch", "eu-central-1", "10.8.0.0/16", "2", "sts.eu-central-1.amazonaws.com",
            "n",
        ]
        cfg, text, out = self.run_answers(answers, networks)
        private, nat = cfg.caller_networks
        self.assertEqual((private.mode, private.regions, dict(private.transit_gateways)),
                         ("private", ("eu-north-1",), {"eu-north-1": "tgw-0123456789abcdef0"}))
        self.assertEqual(private.cidrs, ("10.0.0.0/16", "10.1.0.0/16"))
        self.assertEqual((nat.mode, nat.regions, nat.extra_domains),
                         ("nat", ("eu-central-1", "eu-north-1"), ("sts.eu-central-1.amazonaws.com",)))
        self.assertIn("cdk deploy -c caller_network=true 'XrOverflowNet-eks-*'", out)
        self.assertIn("[caller_networks.transit_gateways]", text)

    def test_warm_fallback_variant_home_and_validation_loops(self):
        answers = [
            "bad id!", "llm",                    # invalid id is asked again
            "us-east-1",
            "us-east-1, nowhere", "us-east-1, us-east-2",  # invalid Region asked again
            "llm-use1",
            "n",                                 # plain variant home
            "",                                  # no model version
            "3", "llm-use2", "n",                # us-east-2: warm, variant
            "n",                                 # no saturation
            "n",                                 # no trigger
            "n", "3", "10", "4", "2", "1", "20",  # custom timings
            "n", "n",
            "n",                                 # no instance cap
        ]
        cfg, text, _ = self.run_answers(answers)
        self.assertIsNone(cfg.max_total_instances)
        w = cfg.workloads[0]
        self.assertTrue(w.endpoints["us-east-2"].warm)
        self.assertIsNone(w.blueprint)
        self.assertEqual(w.settings["stall_minutes"], 3)
        self.assertEqual(w.settings["hunt_parallelism"], 1)

    def test_toml_quoting(self):
        text = onboard.to_toml({"workloads": [{"id": "x", "dimensions": {"a b": 'q"'}}]})
        self.assertIn('"a b" = "q\\""', text)


class FakeSageMaker:
    def describe_endpoint(self, EndpointName):
        return {"EndpointConfigName": "cfg"}

    def describe_endpoint_config(self, EndpointConfigName):
        return {"ProductionVariants": [{"VariantName": "AllTraffic", "InferenceAmiVersion": "al2023-ami-x",
                                        "InstancePools": [{"InstanceType": "ml.g6e.xlarge", "Priority": 2},
                                                          {"InstanceType": "ml.g7.2xlarge", "Priority": 1}]}]}

    def describe_inference_component(self, InferenceComponentName):
        return {"Specification": {"ModelName": "m"}}

    def describe_model(self, ModelName):
        return {"ExecutionRoleArn": "arn:aws:iam::123456789012:role/exec", "PrimaryContainer": {
            "Image": "763104351884.dkr.ecr.eu-central-1.amazonaws.com/vllm:x",
            "Environment": {"SM_VLLM_MAX_NUM_SEQS": "48"},
            "ModelDataSource": {"S3DataSource": {"S3Uri": "s3://models-eu-central-1/llm/"}}},
            "VpcConfig": {"Subnets": ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"],
                          "SecurityGroupIds": ["sg-0cccccccccccccccc"]},
            "EnableNetworkIsolation": True}


class CapacityQuestions(unittest.TestCase):
    """per_copy_capacity: typed in when already measured, or measured by the optional probe."""

    W = {"endpoints": {"eu-central-1": {"name": "home"}, "eu-north-1": {"name": "od", "on_demand": True}},
         "blueprint": {"instance_types": ["ml.g7.2xlarge", "ml.g7e.2xlarge"]}}

    def ask(self, answers, measure=None, found=None):
        p = onboard.Prompter(scripted(answers), io.StringIO())
        return onboard.ask_capacity(p, self.W, found or {"per_copy_capacity": 32}, "eu-central-1",
                                    {"name": "home"}, measure)

    def test_already_measured_numbers_are_simple_questions_per_type(self):
        sat = self.ask(["y", "", "56"])                       # measured: g7 = 32 (default), g7e = 56
        self.assertEqual(sat, {"per_copy_capacity": 32, "per_copy_capacity_by_type": {"ml.g7e.2xlarge": 56}})

    def test_not_measured_and_no_probe_uses_the_container_limit(self):
        self.assertEqual(self.ask(["n", ""]), {"per_copy_capacity": 32})
        self.assertEqual(self.ask(["n", "n", "24"], measure=lambda *a: None), {"per_copy_capacity": 24})

    def test_probe_result_becomes_the_default(self):
        calls = []

        def measure(region, endpoint, component, body):
            calls.append((region, endpoint, component, body))
            return {"per_copy_capacity": 28, "instance_type": "ml.g7.2xlarge"}
        sat = self.ask(["n", "y", "", "", "", "req.json", "", ""], measure)
        self.assertEqual(calls, [("eu-central-1", "home", None, "req.json")])
        self.assertEqual(sat, {"per_copy_capacity": 28})        # g7e defaults to the measured value

    def test_written_by_type_table_loads(self):
        sat = self.ask(["y", "", "56"])
        text = onboard.to_toml({"workloads": [{"id": "w", "home": "eu-central-1",
                                               "allowed_regions": ["eu-central-1", "eu-north-1"],
                                               "saturation": sat, "endpoints": {
                                                   "eu-central-1": {"name": "home", "min": 1},
                                                   "eu-north-1": {"name": "fb", "min": 1}}}]})
        w = parse_config(tomllib.loads(text), {}).workloads[0]
        self.assertEqual(w.saturation.capacity_of("ml.g7e.2xlarge"), 56)
        self.assertEqual(w.saturation.capacity_of("ml.g7.2xlarge"), 32)
        self.assertEqual(w.saturation.capacity_of(None), 32)


class DiscoveryTests(unittest.TestCase):
    def test_proposals_from_the_home_endpoint(self):
        d = onboard.Discovery(enabled=False)
        d._boto3, d._sm = object(), lambda region: FakeSageMaker()
        found = d.describe_home("eu-central-1", "home", "home-ic")
        self.assertEqual(found["instance_types"], ["ml.g7.2xlarge", "ml.g6e.xlarge"])  # priority order
        self.assertEqual(found["image"], "763104351884.dkr.ecr.{region}.amazonaws.com/vllm:x")
        self.assertEqual(found["model_data"], "s3://models-{region}/llm/")
        self.assertEqual(found["per_copy_capacity"], 48)
        self.assertEqual(found["execution_role_arn"], "arn:aws:iam::123456789012:role/exec")
        # The home's VPC is reported (its subnets exist only in the home Region), and isolation proposed.
        self.assertEqual(found["vpc_home"]["subnets"], ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"])
        self.assertTrue(found["network_isolation"])


if __name__ == "__main__":
    unittest.main()
