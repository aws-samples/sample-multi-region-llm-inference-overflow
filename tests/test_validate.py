# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Config validator against fake AWS clients. Stdlib only."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow.config import parse_config  # noqa: E402
from xr_overflow.validate import validate  # noqa: E402

ROLE = "arn:aws:iam::111122223333:role/xr-endpoint"
IMAGE = "763104351884.dkr.ecr.{region}.amazonaws.com/vllm:0.33.0-gpu"


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Fake:
    """One fake per (service, region); behaviour comes from the shared `world` dict."""

    def __init__(self, service, region, world):
        self.service, self.region, self.world = service, region, world
        world.setdefault("calls", []).append((service, region))

    def list_service_quotas(self, **kw):
        if self.region in self.world.get("quota_denied", ()):
            raise ClientError("AccessDeniedException")
        quotas = [{"QuotaName": f"{t} for endpoint usage", "Value": v}
                  for t, v in self.world["quotas"].get(self.region, {}).items()]
        if "NextToken" not in kw:  # two pages, to exercise pagination
            return {"Quotas": quotas[:1], "NextToken": "p2"}
        return {"Quotas": quotas[1:]}

    def describe_instance_type_offerings(self, Filters, **_):
        t = Filters[0]["Values"][0]
        offered = t in self.world["offered"].get(self.region, ())
        return {"InstanceTypeOfferings": [{"InstanceType": t}] if offered else []}

    def describe_images(self, repositoryName, imageIds, **_):
        if self.region in self.world.get("no_image", ()):
            raise ClientError("ImageNotFoundException")
        if self.region in self.world.get("index_image", ()):
            return {"imageDetails": [{"imageManifestMediaType": "application/vnd.oci.image.index.v1+json"}]}
        return {"imageDetails": [{"imageManifestMediaType": "application/vnd.docker.distribution.manifest.v2+json"}]}

    def list_objects_v2(self, Bucket, Prefix, **_):
        if Bucket.endswith(tuple(self.world.get("no_bucket", ()))):
            raise ClientError("NoSuchBucket")
        keys = self.world["model"].get(self.region, ["m/config.json", "m/model.safetensors"])
        return {"Contents": [{"Key": k} for k in keys]}

    def get_role(self, RoleName):
        if not self.world.get("role", True):
            raise ClientError("NoSuchEntity")
        return {"Role": {}}


def config(**endpoint_overrides):
    endpoints = {"us-east-1": {"name": "home", "min": 1},
                 "us-east-2": {"name": "od-use2", "on_demand": True},
                 "eu-north-1": {"name": "od-eun1", "on_demand": True, "instance_types": ["ml.p5.48xlarge"]}}
    endpoints.update(endpoint_overrides)
    return parse_config({"workloads": [{
        "id": "llm", "home": "us-east-1", "allowed_regions": list(endpoints),
        "blueprint": {"image": IMAGE, "execution_role_arn": ROLE, "model_data": "s3://models-{region}/m/",
                      "instance_types": ["ml.g7.2xlarge", "ml.g6e.xlarge"], "max_instances": 2},
        "endpoints": endpoints}]}, {})


def healthy_world():
    return {"quotas": {"us-east-2": {"ml.g7.2xlarge": 2, "ml.g6e.xlarge": 2},
                       "eu-north-1": {"ml.p5e.48xlarge": 1}},
            "offered": {"us-east-2": {"g7.2xlarge", "g6e.xlarge"}, "eu-north-1": {"p5.48xlarge"}},
            "model": {}}


def run(world, cfg=None, only=("quota", "offering", "image", "model", "role")):
    return validate(cfg or config(), client=lambda s, r: Fake(s, r, world), only=only)


class ValidateTests(unittest.TestCase):
    def test_missing_quota_is_an_error(self):
        # The sandbox case: ml.p5.48xlarge in eu-north-1 has no quota entry at all.
        report = run(healthy_world())
        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("eu-north-1", report.errors[0])
        self.assertIn("ml.p5.48xlarge", report.errors[0])
        self.assertIn("missing", report.errors[0])

    def test_clean_config_passes(self):
        cfg = config(**{"eu-north-1": {"name": "od-eun1", "on_demand": True, "instance_types": ["ml.g7.2xlarge"]}})
        world = healthy_world()
        world["quotas"]["eu-north-1"] = {"ml.g7.2xlarge": 2}
        world["offered"]["eu-north-1"] = {"g7.2xlarge"}
        report = run(world, cfg)
        self.assertTrue(report.ok, report.text())
        self.assertEqual(report.warnings, [])
        self.assertNotIn(("service-quotas", "us-east-1"), world["calls"])  # home is not on-demand

    def test_quota_below_max_instances_is_a_warning(self):
        world = healthy_world()
        world["quotas"]["us-east-2"]["ml.g6e.xlarge"] = 1
        report = run(world, only=("quota",))
        self.assertTrue(any("ml.g6e.xlarge is 1, below max_instances=2" in w for w in report.warnings))

    def test_zero_quota_is_an_error(self):
        world = healthy_world()
        world["quotas"]["us-east-2"]["ml.g7.2xlarge"] = 0.0
        report = run(world, only=("quota",))
        self.assertTrue(any("us-east-2" in e and "is 0" in e for e in report.errors))

    def test_unreadable_quotas_warn_but_do_not_block(self):
        world = healthy_world()
        world["quota_denied"] = {"us-east-2", "eu-north-1"}
        report = run(world, only=("quota",))
        self.assertTrue(report.ok)
        self.assertEqual(len(report.warnings), 2)  # one per Region, not per type

    def test_offering_is_only_a_warning(self):
        world = healthy_world()
        world["offered"]["us-east-2"] = {"g6e.xlarge"}
        report = run(world, only=("offering",))
        self.assertTrue(report.ok)
        self.assertIn("g7.2xlarge is not offered in us-east-2", report.warnings[0])

    def test_image_model_and_role_errors(self):
        world = healthy_world()
        world.update(no_image={"us-east-2"}, no_bucket={"eu-north-1"}, role=False)
        report = run(world, only=("image", "model", "role"))
        text = report.text()
        self.assertIn("image not found: 763104351884.dkr.ecr.us-east-2.amazonaws.com/vllm:0.33.0-gpu", text)
        self.assertIn("model bucket does not exist: models-eu-north-1", text)
        self.assertIn("execution role does not exist: xr-endpoint", text)

    def test_an_image_index_is_an_error(self):
        # Round 12: CreateModel rejects the DLC "-soci" tags (OCI image index) for endpoints.
        world = healthy_world()
        world.update(index_image={"us-east-2"})
        text = run(world, only=("image",)).text()
        self.assertIn("is an image index (application/vnd.oci.image.index.v1+json)", text)
        self.assertEqual(text.count("image index"), 1)

    def test_empty_model_prefix_is_an_error(self):
        world = healthy_world()
        world["model"] = {"us-east-2": [], "eu-north-1": ["m/model.safetensors"]}
        report = run(world, only=("model",))
        self.assertTrue(any("no model files under s3://models-us-east-2/m/" in e for e in report.errors))
        self.assertTrue(any("no config.json" in w for w in report.warnings))

    def test_workload_without_blueprint_is_skipped(self):
        cfg = parse_config({"workloads": [{
            "id": "cold", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-east-2"],
            "endpoints": {"us-east-1": {"name": "a", "min": 1},
                          "us-east-2": {"name": "b", "inference_component": "b-ic", "min": 0}}}]}, {})
        world = healthy_world()
        self.assertTrue(run(world, cfg).ok)
        self.assertEqual(world.get("calls", []), [])


if __name__ == "__main__":
    unittest.main()
