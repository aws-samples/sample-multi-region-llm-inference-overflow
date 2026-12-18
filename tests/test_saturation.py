# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Saturation signal: pre-warm early, spill by demand, close when demand fits home."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.controller import (CLOSED, DRAINING, HUNTING, SPILLING, CreateEndpoint,  # noqa: E402
                                    DeleteEndpoint, RegionObs, step)

ROLE = "arn:aws:iam::111122223333:role/xr-endpoint"
MIN = 60.0
ABSENT = RegionObs(in_service=False, exists=False, managed=False)
CREATING = RegionObs(in_service=False, exists=True, creating=True)


def workload(**saturation):
    sat = {"per_copy_capacity": 32, **saturation}
    return parse_config({"workloads": [{
        "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-west-2"],
        "hunt_parallelism": 1, "cooldown_minutes": 0, "clean_windows": 2, "drain_minutes": 2,
        "saturation": sat,
        "blueprint": {"image": "img", "execution_role_arn": ROLE, "instance_types": ["ml.g7.2xlarge"]},
        "endpoints": {"us-east-1": {"name": "home", "inference_component": "home-ic", "min": 1},
                      "us-west-2": {"name": "od", "on_demand": True}}}]}, {}).workloads[0]


def home(per_copy, copies=1):
    return RegionObs(desired=copies, current=copies, concurrency=per_copy)


def overflow(per_copy, copies=1):
    return RegionObs(desired=copies, current=copies, exists=True, concurrency=per_copy)


class Sim:
    def __init__(self, w):
        self.w, self.state, self.t = w, None, 0.0

    def tick(self, h, o=ABSENT):
        self.state, acts = step(self.w, self.state, {"us-east-1": h, "us-west-2": o}, self.t)
        self.t += MIN
        return acts


class SaturationConfig(unittest.TestCase):
    def test_thresholds_must_leave_a_gap(self):
        with self.assertRaises(ConfigError) as err:
            workload(prewarm_at=0.5, close_at=0.6)
        self.assertIn("close_at < prewarm_at <= spill_at", str(err.exception))

    def test_capacity_is_required(self):
        with self.assertRaises(ConfigError):
            parse_config({"workloads": [{
                "id": "x", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-east-2"],
                "saturation": {},
                "endpoints": {"us-east-1": {"name": "a", "min": 1}, "us-east-2": {"name": "b", "min": 1}}}]}, {})


class SaturationBehaviour(unittest.TestCase):
    def test_prewarm_before_spill_then_share_follows_demand(self):
        sim = Sim(workload())
        sim.tick(home(16))                         # 50%: nothing
        self.assertEqual(sim.state["phase"], CLOSED)
        acts = sim.tick(home(24))                  # 75% >= prewarm_at: hunt at once, no stall wait
        self.assertEqual(sim.state["phase"], HUNTING)
        self.assertEqual([a.region for a in acts if isinstance(a, CreateEndpoint)], ["us-west-2"])
        self.assertEqual(sim.state["weights"]["us-east-1"], 1.0)

        sim.tick(home(26), CREATING)               # 81%: between close_at and spill_at, keep hunting
        self.assertEqual(sim.state["phase"], HUNTING)
        sim.tick(home(27), overflow(0))            # overflow serves at 84%: held warm, share 0
        self.assertEqual(sim.state["phase"], SPILLING)
        self.assertEqual(sim.state["weights"]["us-west-2"], 0.0)

        sim.tick(home(40), overflow(0))            # 125%: target share 1 - 0.9/1.25 = 0.28
        self.assertAlmostEqual(sim.state["weights"]["us-west-2"], 0.28, places=2)
        sim.tick(home(30), overflow(30))           # demand 60 > 0.9 x (32 + 32): the overflow cannot take
        self.assertAlmostEqual(sim.state["weights"]["us-west-2"], 0.5, places=2)  # 0.52, so split by capacity

    def test_share_switches_to_capacity_split_only_when_both_are_full(self):
        def share_at(demand_home, demand_overflow, overflow_copies=1):
            sim = Sim(workload())
            sim.tick(home(30))
            sim.tick(home(30), overflow(0))
            for _ in range(4):  # let max_step reach the target
                sim.tick(home(demand_home), overflow(demand_overflow, overflow_copies))
            return sim.state["weights"]["us-west-2"]
        # demand 40 < 0.9 x 64: today's rule, home at spill_at (1 - 0.9 / 1.25 = 0.28)
        self.assertAlmostEqual(share_at(20, 20), 0.28, places=2)
        # demand 100 > 0.9 x 64: capacity split 32 / 64, not 1 - 0.9 / 3.125 = 0.71
        self.assertAlmostEqual(share_at(50, 50), 0.5, places=2)
        # a bigger overflow (2 copies, 64): 64 / 96, not 0.71
        self.assertAlmostEqual(share_at(50, 25, 2), 0.667, places=2)

    def test_close_counts_overflow_load(self):
        # Home looks idle (8/32 = 25%) only because the overflow carries 30 requests: no close.
        sim = Sim(workload())
        sim.tick(home(30))
        sim.tick(home(30), overflow(0))
        self.assertEqual(sim.state["phase"], SPILLING)
        for _ in range(5):
            sim.tick(home(8), overflow(30))
        self.assertEqual(sim.state["phase"], SPILLING)
        self.assertAlmostEqual(sim.state["utilization"], 38 / 32, places=3)
        for _ in range(2):                         # total demand 15/32 = 47% < close_at
            sim.tick(home(10), overflow(5))
        self.assertEqual(sim.state["phase"], DRAINING)
        acts = []
        for _ in range(3):
            if sim.state["phase"] == CLOSED:
                break
            acts += sim.tick(home(12), overflow(0))
        self.assertEqual(sim.state["phase"], CLOSED)
        self.assertEqual([a.region for a in acts if isinstance(a, DeleteEndpoint)], ["us-west-2"])

    def test_share_is_capped(self):
        sim = Sim(workload(max_share=0.4, max_step=1.0))
        sim.tick(home(32))
        sim.tick(home(32), overflow(0))
        sim.tick(home(32), overflow(60))           # demand 92 vs 32: target 0.69, capped at 0.4
        self.assertEqual(sim.state["weights"]["us-west-2"], 0.4)

    def test_missing_metrics_fall_back_to_the_stall_signal(self):
        sim = Sim(workload())
        for _ in range(5):
            sim.tick(RegionObs(desired=1, current=1, concurrency=None))
        self.assertEqual(sim.state["phase"], CLOSED)
        self.assertIsNone(sim.state["utilization"])

    def test_hunt_stands_down_only_below_close_at(self):
        sim = Sim(workload())
        sim.tick(home(24))                         # pre-warm
        sim.tick(home(21), CREATING)               # 66%: still above close_at
        self.assertEqual(sim.state["phase"], HUNTING)
        sim.tick(home(15), CREATING)               # 47%: one quiet reading is not enough
        self.assertEqual(sim.state["phase"], HUNTING)
        sim.tick(home(24), CREATING)               # back up: the count restarts
        sim.tick(home(3), CREATING)
        self.assertEqual(sim.state["phase"], HUNTING)
        sim.tick(home(3), CREATING)                # clean_windows (2) quiet readings in a row
        self.assertEqual(sim.state["phase"], CLOSED)
        self.assertIn("us-west-2", sim.state["deleting"])


if __name__ == "__main__":
    unittest.main()
