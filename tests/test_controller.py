# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Stdlib-only checks: config validation/precedence and a simulated stall -> spill -> recovery.

Run: python -m unittest discover -s tests   (from the repository root, with src on PYTHONPATH)
"""

import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.controller import (CLOSED, DRAINING, HUNTING, SPILLING,  # noqa: E402
                                    RegionObs, SetMinCapacity, step)

MIN = 60.0


def load_example(env=None):
    with open(ROOT / "config.example.toml", "rb") as f:
        return parse_config(tomllib.load(f), env or {})


def workload(cfg, wid):
    return next(w for w in cfg.workloads if w.id == wid)


def capacity_changes(actions):
    return sorted((a.region, a.min) for a in actions if isinstance(a, SetMinCapacity))


class ConfigTests(unittest.TestCase):
    def test_example_loads(self):
        cfg = load_example()
        self.assertEqual([w.id for w in cfg.workloads], ["chat-us", "chat-eu"])

    def test_precedence(self):
        cfg = load_example({"XR_DEFAULT_STALL_MINUTES": "7", "XR_DEFAULT_RAMP": "[0.3, 0.6]"})
        us, eu = workload(cfg, "chat-us"), workload(cfg, "chat-eu")
        self.assertEqual(us.settings["stall_minutes"], 7)       # env beats file defaults
        self.assertEqual(eu.settings["stall_minutes"], 3)       # workload beats env
        self.assertEqual(eu.settings["ramp"], [0.3, 0.6])       # env applies to every workload
        self.assertEqual(us.settings["drain_minutes"], 5)       # file default

    def test_residency_and_scale_to_zero_rules(self):
        raw = {"workloads": [{
            "id": "bad", "home": "eu-central-1", "allowed_regions": ["eu-central-1"],
            "endpoints": {
                "eu-central-1": {"name": "a", "min": 0},          # variant cannot scale to zero
                "us-east-1": {"name": "b", "inference_component": "b-ic", "min": 0},  # outside EU
            }}]}
        with self.assertRaises(ConfigError) as err:
            parse_config(raw, {})
        msg = str(err.exception)
        self.assertIn("'us-east-1' is not in allowed_regions", msg)
        self.assertIn("needs an inference_component", msg)

    def test_unknown_keys_rejected(self):
        with self.assertRaises(ConfigError) as err:
            parse_config({"defaults": {"stall_minuts": 1}, "workloads": []}, {})
        self.assertIn("unknown key 'stall_minuts'", str(err.exception))


class SpillSimulation(unittest.TestCase):
    """EU workload: two cold fallbacks, hunt_parallelism 2, stall_minutes 3."""

    def setUp(self):
        # The env default is 1, but the workload pins 2: the workload value must win.
        self.w = workload(load_example({"XR_DEFAULT_HUNT_PARALLELISM": "1"}), "chat-eu")
        self.state, self.t = None, 0.0

    def tick(self, home, **fallbacks):
        obs = {r: RegionObs(desired=0, current=0) for r in self.w.fallbacks}
        obs.update(fallbacks)
        obs[self.w.home] = home
        self.state, actions = step(self.w, self.state, obs, self.t)
        self.t += MIN
        return actions

    def test_full_cycle(self):
        stalled, healthy = RegionObs(desired=3, current=2), RegionObs(desired=2, current=2)
        warm = RegionObs(desired=1, current=1)

        for _ in range(3):  # below stall_minutes: no action
            self.assertEqual(capacity_changes(self.tick(stalled)), [])
        self.assertEqual(self.state["phase"], CLOSED)

        acts = self.tick(stalled)  # 3 min stalled -> hunt both cold Regions (workload override)
        self.assertEqual(self.state["phase"], HUNTING)
        self.assertEqual(capacity_changes(acts), [("eu-north-1", 1), ("eu-south-2", 1)])
        self.assertEqual(self.state["weights"]["eu-central-1"], 1.0)

        acts = self.tick(stalled, **{"eu-south-2": warm})  # eu-south-2 wins, the other is released
        self.assertEqual((self.state["phase"], self.state["overflow"]), (SPILLING, "eu-south-2"))
        self.assertEqual(capacity_changes(acts), [("eu-north-1", 0)])
        self.assertEqual(self.state["weights"]["eu-south-2"], 0.2)
        self.assertEqual(self.state["serving"], ["eu-central-1", "eu-south-2"])  # cold ones excluded

        self.tick(stalled, **{"eu-south-2": warm})  # ramp up while still stalled
        self.assertEqual(self.state["weights"]["eu-south-2"], 0.5)

        for _ in range(13):  # healthy, but the 15 min cooldown since spill opened keeps it open
            self.tick(healthy, **{"eu-south-2": warm})
        self.assertEqual(self.state["phase"], SPILLING)
        self.tick(healthy, **{"eu-south-2": warm})
        self.assertEqual(self.state["phase"], DRAINING)
        self.assertEqual(self.state["weights"]["eu-south-2"], 0.0)

        acts = []
        for _ in range(5):  # drain_minutes then release the overflow
            acts += self.tick(healthy, **{"eu-south-2": warm})
        self.assertEqual(self.state["phase"], CLOSED)
        self.assertEqual(capacity_changes(acts), [("eu-south-2", 0)])

    def test_capacity_error_triggers_immediately(self):
        acts = self.tick(RegionObs(desired=2, current=1, ice_failure=True))
        self.assertEqual(self.state["phase"], HUNTING)
        self.assertEqual(len(capacity_changes(acts)), 2)  # workload's 2 beats env's 1

    def test_version_mismatch_is_never_used(self):
        stale = RegionObs(desired=1, current=1, version_ok=False)
        acts = self.tick(RegionObs(desired=2, current=1, ice_failure=True), **{"eu-north-1": stale})
        self.assertEqual(capacity_changes(acts), [("eu-south-2", 1)])

    def test_home_observation_error_changes_nothing(self):
        acts = self.tick(RegionObs(ok=False))
        self.assertEqual(capacity_changes(acts), [])
        self.assertEqual(self.state["phase"], CLOSED)
        # Found in the sandbox: the first poll must still publish weights the table can store.
        self.assertEqual(self.state["weights"]["eu-central-1"], 1.0)


class WarmFallback(unittest.TestCase):
    def test_warm_fallback_used_without_hunting(self):
        w = workload(load_example(), "chat-us")
        obs = {"us-east-1": RegionObs(desired=2, current=1, ice_failure=True),
               "us-east-2": RegionObs(desired=1, current=1),
               "us-west-2": RegionObs()}
        state, acts = step(w, None, obs, 0.0)
        self.assertEqual((state["phase"], state["overflow"]), (SPILLING, "us-east-2"))
        self.assertEqual(capacity_changes(acts), [])


if __name__ == "__main__":
    unittest.main()
