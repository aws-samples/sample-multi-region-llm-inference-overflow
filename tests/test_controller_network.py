# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""[controller_network]: a controller Lambda with no internet path. No AWS access."""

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

W = [{"id": "llm", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1"],
      "endpoints": {"eu-central-1": {"name": "h", "min": 1}, "eu-north-1": {"name": "f", "min": 1}}}]
TGW = {"eu-west-1": "tgw-0123456789abcdef0", "eu-central-1": "tgw-0123456789abcdef1",
       "eu-north-1": "tgw-0123456789abcdef2"}


def cfg(**net):
    return parse_config({"workloads": W, "controller_network": {"region": "eu-west-1", **net}}, {})


class Parse(unittest.TestCase):
    def test_defaults_cover_every_other_region(self):
        n = cfg(transit_gateways=TGW).controller_network
        self.assertEqual(n.cidr, "10.254.255.0/24")
        self.assertEqual(dict(n.endpoint_vpc_cidrs), {"eu-central-1": "10.254.0.0/24", "eu-north-1": "10.254.1.0/24"})
        self.assertEqual(set(n.transit_gateways), {"eu-west-1", "eu-central-1", "eu-north-1"})

    def test_controller_in_a_workload_region_needs_no_endpoint_vpc_there(self):
        n = parse_config({"workloads": W, "controller_network": {
            "region": "eu-central-1", "transit_gateways": {k: v for k, v in TGW.items() if k != "eu-west-1"}}},
            {}).controller_network
        self.assertEqual(list(n.endpoint_vpc_cidrs), ["eu-north-1"])

    def test_every_transit_gateway_is_required(self):
        with self.assertRaises(ConfigError) as e:
            cfg(transit_gateways={"eu-west-1": TGW["eu-west-1"]})
        self.assertIn("transit_gateways.eu-north-1", str(e.exception))
        self.assertIn("transit_gateways.eu-central-1", str(e.exception))

    def test_public_or_overlapping_ranges_are_refused(self):
        for net, msg in (({"cidr": "8.8.8.0/24"}, "private IPv4"),
                         ({"cidr": "0.0.0.0/0"}, "private IPv4"),
                         ({"endpoint_vpc_cidrs": {"eu-north-1": "10.254.255.0/25"}}, "overlaps"),
                         ({"endpoint_vpc_cidrs": {"us-east-1": "10.9.0.0/24"}}, "not a workload Region")):
            with self.assertRaises(ConfigError) as e:
                cfg(transit_gateways=TGW, **net)
            self.assertIn(msg, str(e.exception))

    def test_absent_means_none(self):
        self.assertIsNone(parse_config({"workloads": W}, {}).controller_network)


class ServiceUrls(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(aws.service_urls(None), {})
        self.assertEqual(aws.service_urls('{"eu-north-1": {"sagemaker": "https://vpce-1.example"}}'),
                         {"eu-north-1": {"sagemaker": "https://vpce-1.example"}})
        for bad in ('{"eu-north-1": "https://x"}', '{"eu-north-1": {"sagemaker": "http://x"}}', "[]"):
            with self.assertRaises(ValueError):
                aws.service_urls(bad)

    def test_clients_use_the_url_for_their_region_and_service_only(self):
        urls = {"eu-north-1": {"sagemaker": "https://vpce-1.example"}}
        aws.client.cache_clear()
        with mock.patch.object(aws, "_SERVICE_URLS", urls), mock.patch.object(aws.boto3, "client") as c:
            aws.client("sagemaker", "eu-north-1")
            aws.client("cloudwatch", "eu-north-1")
            aws.client("sagemaker", "eu-central-1")
        aws.client.cache_clear()
        kw = [call.kwargs for call in c.call_args_list]
        self.assertEqual(kw[0].get("endpoint_url"), "https://vpce-1.example")
        self.assertNotIn("endpoint_url", kw[1])
        self.assertNotIn("endpoint_url", kw[2])


if __name__ == "__main__":
    unittest.main()
