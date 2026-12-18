# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""netcheck against fake DNS, TCP and SageMaker Runtime clients; and the caller_networks config."""

import copy
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.netcheck import PROBE_ENDPOINT, check_region, host_for  # noqa: E402


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Runtime:
    def __init__(self, error):
        self.error, self.calls = error, []

    def invoke_endpoint(self, **kw):
        self.calls.append(kw)
        raise self.error


def resolver(addrs):
    return lambda host, port, proto=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addrs]


class Conn:
    def close(self):
        pass


URL = "https://vpce-0abc-xyz.runtime.sagemaker.eu-north-1.vpce.amazonaws.com"


class NetcheckTests(unittest.TestCase):
    def test_private_endpoint_reached(self):
        rt = Runtime(ClientError("ValidationError"))
        seen = {}
        r = check_region("eu-north-1", {"eu-north-1": URL},
                         lambda region, url: seen.setdefault("url", url) and rt,
                         resolve=resolver(["10.255.0.12", "10.255.0.77"]), connect=lambda a, timeout: Conn())
        self.assertTrue(r["ok"])
        self.assertTrue(r["private"])
        self.assertEqual(r["host"], "vpce-0abc-xyz.runtime.sagemaker.eu-north-1.vpce.amazonaws.com")
        self.assertEqual(seen["url"], URL)
        self.assertEqual(rt.calls[0]["EndpointName"], PROBE_ENDPOINT)

    def test_standard_name_without_a_path_fails_at_tcp(self):
        def no_route(addr, timeout):
            raise TimeoutError("timed out")
        r = check_region("eu-north-1", {}, lambda region, url: None, resolve=resolver(["16.170.1.2"]), connect=no_route)
        self.assertFalse(r["ok"])
        self.assertFalse(r["private"])
        self.assertIn("timed out", r["tcp"])
        self.assertEqual(host_for("eu-north-1", {}), "runtime.sagemaker.eu-north-1.amazonaws.com")

    def test_access_denied_still_means_the_api_was_reached(self):
        r = check_region("eu-north-1", {}, lambda region, url: Runtime(ClientError("AccessDeniedException")),
                         resolve=resolver(["16.170.1.2"]), connect=lambda a, timeout: Conn())
        self.assertTrue(r["ok"])
        self.assertEqual(r["api"], "reached (AccessDeniedException)")

    def test_tls_or_other_failure_is_not_reached(self):
        r = check_region("eu-north-1", {}, lambda region, url: Runtime(OSError("SSL: CERTIFICATE_VERIFY_FAILED")),
                         resolve=resolver(["10.0.0.1"]), connect=lambda a, timeout: Conn())
        self.assertFalse(r["ok"])
        self.assertIn("CERTIFICATE_VERIFY_FAILED", r["api"])


ROLE = "arn:aws:iam::111122223333:role/x"
BASE = {"workloads": [{
    "id": "llm", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1", "us-east-2"],
    "endpoints": {"eu-central-1": {"name": "home", "min": 1}, "eu-north-1": {"name": "fb1", "inference_component": "fb1-ic", "min": 0},
                  "us-east-2": {"name": "fb2", "inference_component": "fb2-ic", "min": 0}}}]}


def with_net(**net):
    raw = copy.deepcopy(BASE)
    raw["caller_networks"] = [{"id": "eks-prod", "region": "eu-central-1", "cidrs": ["10.0.0.0/16"], **net}]
    return raw


class CallerNetworkConfig(unittest.TestCase):
    def test_private_defaults(self):
        n = parse_config(with_net(mode="private", transit_gateways={"eu-north-1": "tgw-0123456789abcdef0",
                                                                     "us-east-2": "tgw-0123456789abcdef1"}), {}).caller_networks[0]
        self.assertEqual(n.regions, ("eu-north-1", "us-east-2"))  # every workload Region except the callers' own
        self.assertEqual(dict(n.endpoint_vpc_cidrs), {"eu-north-1": "10.255.0.0/24", "us-east-2": "10.255.1.0/24"})

    def test_nat_defaults_to_every_region(self):
        n = parse_config(with_net(mode="nat", extra_domains=["sts.eu-central-1.amazonaws.com"]), {}).caller_networks[0]
        self.assertEqual(n.regions, ("eu-central-1", "eu-north-1", "us-east-2"))

    def test_rules(self):
        cases = {
            "transit_gateways.us-east-2 must be the ID": with_net(mode="private", transit_gateways={"eu-north-1": "tgw-0123456789abcdef0"}),
            "overlaps 10.0.0.0/16": with_net(mode="private", regions=["eu-north-1"],
                                             transit_gateways={"eu-north-1": "tgw-0123456789abcdef0"},
                                             endpoint_vpc_cidrs={"eu-north-1": "10.0.4.0/24"}),
            "must be a private IPv4 CIDR": with_net(mode="nat", cidrs=["0.0.0.0/0"]),
            "not a Region of any workload": with_net(mode="nat", regions=["ap-south-1"]),
            "mode must be": with_net(mode="vpn"),
            "apply to mode = 'private' only": with_net(mode="nat", transit_gateways={"eu-north-1": "tgw-0123456789abcdef0"}),
        }
        for expected, raw in cases.items():
            with self.subTest(expected):
                with self.assertRaisesRegex(ConfigError, expected):
                    parse_config(raw, {})


if __name__ == "__main__":
    unittest.main()
