# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Regression tests for the controller, handler, config and dashboard fixes from the November review.

Each test names the behaviour it protects. Stdlib only; no AWS access.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.controller import (CLOSED, DRAINING, HUNTING, SPILLING, CreateEndpoint,  # noqa: E402
                                    DeleteEndpoint, Metric, RegionObs, SetMinCapacity, step)


def _importable(name: str) -> bool:
    try:
        return __import__(name) is not None
    except Exception:  # noqa: BLE001 - another test may have stubbed the module
        return False


MIN = 60.0
ROLE = "arn:aws:iam::111122223333:role/sm-exec"
ABSENT = RegionObs(ok=True, in_service=False, exists=False, managed=False)
CREATING = RegionObs(in_service=False, exists=True, creating=True)
SERVING = RegionObs(desired=1, current=1)
UNOBSERVABLE = RegionObs(ok=False)
STALLED = RegionObs(desired=2, current=1)
HEALTHY = RegionObs(desired=1, current=1)


def raw(**overrides):
    w = {
        "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-east-2", "us-west-2"],
        "stall_minutes": 2, "hunt_parallelism": 2, "hunt_timeout_minutes": 5,
        "blueprint": {"image": "img.{region}", "execution_role_arn": ROLE,
                      "instance_types": ["ml.g6e.xlarge", "ml.g6.xlarge"]},
        "endpoints": {
            "us-east-1": {"name": "llm-use1", "inference_component": "llm-use1-ic", "min": 1},
            "us-east-2": {"name": "llm-use2-od", "on_demand": True},
            "us-west-2": {"name": "llm-usw2-od", "on_demand": True},
        }}
    w.update(overrides)
    return {"workloads": [w]}


def kinds(actions, cls):
    return sorted(a.region for a in actions if isinstance(a, cls))


class Sim:
    def __init__(self, cfg_raw=None, env=None):
        self.w = parse_config(cfg_raw or raw(), env or {}).workloads[0]
        self.state, self.t = None, 0.0

    def tick(self, home, **fallbacks):
        obs = {"us-east-2": ABSENT, "us-west-2": ABSENT, **{k.replace("_", "-"): v for k, v in fallbacks.items()}}
        obs["us-east-1"] = home
        self.state, acts = step(self.w, self.state, obs, self.t)
        self.t += MIN
        return acts

    def spill_on(self, region="us-west-2"):
        """Drive the workload into SPILLING on `region` with the other on-demand Region deleted."""
        other = "us-east-2" if region == "us-west-2" else "us-west-2"
        for _ in range(3):
            self.tick(STALLED)
        self.tick(STALLED, **{region.replace("-", "_"): SERVING, other.replace("-", "_"): CREATING})
        assert self.state["phase"] == SPILLING and self.state["overflow"] == region
        self.tick(STALLED, **{region.replace("-", "_"): SERVING})  # loser gone
        assert self.state["deleting"] == []


class OverflowObserveFailure(unittest.TestCase):
    """A3: one failed describe of the overflow must not count as 'lost capacity'."""

    def test_unobservable_overflow_keeps_the_spill(self):
        s = Sim()
        s.spill_on()
        acts = s.tick(STALLED, us_west_2=UNOBSERVABLE)
        self.assertEqual(s.state["phase"], SPILLING)
        self.assertEqual(s.state["overflow"], "us-west-2")
        self.assertEqual(kinds(acts, DeleteEndpoint), [])
        self.assertIn(Metric("overflow_observe_error", 1), acts)
        acts = s.tick(STALLED, us_west_2=SERVING)  # back: nothing changed
        self.assertEqual(s.state["phase"], SPILLING)

    def test_unobservable_overflow_keeps_serving_and_weight(self):
        s = Sim()
        s.spill_on()
        for _ in range(3):
            s.tick(STALLED, us_west_2=SERVING)
        before = (list(s.state["serving"]), s.state["weights"]["us-west-2"])
        s.tick(STALLED, us_west_2=UNOBSERVABLE)
        self.assertIn("us-west-2", s.state["serving"])  # unknown, not gone
        self.assertEqual(s.state["weights"]["us-west-2"], before[1])

    def test_really_lost_overflow_still_closes(self):
        s = Sim()
        s.spill_on()
        acts = s.tick(STALLED, us_west_2=RegionObs(ok=True, in_service=False, exists=True, failed=True))
        self.assertEqual(s.state["phase"], CLOSED)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-west-2"])

    def test_unobservable_overflow_in_draining_keeps_draining_or_respills(self):
        s = Sim()
        s.spill_on()
        for _ in range(40):
            if s.state["phase"] == DRAINING:
                break
            s.tick(HEALTHY, us_west_2=SERVING)
        self.assertEqual(s.state["phase"], DRAINING)
        s.tick(HEALTHY, us_west_2=UNOBSERVABLE)
        self.assertEqual(s.state["phase"], DRAINING)
        self.assertEqual(s.state["overflow"], "us-west-2")


class DrainingWithLostOverflow(unittest.TestCase):
    """DRAINING: a new stall while the overflow is gone starts a hunt now, not after drain_minutes."""

    def test_new_stall_during_drain_with_dead_overflow_hunts_immediately(self):
        s = Sim()
        s.spill_on()
        for _ in range(40):
            if s.state["phase"] == DRAINING:
                break
            s.tick(HEALTHY, us_west_2=SERVING)
        self.assertEqual(s.state["phase"], DRAINING)
        dead = RegionObs(ok=True, in_service=False, exists=True, failed=True)
        acts = s.tick(RegionObs(desired=2, current=1, ice_failure=True), us_west_2=dead)
        self.assertEqual(s.state["phase"], HUNTING)
        self.assertIn("us-east-2", s.state["hunting"])
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-west-2"])


class HuntTimeoutNoRehuntSamePoll(unittest.TestCase):
    """A4: a Region released by a hunt timeout is not hunted again in the same poll."""

    def test_timeout_releases_then_waits_a_poll(self):
        s = Sim()
        for _ in range(3):
            s.tick(STALLED)
        self.assertEqual(s.state["phase"], HUNTING)
        # Both Regions stay Creating past hunt_timeout_minutes (5).
        acts, deleted = [], []
        for _ in range(8):
            acts = s.tick(STALLED, us_east_2=CREATING, us_west_2=CREATING)
            deleted = kinds(acts, DeleteEndpoint)
            if deleted:
                break
        self.assertEqual(deleted, ["us-east-2", "us-west-2"])
        # Nothing hunted in the same poll that released them: no create, and the hunting list does
        # not contain a Region whose delete is in this poll's actions.
        self.assertEqual(kinds(acts, CreateEndpoint), [])
        self.assertFalse(set(s.state["hunting"]) & set(deleted), s.state)
        self.assertEqual(s.state["deleting"], ["us-east-2", "us-west-2"])
        # The next poll may reclaim the still-Creating endpoints (cheaper than recreating) or, once
        # they are gone, create them again; either way without a delete in the same poll.
        acts = s.tick(STALLED)
        self.assertEqual(kinds(acts, DeleteEndpoint), [])
        # Gone from `deleting` once observed absent; the following poll creates them again.
        self.assertEqual(s.state["deleting"], [])
        acts = s.tick(STALLED)
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-east-2", "us-west-2"])


class RampShortened(unittest.TestCase):
    """A7: a shorter ramp than the saved ramp_idx must not raise."""

    def test_ramp_idx_is_clamped(self):
        s = Sim(raw(ramp=[0.2, 0.4, 0.6, 0.8]))
        s.spill_on()
        for _ in range(4):
            s.tick(STALLED, us_west_2=SERVING)
        self.assertGreaterEqual(s.state["ramp_idx"], 2)
        shorter = Sim(raw(ramp=[0.3]))
        shorter.state, shorter.t = s.state, s.t
        shorter.tick(STALLED, us_west_2=SERVING)  # must not raise IndexError
        self.assertEqual(shorter.state["ramp_idx"], 0)
        self.assertEqual(shorter.state["weights"]["us-west-2"], 0.3)


class OverflowRemovedFromConfig(unittest.TestCase):
    """A8: when the overflow Region leaves the config, extras are promoted or released, never orphaned."""

    def test_extras_promoted(self):
        s = Sim()
        s.spill_on("us-west-2")
        s.state["extras"] = ["us-east-2"]
        s.state["growing"] = {"us-east-2": {"target": 2, "since": s.t}}
        smaller = parse_config(raw(allowed_regions=["us-east-1", "us-east-2"], endpoints={
            "us-east-1": {"name": "llm-use1", "inference_component": "llm-use1-ic", "min": 1},
            "us-east-2": {"name": "llm-use2-od", "on_demand": True},
        }), {}).workloads[0]
        state, _ = step(smaller, s.state, {"us-east-1": STALLED, "us-east-2": SERVING}, s.t)
        self.assertEqual(state["overflow"], "us-east-2")
        self.assertEqual(state["extras"], [])
        self.assertEqual(state["phase"], SPILLING)

    def test_no_extras_closes_cleanly(self):
        s = Sim()
        s.spill_on("us-west-2")
        s.state["retiring"] = {"us-east-2": s.t}
        smaller = parse_config(raw(allowed_regions=["us-east-1", "us-east-2"], endpoints={
            "us-east-1": {"name": "llm-use1", "inference_component": "llm-use1-ic", "min": 1},
            "us-east-2": {"name": "llm-use2-od", "on_demand": True},
        }), {}).workloads[0]
        state, _ = step(smaller, s.state, {"us-east-1": HEALTHY, "us-east-2": ABSENT}, s.t)
        self.assertEqual(state["phase"], CLOSED)
        self.assertEqual((state["extras"], state["retiring"], state["growing"]), ([], {}, {}))


class ConfigHardening(unittest.TestCase):
    def test_bool_is_not_an_int(self):
        with self.assertRaises(ConfigError) as err:
            parse_config(raw(hunt_parallelism=True), {})
        self.assertIn("hunt_parallelism must be an integer", str(err.exception))
        with self.assertRaises(ConfigError):
            parse_config(raw(), {"XR_DEFAULT_CLEAN_WINDOWS": "true"})

    def test_max_overflow_regions_needs_saturation(self):
        with self.assertRaises(ConfigError) as err:
            parse_config(raw(max_overflow_regions=2), {})
        self.assertIn("needs [workloads.saturation]", str(err.exception))

    def test_home_must_not_scale_to_zero(self):
        with self.assertRaises(ConfigError) as err:
            parse_config(raw(endpoints={
                "us-east-1": {"name": "llm-use1", "inference_component": "llm-use1-ic", "min": 0},
                "us-east-2": {"name": "llm-use2-od", "on_demand": True},
            }), {})
        self.assertIn("home endpoint must keep min >= 1", str(err.exception))

    def test_duplicate_on_demand_name_across_workloads(self):
        a = raw()["workloads"][0]
        b = {**a, "id": "other"}
        with self.assertRaises(ConfigError) as err:
            parse_config({"workloads": [a, b]}, {})
        self.assertIn("on-demand names must be unique per Region", str(err.exception))

    def test_caller_network_unknown_cidr_key_is_reported(self):
        cfg = raw()
        cfg["caller_networks"] = [{
            "id": "eks", "region": "us-east-1", "mode": "private", "cidrs": ["10.40.0.0/16"],
            "regions": ["us-east-2"], "transit_gateways": {"us-east-2": "tgw-0123456789abcdef0"},
            "endpoint_vpc_cidrs": {"eu-west-1": "10.255.9.0/24"}}]
        with self.assertRaises(ConfigError) as err:
            parse_config(cfg, {})
        self.assertIn("endpoint_vpc_cidrs.eu-west-1 is not one of this network's regions", str(err.exception))


@unittest.skipUnless(_importable("boto3"), "boto3 not installed")
class DryRunPublishesHome(unittest.TestCase):
    """A2: in dry run the routing item says 100% home whatever the controller decided."""

    def test_save_rewrites_weights_and_serving(self):
        from xr_overflow import aws
        w = parse_config(raw(), {}).workloads[0]
        state = {"phase": SPILLING, "reason": "x", "weights": {"us-east-1": 0.5, "us-west-2": 0.5, "us-east-2": 0.0},
                 "serving": ["us-east-1", "us-west-2"]}
        store = aws.StateStore.__new__(aws.StateStore)
        put = mock.Mock()
        store._table = mock.Mock(put_item=put)
        store.save(w, state, 1000.0, None, version=3, controller="t", dry_run=True)
        item = put.call_args.kwargs["Item"]
        self.assertEqual({k: float(v) for k, v in item["weights"].items()},
                         {"us-east-1": 1.0, "us-west-2": 0.0, "us-east-2": 0.0})
        self.assertEqual(item["serving"], ["us-east-1"])
        self.assertTrue(item["dry_run"])
        saved = aws.json.loads(item["state"])
        self.assertEqual(saved["dry_run_weights"]["us-west-2"], 0.5)  # the decision is still visible
        # Live: untouched, and stale dry-run fields loaded from a previous dry-run item are dropped.
        store.save(w, {**saved, "weights": state["weights"], "serving": state["serving"]},
                   1000.0, None, version=4, controller="t", dry_run=False)
        item = put.call_args.kwargs["Item"]
        self.assertEqual(float(item["weights"]["us-west-2"]), 0.5)
        self.assertEqual(item["serving"], ["us-east-1", "us-west-2"])
        self.assertFalse(item["dry_run"])
        live = aws.json.loads(item["state"])
        for k in ("dry_run", "dry_run_weights", "dry_run_serving"):
            self.assertNotIn(k, live)


class HandlerDefaults(unittest.TestCase):
    def test_dry_run_unless_told_otherwise(self):
        src = (ROOT / "src/xr_overflow/handler.py").read_text()
        self.assertIn('os.environ.get("XR_DRY_RUN", "true").lower() != "false"', src)


class DashboardParams(unittest.TestCase):
    def test_too_many_before_fields_is_none_not_500(self):
        from xr_overflow.ui import _before_param
        self.assertIsNone(_before_param("&".join(["before=1"] * 6)))
        self.assertEqual(_before_param("before=1700000000"), 1700000000.0)


@unittest.skipUnless(_importable("aws_cdk"), "aws-cdk-lib not installed")
class StripEnvironment(unittest.TestCase):
    def test_values_blanked_keys_kept(self):
        sys.path.insert(0, str(ROOT / "infra"))
        from xr_overflow_stack import _strip_environment
        toml = ("[[workloads]]\nid = 'a'\n[workloads.blueprint]\nimage = 'x'\n"
                "[workloads.blueprint.environment]\nHF_TOKEN = 'hf_secret'\nSM_VLLM_MAX_NUM_SEQS = '32'\n"
                "[workloads.endpoints.us-east-1]\nname = 'ep'\n")
        out = _strip_environment(toml)
        self.assertNotIn("hf_secret", out)
        self.assertIn('HF_TOKEN = ""', out)
        self.assertIn("name = 'ep'", out)


if __name__ == "__main__":
    unittest.main()
