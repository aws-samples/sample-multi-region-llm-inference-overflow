# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Per-Region VPC for on-demand endpoints: config rules, CreateModel arguments, validator checks."""

import copy
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# aws.py imports boto3; a stub keeps these tests stdlib-only (as in test_handler).
if "boto3" not in sys.modules:
    import types
    _boto3 = types.ModuleType("boto3")
    _boto3.__version__ = "stub"
    _boto3.client = _boto3.resource = lambda *a, **k: None
    _botocore = types.ModuleType("botocore")
    _botocore.__version__ = "stub"
    _cfg = types.ModuleType("botocore.config")
    _cfg.Config = lambda **k: None
    sys.modules.update({"boto3": _boto3, "botocore": _botocore, "botocore.config": _cfg})

from xr_overflow import aws  # noqa: E402
from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.validate import validate  # noqa: E402

ROLE = "arn:aws:iam::111122223333:role/xr-endpoint"
SUBNETS = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
SG = ["sg-0123456789abcdef0"]
BASE = {"workloads": [{
    "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-east-2", "us-west-2"],
    "blueprint": {"image": "123456789012.dkr.ecr.{region}.amazonaws.com/vllm:1", "execution_role_arn": ROLE,
                  "model_data": "s3://models-{region}/llm/", "instance_types": ["ml.g7.2xlarge"]},
    "endpoints": {"us-east-1": {"name": "home", "min": 1},
                  "us-east-2": {"name": "od-use2", "on_demand": True},
                  "us-west-2": {"name": "od-usw2", "on_demand": True}}}]}


def with_vpc(vpc, isolation=None):
    raw = copy.deepcopy(BASE)
    raw["workloads"][0]["blueprint"]["vpc"] = vpc
    if isolation is not None:
        raw["workloads"][0]["blueprint"]["network_isolation"] = isolation
    return raw


BOTH = {"us-east-2": {"subnets": SUBNETS, "security_group_ids": SG},
        "us-west-2": {"subnets": ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"], "security_group_ids": SG}}


class VpcConfig(unittest.TestCase):
    def test_parses_per_region(self):
        w = parse_config(with_vpc(BOTH, isolation=True), {}).workloads[0]
        self.assertEqual(w.blueprint.vpc["us-east-2"].subnets, tuple(SUBNETS))
        self.assertEqual(w.blueprint.vpc["us-west-2"].security_group_ids, tuple(SG))
        self.assertTrue(w.blueprint.network_isolation)

    def test_default_is_no_vpc(self):
        w = parse_config(BASE, {}).workloads[0]
        self.assertEqual(dict(w.blueprint.vpc), {})
        self.assertFalse(w.blueprint.network_isolation)

    def test_every_on_demand_region_needs_its_own_vpc(self):
        # A VPC belongs to one Region; one Region without it would be created outside a VPC by omission.
        with self.assertRaisesRegex(ConfigError, r"blueprint.vpc.us-west-2 is missing"):
            parse_config(with_vpc({"us-east-2": BOTH["us-east-2"]}), {})

    def test_rejects_bad_entries(self):
        bad = {"us-east-2": {"subnets": [SUBNETS[0]], "security_group_ids": ["sg-x"], "vpc_id": "vpc-1"},
               "us-west-2": BOTH["us-west-2"]}
        with self.assertRaises(ConfigError) as err:
            parse_config(with_vpc(bad, isolation="yes"), {})
        msg = str(err.exception)
        for expected in ("vpc.us-east-2.subnets must list 2 to 16", "vpc.us-east-2.security_group_ids must list",
                         "unknown key 'vpc_id'", "network_isolation must be true or false"):
            self.assertIn(expected, msg)

    def test_vpc_only_for_on_demand_regions(self):
        with self.assertRaisesRegex(ConfigError, r"blueprint.vpc.us-east-1: not an on_demand Region"):
            parse_config(with_vpc({**BOTH, "us-east-1": BOTH["us-east-2"]}), {})


class FakeSM:
    def __init__(self):
        self.calls = []

    def create_model(self, **kw):
        self.calls.append(("model", kw))

    def create_endpoint_config(self, **kw):
        self.calls.append(("config", kw))

    def create_endpoint(self, **kw):
        self.calls.append(("endpoint", kw))


class CreateModel(unittest.TestCase):
    def create(self, raw, region):
        w = parse_config(raw, {}).workloads[0]
        sm = FakeSM()
        with mock.patch.object(aws, "client", lambda service, r: sm):
            aws.create_on_demand(w, w.endpoints[region])
        return w, dict(sm.calls)["model"]

    def test_vpc_and_isolation_are_passed_per_region(self):
        _, east = self.create(with_vpc(BOTH, isolation=True), "us-east-2")
        _, west = self.create(with_vpc(BOTH, isolation=True), "us-west-2")
        self.assertEqual(east["VpcConfig"], {"Subnets": SUBNETS, "SecurityGroupIds": SG})
        self.assertEqual(west["VpcConfig"]["Subnets"], BOTH["us-west-2"]["subnets"])
        self.assertTrue(east["EnableNetworkIsolation"])

    def test_without_vpc_nothing_is_added(self):
        _, model = self.create(BASE, "us-east-2")
        self.assertNotIn("VpcConfig", model)
        self.assertNotIn("EnableNetworkIsolation", model)

    def test_ml_reservation_goes_on_the_variant(self):
        """A SageMaker Capacity Reservation (or training plan) ML reservation ARN on an on-demand endpoint makes
        the create launch into it and nowhere else; absent, nothing is added (round 24)."""
        import copy
        raw = copy.deepcopy(BASE)
        arn = "arn:aws:sagemaker:us-east-2:111122223333:ml-reservation/r-abc123"
        raw["workloads"][0]["endpoints"]["us-east-2"]["ml_reservation_arn"] = arn
        raw["workloads"][0]["endpoints"]["us-east-2"]["instance_types"] = ["ml.g6e.xlarge"]
        w = parse_config(raw, {}).workloads[0]
        sm = FakeSM()
        with mock.patch.object(aws, "client", lambda service, r: sm):
            aws.create_on_demand(w, w.endpoints["us-east-2"])
        variant = dict(sm.calls)["config"]["ProductionVariants"][0]
        self.assertEqual(variant["CapacityReservationConfig"],
                         {"CapacityReservationPreference": "capacity-reservations-only", "MlReservationArn": arn})
        self.assertEqual(variant["InstanceType"], "ml.g6e.xlarge")
        sm2 = FakeSM()
        w0 = parse_config(BASE, {}).workloads[0]
        with mock.patch.object(aws, "client", lambda service, r: sm2):
            aws.create_on_demand(w0, w0.endpoints["us-east-2"])
        self.assertNotIn("CapacityReservationConfig", dict(sm2.calls)["config"]["ProductionVariants"][0])
        raw["workloads"][0]["endpoints"]["us-east-2"]["instance_types"] = ["ml.g6e.xlarge", "ml.g6.xlarge"]
        with self.assertRaisesRegex(ConfigError, "reserves one instance type"):
            parse_config(raw, {})
        raw["workloads"][0]["endpoints"]["us-east-2"]["instance_types"] = ["ml.g6e.xlarge"]
        raw["workloads"][0]["endpoints"]["us-east-2"]["ml_reservation_arn"] = "cr-0123456789abcdef0"
        with self.assertRaisesRegex(ConfigError, "ML capacity reservation ARN"):
            parse_config(raw, {})

    def test_names_unchanged_without_vpc_and_new_with_it(self):
        # Existing deployments keep their model and config names (the value the code before VPC support
        # gave for this config); adding a VPC makes new ones.
        w0 = parse_config(BASE, {}).workloads[0]
        w1 = parse_config(with_vpc(BOTH), {}).workloads[0]
        self.assertEqual(aws.resource_names(w0, w0.endpoints["us-east-2"]), ("od-use2-18a7fd01", "od-use2-18a7fd01"))
        self.assertNotEqual(aws.resource_names(w1, w1.endpoints["us-east-2"]), aws.resource_names(w0, w0.endpoints["us-east-2"]))


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeEC2:
    def __init__(self, zones=("a", "b"), vpcs=("vpc-1", "vpc-1"), s3_endpoint=True, nat=False, missing=False):
        self.zones, self.vpcs, self.s3, self.nat, self.missing = zones, vpcs, s3_endpoint, nat, missing

    def describe_subnets(self, SubnetIds):
        if self.missing:
            raise ClientError("InvalidSubnetID.NotFound")
        return {"Subnets": [{"SubnetId": s, "AvailabilityZone": f"us-east-2{z}", "VpcId": v}
                            for s, z, v in zip(SubnetIds, self.zones, self.vpcs)]}

    def describe_security_groups(self, GroupIds):
        return {"SecurityGroups": [{"GroupId": g, "VpcId": self.vpcs[0]} for g in GroupIds]}

    def describe_vpc_endpoints(self, Filters):
        return {"VpcEndpoints": [{"VpcEndpointId": "vpce-1"}] if self.s3 else []}

    def describe_route_tables(self, Filters):
        routes = [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"}] if self.nat else []
        return {"RouteTables": [{"Routes": routes}]}


class FakeIAM:
    def __init__(self, denied=()):
        self.denied = set(denied)

    def simulate_principal_policy(self, PolicySourceArn, ActionNames):
        return {"EvaluationResults": [{"EvalActionName": a, "EvalDecision": "implicitDeny" if a in self.denied
                                       else "allowed"} for a in ActionNames]}


class Validator(unittest.TestCase):
    def run_checks(self, ec2=None, iam=None):
        cfg = parse_config(with_vpc(BOTH), {})
        clients = {"ec2": ec2 or FakeEC2(), "iam": iam or FakeIAM()}
        return validate(cfg, client=lambda service, region: clients[service], only=["vpc"])

    def test_clean(self):
        self.assertEqual((self.run_checks().errors, self.run_checks().warnings), ([], []))

    def test_problems_are_errors(self):
        cases = {"at least two Availability Zones": FakeEC2(zones=("a", "a")),
                 "more than one VPC": FakeEC2(vpcs=("vpc-1", "vpc-2")),
                 "no S3 VPC endpoint and no route": FakeEC2(s3_endpoint=False),
                 "InvalidSubnetID.NotFound": FakeEC2(missing=True)}
        for expected, ec2 in cases.items():
            with self.subTest(expected):
                self.assertTrue(any(expected.lower() in e.lower() for e in self.run_checks(ec2=ec2).errors),
                                self.run_checks(ec2=ec2).errors)

    def test_nat_route_is_enough_for_s3(self):
        self.assertEqual(self.run_checks(ec2=FakeEC2(s3_endpoint=False, nat=True)).errors, [])

    def test_isolation_without_model_data_warns(self):
        raw = copy.deepcopy(BASE)
        raw["workloads"][0]["blueprint"]["network_isolation"] = True
        del raw["workloads"][0]["blueprint"]["model_data"]
        r = validate(parse_config(raw, {}), client=lambda service, region: None, only=["model"])
        self.assertTrue(any("network_isolation without model_data" in x for x in r.warnings), r.warnings)

    def test_execution_role_needs_network_interface_permissions(self):
        errors = self.run_checks(iam=FakeIAM(denied={"ec2:CreateNetworkInterface"})).errors
        self.assertTrue(any("ec2:CreateNetworkInterface" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
