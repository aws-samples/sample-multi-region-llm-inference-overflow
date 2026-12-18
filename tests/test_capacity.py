# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The capacity probe against a simulated server, and per-instance-type capacity in the controller."""

import io
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow.capacity import Stage, default_body, recommend, run_stages  # noqa: E402
from xr_overflow.config import parse_config  # noqa: E402
from xr_overflow.controller import RegionObs, _capacity, step  # noqa: E402


class SlotServer:
    """A container that runs `slots` requests at once; the rest wait (like vLLM max-num-seqs)."""

    def __init__(self, slots, service=0.02, fail_above=None):
        self.sem, self.service, self.fail_above = threading.BoundedSemaphore(slots), service, fail_above
        self.in_flight, self.lock = 0, threading.Lock()

    def __call__(self, body):
        with self.lock:
            self.in_flight += 1
            n = self.in_flight
        try:
            if self.fail_above and n > self.fail_above:
                raise RuntimeError("overloaded")
            with self.sem:
                time.sleep(self.service)
        finally:
            with self.lock:
                self.in_flight -= 1


def stage(level, p90, rps, errors=0):
    s = Stage(level, 10.0, ok=int(rps * 10), errors=errors)
    s.latencies = [p90 * 0.9] * 8 + [p90] * 2
    return s


class Recommend(unittest.TestCase):
    def test_knee_is_the_last_level_within_the_latency_limit(self):
        stages = [stage(1, 5.0, 0.2), stage(8, 5.2, 1.5), stage(16, 5.4, 3.0), stage(32, 6.0, 5.5),
                  stage(48, 9.0, 5.6), stage(64, 12.0, 5.6)]
        rec = recommend(stages, copies=1)
        self.assertEqual((rec.per_copy_capacity, rec.endpoint_level, rec.plateau_level), (32, 32, 48))

    def test_divided_by_copies_and_errors_stop_the_search(self):
        stages = [stage(1, 5.0, 0.2), stage(32, 5.5, 6.0), stage(64, 6.0, 11.0, errors=5)]
        rec = recommend(stages, copies=2)
        self.assertEqual((rec.per_copy_capacity, rec.endpoint_level), (16, 32))

    def test_highest_level_still_passing_says_test_higher(self):
        rec = recommend([stage(1, 5.0, 0.2), stage(8, 5.1, 1.6)], copies=1)
        self.assertEqual(rec.per_copy_capacity, 8)
        self.assertIn("test higher levels", rec.reason)

    def test_nothing_measured(self):
        self.assertIsNone(recommend([Stage(1, 10.0, errors=3)], copies=1).per_copy_capacity)


class RunStages(unittest.TestCase):
    def test_finds_the_slot_count_of_a_simulated_container(self):
        server = SlotServer(slots=8)
        stages = run_stages(server, [b"{}"], [1, 2, 4, 8, 12, 16, 32], 0.4, out=io.StringIO())
        rec = recommend(stages, copies=1, latency_factor=1.5)
        self.assertEqual(rec.per_copy_capacity, 8)        # above 8 requests wait: mean latency 1.5x at 12

    def test_stops_early_when_a_level_fails(self):
        server = SlotServer(slots=64, fail_above=6)
        out = io.StringIO()
        stages = run_stages(server, [b"{}"], [1, 4, 16, 32, 64], 0.3, out=out)
        self.assertEqual([s.level for s in stages], [1, 4, 16, 32])   # 10% errors at 16, 22% at 32: stop
        self.assertIn("stopping", out.getvalue())
        self.assertEqual(recommend(stages, copies=1).per_copy_capacity, 4)

    def test_default_body_names_the_served_model(self):
        self.assertIn(b'"model": "m"', default_body({"SM_VLLM_SERVED_MODEL_NAME": "m"}))
        self.assertNotIn(b'"model"', default_body({}))


def workload(by_type=None):
    sat = {"per_copy_capacity": 32, "max_step": 1.0}
    if by_type:
        sat["per_copy_capacity_by_type"] = by_type
    return parse_config({"workloads": [{
        "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-west-2", "us-east-2"],
        "hunt_parallelism": 1, "cooldown_minutes": 0, "clean_windows": 2, "max_overflow_regions": 2,
        "saturation": sat, "blueprint": {"image": "i", "execution_role_arn": "arn:aws:iam::111122223333:role/x",
                                         "instance_types": ["ml.g7.2xlarge", "ml.g7e.2xlarge"]},
        "endpoints": {"us-east-1": {"name": "home", "inference_component": "ic", "min": 1},
                      "us-west-2": {"name": "a", "on_demand": True},
                      "us-east-2": {"name": "b", "on_demand": True}}}]}, {}).workloads[0]


class PerTypeCapacity(unittest.TestCase):
    def test_config_validation(self):
        with self.assertRaises(Exception) as e:
            workload({"g7e": 56})
        self.assertIn("not an ml.* instance type", str(e.exception))
        with self.assertRaises(Exception):
            workload({"ml.g7e.2xlarge": 0})

    def test_capacity_follows_instance_types_and_pools(self):
        sat = workload({"ml.g7e.2xlarge": 56}).saturation
        self.assertEqual(_capacity(sat, RegionObs(current=2, instance_type="ml.g7.2xlarge")), 64)
        self.assertEqual(_capacity(sat, RegionObs(current=1, instance_type="ml.g7e.2xlarge")), 56)
        self.assertEqual(_capacity(sat, RegionObs(current=1, instance_type=None)), 32)  # unknown: default
        mixed = RegionObs(current=3, instance_mix=(("ml.g7.2xlarge", 1), ("ml.g7e.2xlarge", 2)))
        self.assertEqual(_capacity(sat, mixed), 32 + 2 * 56)

    def test_home_utilization_and_overflow_split_use_per_type_capacity(self):
        w = workload({"ml.g7e.2xlarge": 64})
        home = RegionObs(desired=1, current=1, exists=True, concurrency=40, instance_type="ml.g7e.2xlarge")
        absent = RegionObs(in_service=False, exists=False, managed=False)
        s, _ = step(w, None, {"us-east-1": home, "us-west-2": absent, "us-east-2": absent}, 0.0)
        self.assertAlmostEqual(s["utilization"], 40 / 64, places=3)   # with 32 it would be 1.25
        self.assertEqual(s["phase"], "CLOSED")
        # Two overflow Regions, one g7 instance and one g7e: the share splits 32 : 64.
        hot = RegionObs(desired=1, current=1, exists=True, concurrency=120, instance_type="ml.g7e.2xlarge")
        g7 = RegionObs(desired=1, current=1, exists=True, concurrency=0, instance_type="ml.g7.2xlarge",
                       managed=True)
        g7e = RegionObs(desired=1, current=1, exists=True, concurrency=0, instance_type="ml.g7e.2xlarge",
                        managed=True)
        state, t = None, 0.0
        for obs in ({"us-west-2": absent, "us-east-2": absent}, {"us-west-2": g7, "us-east-2": absent},
                    {"us-west-2": g7, "us-east-2": absent}, {"us-west-2": g7, "us-east-2": g7e},
                    {"us-west-2": g7, "us-east-2": g7e}):
            state, _ = step(w, state, {"us-east-1": hot, **obs}, t)
            t += 60
        self.assertEqual(state["extras"], ["us-east-2"])
        wts = state["weights"]
        self.assertAlmostEqual(wts["us-east-2"], 2 * wts["us-west-2"], places=3)


if __name__ == "__main__":
    unittest.main()
