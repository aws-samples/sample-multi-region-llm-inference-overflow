# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Several overflow Regions, and the controller growing its own overflow endpoints."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# aws.py imports boto3; a stub keeps these tests stdlib-only (as in test_handler).
if "boto3" not in sys.modules:
    import types
    _boto3 = types.ModuleType("boto3")
    _boto3.__version__ = "stub"
    _boto3.client = _boto3.resource = lambda *a, **k: None
    _botocore = types.ModuleType("botocore")
    _botocore.__version__ = "stub"
    _botocore_config = types.ModuleType("botocore.config")
    _botocore_config.Config = lambda **k: None
    sys.modules.update({"boto3": _boto3, "botocore": _botocore, "botocore.config": _botocore_config})

from xr_overflow.config import parse_config  # noqa: E402
from xr_overflow.controller import (CLOSED, DRAINING, HUNTING, SPILLING, ConfigureScaling,  # noqa: E402
                                    CreateEndpoint, DeleteEndpoint, RegionObs, SetInstanceCount, step)

ROLE = "arn:aws:iam::111122223333:role/x"
MIN = 60.0
ABSENT = RegionObs(in_service=False, exists=False, managed=False)
CREATING = RegionObs(in_service=False, exists=True, creating=True)


def workload(max_regions=2, max_instances=2, scaling_metric=None):
    bp = {"image": "img", "execution_role_arn": ROLE, "instance_types": ["ml.g7.2xlarge"],
          "max_instances": max_instances}
    if scaling_metric:
        bp.update(scaling_metric=scaling_metric, scaling_target=8.0)
    return parse_config({"workloads": [{
        "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-west-2", "us-east-2"],
        "hunt_parallelism": 1, "cooldown_minutes": 0, "clean_windows": 2, "drain_minutes": 2,
        "max_overflow_regions": max_regions, "grow_timeout_minutes": 10, "hunt_timeout_minutes": 15,
        "saturation": {"per_copy_capacity": 32, "max_step": 1.0}, "blueprint": bp,
        "endpoints": {"us-east-1": {"name": "home", "inference_component": "home-ic", "min": 1},
                      "us-west-2": {"name": "od-usw2", "on_demand": True},
                      "us-east-2": {"name": "od-use2", "on_demand": True}}}]}, {}).workloads[0]


def ep(conc, current=1, desired=None):
    return RegionObs(desired=current if desired is None else desired, current=current, exists=True,
                     concurrency=conc)


class Sim:
    def __init__(self, w):
        self.w, self.state, self.t = w, None, 0.0

    def tick(self, home, usw2=ABSENT, use2=ABSENT, errors=None):
        if errors:
            self.state["action_errors"] = errors
        self.state, acts = step(self.w, self.state, {"us-east-1": home, "us-west-2": usw2, "us-east-2": use2},
                                self.t)
        self.t += MIN
        return acts


def of(acts, cls):
    return [a for a in acts if isinstance(a, cls)]


class MultiOverflow(unittest.TestCase):
    def spill_to_usw2(self, sim):
        sim.tick(ep(30))                                   # u 0.94 -> hunt us-west-2
        self.assertEqual(sim.state["phase"], HUNTING)
        acts = sim.tick(ep(30), ep(0))                     # us-west-2 serves
        self.assertEqual(sim.state["phase"], SPILLING)
        self.assertEqual(of(acts, ConfigureScaling), [])   # no scaling target: the controller sizes it
        return acts

    def test_grow_and_hunt_independently_then_shrink_newest_first(self):
        sim = Sim(workload())
        self.spill_to_usw2(sim)
        # Demand 100 vs capacity 64 (home 1 + us-west-2 1): grow us-west-2 AND hunt us-east-2.
        acts = sim.tick(ep(30), ep(70))
        self.assertEqual([(a.region, a.count) for a in of(acts, SetInstanceCount)], [("us-west-2", 2)])
        self.assertEqual([a.region for a in of(acts, CreateEndpoint)], ["us-east-2"])
        self.assertEqual(sim.state["hunting"], ["us-east-2"])
        # us-west-2 got its second instance; us-east-2 serves. Demand 80 of 128: no more growth.
        sim.tick(ep(30), ep(25, current=2), ep(0))
        self.assertEqual(sim.state["extras"], ["us-east-2"])
        self.assertEqual(sim.state["growing"], {})
        wts = sim.state["weights"]
        self.assertAlmostEqual(wts["us-west-2"], 2 * wts["us-east-2"], places=3)
        self.assertAlmostEqual(sum(wts.values()), 1.0, places=3)
        # Demand falls to 30: 30 / 96 (without us-east-2) < close_at. Remove the newest Region first.
        for _ in range(2):
            acts = sim.tick(ep(15), ep(10, current=2), ep(5))
        self.assertEqual(sim.state["extras"], [])
        self.assertIn("us-east-2", sim.state["retiring"])
        self.assertEqual(sim.state["weights"]["us-east-2"], 0.0)
        for _ in range(2):  # drain_minutes, then delete
            acts = sim.tick(ep(20), ep(20, current=2), ep(0))
        self.assertIn("us-east-2", [a.region for a in of(acts, DeleteEndpoint)])
        # Then us-west-2 shrinks by one instance before the spill itself closes.
        acts = []
        for _ in range(2):
            acts += sim.tick(ep(10), ep(10, current=2), ABSENT)
        self.assertEqual([(a.region, a.count) for a in of(acts, SetInstanceCount)], [("us-west-2", 1)])
        for _ in range(6):
            sim.tick(ep(5), ep(1, current=1), ABSENT)
        self.assertIn(sim.state["phase"], (DRAINING, CLOSED))

    def test_eks_on_demand_deployment_grows_to_max_replicas(self):
        """An EKS workload has no SageMaker blueprint; the on-demand Deployment grows by replica up to the
        eks_blueprint's max_replicas and shrinks again (round 23: the check read only `blueprint`, so an EKS
        Deployment never grew, against what docs/eks.md said)."""
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            manifest = os.path.join(d, "m.yaml")
            with open(manifest, "w") as f:
                f.write("apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: '{name}', namespace: '{namespace}'}\n")
            w = parse_config({"workloads": [{
                "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-west-2", "us-east-2"],
                "hunt_parallelism": 1, "cooldown_minutes": 0, "clean_windows": 2, "drain_minutes": 2,
                "max_overflow_regions": 1, "grow_timeout_minutes": 10, "hunt_timeout_minutes": 15,
                "saturation": {"per_copy_capacity": 32, "max_step": 1.0},
                "eks_blueprint": {"manifest": manifest, "max_replicas": 3},
                "endpoints": {
                    "us-east-1": {"kind": "eks", "cluster": "home", "namespace": "llm", "deployment": "vllm",
                                  "url": "https://h.example.com/v1/chat/completions", "auth": "none", "min": 1},
                    "us-west-2": {"kind": "eks", "cluster": "od", "namespace": "llm", "deployment": "vllm-od",
                                  "url": "https://o.example.com/v1/chat/completions", "auth": "none", "on_demand": True},
                }}]}, {}).workloads[0]
        sim = Sim(w)
        self.spill_to_usw2(sim)
        acts = sim.tick(ep(30), ep(70))                          # demand 100 vs 64: grow the Deployment
        self.assertEqual([(a.region, a.count) for a in of(acts, SetInstanceCount)], [("us-west-2", 2)])
        for _ in range(6):                                       # the second pod takes minutes (node, image): 2 desired, 1 ready
            sim.tick(ep(30), ep(70, current=1, desired=2))
        self.assertIn("us-west-2", sim.state["growing"])         # still in progress, not "ended below target"
        self.assertEqual(sim.state["grow_blocked"], {})
        acts = []
        for _ in range(3):                                       # 110 vs 96: a third replica, once
            acts += sim.tick(ep(30), ep(40, current=2))
        self.assertEqual([(a.region, a.count) for a in of(acts, SetInstanceCount)], [("us-west-2", 3)])
        acts = []
        for _ in range(3):                                       # 150 vs 128, but max_replicas reached
            acts += sim.tick(ep(30), ep(40, current=3))
        self.assertEqual(of(acts, SetInstanceCount), [])
        acts = []
        for _ in range(3):                                       # demand fits with one replica less
            acts += sim.tick(ep(10), ep(10, current=3))
        self.assertEqual([(a.region, a.count) for a in of(acts, SetInstanceCount)][:1], [("us-west-2", 2)])

    def test_metrics_for_the_dashboard(self):
        sim = Sim(workload())
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))
        acts = sim.tick(ep(30), ep(25, current=2), ep(0))   # home + us-west-2 (2) + us-east-2 (1)
        m = {a.name: a.value for a in acts if type(a).__name__ == "Metric"}
        wts = sim.state["weights"]
        self.assertAlmostEqual(m["overflow_share"], 1 - wts["us-east-1"], places=3)  # both overflow Regions
        self.assertAlmostEqual(m["overflow_share"], wts["us-west-2"] + wts["us-east-2"], places=3)
        self.assertEqual(m["demand"], 30 * 1 + 25 * 2 + 0)
        self.assertEqual((m["capacity_home"], m["capacity_total"]), (32.0, 32.0 * 4))

    def test_refused_growth_keeps_the_reason(self):
        sim = Sim(workload(max_regions=1))
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))
        sim.state["action_error_reasons"] = {"us-west-2": "ResourceLimitExceeded: quota is 2 Instances"}
        sim.tick(ep(30), ep(70), errors=["us-west-2"])
        self.assertEqual(sim.state["last_grow_failure"]["reason"],
                         "request refused: ResourceLimitExceeded: quota is 2 Instances")
        self.assertNotIn("_error_reasons", sim.state)
        self.assertNotIn("action_error_reasons", sim.state)

    def test_failed_growth_is_blocked_but_the_hunt_goes_on(self):
        sim = Sim(workload())
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))                           # grow + hunt
        acts = sim.tick(ep(30), ep(70), CREATING, errors=["us-west-2"])  # quota refused the growth
        self.assertIn("us-west-2", sim.state["grow_blocked"])
        self.assertEqual(sim.state["hunting"], ["us-east-2"])
        acts = sim.tick(ep(30), ep(70), CREATING)
        self.assertEqual(of(acts, SetInstanceCount), [])   # not retried while blocked

    def test_rolled_back_growth_is_seen_on_the_next_poll(self):
        # Sandbox finding: an increase SageMaker accepted but could not deliver ends InService,
        # desired back at 1, with a FailureReason; not Failed.
        sim = Sim(workload(max_regions=1))
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))                                       # SetInstanceCount 2
        updating = RegionObs(desired=2, current=1, exists=True, concurrency=70, updating=True)
        for _ in range(3):
            sim.tick(ep(30), updating)
        self.assertIn("us-west-2", sim.state["growing"])               # still in progress
        acts = sim.tick(ep(30), ep(70))                                # rolled back: InService, 1/1
        self.assertEqual(sim.state["growing"], {})
        self.assertIn("us-west-2", sim.state["grow_blocked"])
        self.assertEqual(of(acts, SetInstanceCount), [])
        self.assertEqual(sim.state["phase"], SPILLING)

    def test_growth_without_capacity_is_seen_when_updating_ends(self):
        # Sandbox finding: insufficient capacity ends the update InService with desired still at the
        # target, current below it, and a FailureReason saying SageMaker keeps trying.
        sim = Sim(workload(max_regions=1))
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))                                       # SetInstanceCount 2
        ice = RegionObs(desired=2, current=1, exists=True, concurrency=70, failure_reason=(
            "Unable to provision all the requested ML compute capacity due to InsufficientInstanceCapacity"))
        acts = sim.tick(ep(30), ice)
        self.assertEqual(sim.state["growing"], {})
        self.assertIn("us-west-2", sim.state["grow_blocked"])
        self.assertIn("InsufficientInstanceCapacity", sim.state["last_grow_failure"]["reason"])
        self.assertEqual(of(acts, SetInstanceCount), [])
        self.assertEqual(sim.state["phase"], SPILLING)

    def test_late_instance_after_failed_growth_is_used_but_not_requested_again(self):
        sim = Sim(workload(max_regions=1))
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))                                       # SetInstanceCount 2
        ice = RegionObs(desired=2, current=1, exists=True, concurrency=70, failure_reason="InsufficientInstanceCapacity")
        sim.tick(ep(30), ice)
        self.assertIn("us-west-2", sim.state["grow_blocked"])
        for _ in range(30):                                            # block expires; still 1 of 2
            acts = sim.tick(ep(30), ice)
            self.assertEqual(of(acts, SetInstanceCount), [])           # SageMaker is still trying
        self.assertNotIn("us-west-2", sim.state["grow_blocked"])
        sim.tick(ep(30), RegionObs(desired=2, current=2, exists=True, concurrency=35))  # it arrives
        self.assertEqual(sim.state["copies"], {"us-west-2": 2})
        self.assertEqual(sim.state["phase"], SPILLING)

    def test_growth_times_out(self):
        sim = Sim(workload(max_regions=1))
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))
        for _ in range(10):                                # still Updating, 1 instance of 2
            sim.tick(ep(30), RegionObs(desired=2, current=1, exists=True, concurrency=70, updating=True))
        self.assertEqual(sim.state["growing"], {})
        self.assertIn("us-west-2", sim.state["grow_blocked"])
        self.assertEqual(sim.state["last_grow_failure"]["reason"], "timeout")

    def test_single_region_default_never_hunts_a_second(self):
        sim = Sim(workload(max_regions=1, max_instances=1))
        self.spill_to_usw2(sim)
        acts = sim.tick(ep(30), ep(70))
        self.assertEqual(of(acts, CreateEndpoint), [])
        self.assertEqual(of(acts, SetInstanceCount), [])

    def test_autoscaled_overflow_is_not_grown_by_the_controller(self):
        sim = Sim(workload(scaling_metric="SageMakerVariantInvocationsPerInstance"))
        sim.tick(ep(30))
        acts = sim.tick(ep(30), ep(0))
        self.assertEqual([a.region for a in of(acts, ConfigureScaling)], ["us-west-2"])
        acts = sim.tick(ep(30), ep(70))
        self.assertEqual(of(acts, SetInstanceCount), [])

    def test_first_overflow_lost_promotes_the_next(self):
        sim = Sim(workload())
        self.spill_to_usw2(sim)
        sim.tick(ep(30), ep(70))
        sim.tick(ep(30), ep(35, current=2), ep(0))
        lost = RegionObs(in_service=False, exists=True, failed=True)
        acts = sim.tick(ep(30), lost, ep(40))
        self.assertEqual(sim.state["overflow"], "us-east-2")
        self.assertEqual(sim.state["phase"], SPILLING)
        self.assertIn("us-west-2", [a.region for a in of(acts, DeleteEndpoint)])

    def test_overflow_with_copies_on_their_way_is_not_lost(self):
        """Round 24: Karpenter evicted the only overflow pod (NodePool drift) and a new one was pulling its
        image; the controller read "0 ready" as lost, closed the spill and deleted the Deployment. Not serving
        but creating is a replacement in progress, kept; not serving with a capacity failure is lost."""
        sim = Sim(workload(max_regions=1))
        self.spill_to_usw2(sim)
        recreating = RegionObs(desired=1, current=0, exists=True, in_service=False, creating=True)
        for _ in range(3):
            acts = sim.tick(ep(30), recreating)
        self.assertEqual(sim.state["phase"], SPILLING)
        self.assertEqual(of(acts, DeleteEndpoint), [])
        acts = sim.tick(ep(30), ep(20))                                   # back, serving
        self.assertEqual(sim.state["phase"], SPILLING)
        gone = RegionObs(desired=1, current=0, exists=True, in_service=False, creating=False, ice_failure=True)
        acts = sim.tick(ep(30), gone)
        self.assertEqual(sim.state["phase"], CLOSED)
        self.assertIn("us-west-2", [a.region for a in of(acts, DeleteEndpoint)])


if __name__ == "__main__":
    unittest.main()


class WarmFallbacksAsExtras(unittest.TestCase):
    """A warm fallback that already serves joins a spill as an extra Region at once: no hunt, no create,
    and the controller never grows or shrinks it."""

    def workload(self, max_regions=3):
        bp = {"image": "img", "execution_role_arn": ROLE, "instance_types": ["ml.g7.2xlarge"], "max_instances": 2}
        return parse_config({"workloads": [{
            "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-west-2", "us-east-2", "eu-west-1"],
            "hunt_parallelism": 1, "cooldown_minutes": 0, "clean_windows": 2, "drain_minutes": 2,
            "max_overflow_regions": max_regions, "grow_timeout_minutes": 10, "hunt_timeout_minutes": 15,
            "saturation": {"per_copy_capacity": 32, "max_step": 1.0}, "blueprint": bp,
            "endpoints": {"us-east-1": {"name": "home", "min": 1},
                          "us-west-2": {"name": "warm-usw2", "min": 1},
                          "us-east-2": {"name": "warm-use2", "min": 1},
                          "eu-west-1": {"name": "od-euw1", "on_demand": True}}}]}, {}).workloads[0]

    def tick(self, w, state, t, home, usw2, use2, euw1=ABSENT):
        return step(w, state, {"us-east-1": home, "us-west-2": usw2, "us-east-2": use2, "eu-west-1": euw1}, t)

    def test_second_warm_fallback_joins_without_a_hunt(self):
        w = self.workload()
        st, acts = self.tick(w, None, 0.0, ep(31), ep(0), ep(0))       # home at 0.97: a warm fallback serves
        self.assertEqual(st["phase"], SPILLING)
        self.assertEqual(st["overflow"], "us-west-2")
        # Demand 70 on 64 of capacity (home + us-west-2): one more Region is needed. us-east-2 is warm and
        # serving: it joins this poll; nothing is created, nothing is hunted.
        st, acts = self.tick(w, st, MIN, ep(31), ep(39), ep(0))
        self.assertEqual(st["extras"], ["us-east-2"])
        self.assertEqual(st["hunting"], [])
        self.assertEqual(of(acts, CreateEndpoint), [])
        self.assertEqual(st["capacities"]["us-east-2"], 32)
        self.assertGreater(st["weights"]["us-east-2"], 0)
        # Still short (demand 100 on 96): no warm Region left, so the on-demand one is hunted.
        st, acts = self.tick(w, st, 2 * MIN, ep(31), ep(39), ep(30))
        self.assertEqual([a.region for a in of(acts, CreateEndpoint)], ["eu-west-1"])
        self.assertEqual(st["hunting"], ["eu-west-1"])
        # The controller never resizes a warm fallback, whatever the demand.
        self.assertEqual(of(acts, SetInstanceCount), [])

    def test_warm_extra_is_retired_not_deleted(self):
        w = self.workload(max_regions=2)
        st, _ = self.tick(w, None, 0.0, ep(31), ep(0), ep(0))
        st, _ = self.tick(w, st, MIN, ep(31), ep(39), ep(0))
        self.assertEqual(st["extras"], ["us-east-2"])
        acts = []
        for i in range(2, 4):  # demand falls: 20 on 64 without us-east-2 is far below close_at
            st, a = self.tick(w, st, i * MIN, ep(10), ep(10), ep(0))
            acts += a
        self.assertEqual(st["extras"], [])
        self.assertIn("us-east-2", st["retiring"])
        for i in range(4, 7):  # drained, then "released": nothing to do for a warm fallback
            st, a = self.tick(w, st, i * MIN, ep(10), ep(10), ep(0))
            acts += a
        self.assertNotIn("us-east-2", st["retiring"])
        self.assertEqual(of(acts, DeleteEndpoint), [])
        self.assertEqual(of(acts, SetInstanceCount), [])


class RecordedSageMakerResponses(unittest.TestCase):
    """DescribeEndpoint responses recorded in the sandbox (S21), fed through the real observation code."""

    ICE = ("Unable to provision all the requested ML compute capacity due to InsufficientInstanceCapacity error. "
           "We are working to provision the remaining capacity. You can check the CurrentInstanceCount status "
           "in the AWS Console or using DescribeEndpoint api.")

    class FakeSageMaker:
        def __init__(self):
            self.response = None

        def describe_endpoint(self, EndpointName):
            return self.response

        def list_tags(self, ResourceArn):
            from xr_overflow.config import MANAGED_TAG
            return {"Tags": [{"Key": MANAGED_TAG[0], "Value": MANAGED_TAG[1]}]}

    def response(self, status, current, desired, failure=None):
        d = {"EndpointName": "od-usw2", "EndpointArn": "arn:aws:sagemaker:us-west-2:111122223333:endpoint/od-usw2",
             "EndpointStatus": status, "ProductionVariants": [{
                 "VariantName": "AllTraffic", "CurrentInstanceCount": current, "DesiredInstanceCount": desired,
                 "CurrentInstanceType": "ml.g6e.xlarge"}]}
        if failure:
            d["FailureReason"] = failure
        return d

    def test_insufficient_capacity_on_growth_as_sagemaker_reports_it(self):
        from unittest import mock
        from xr_overflow import aws
        w = workload(max_regions=1)
        fake = self.FakeSageMaker()
        observe = lambda: aws._observe_on_demand(w, w.endpoints["us-west-2"])  # noqa: E731
        sim = Sim(w)
        with mock.patch.object(aws, "client", lambda service, region: fake):
            MultiOverflow.spill_to_usw2(self, sim)
            sim.tick(ep(30), ep(70))                                   # SetInstanceCount 2
            fake.response = self.response("Updating", 1, 2)            # what SageMaker shows for ~16 min
            for _ in range(5):
                sim.tick(ep(30), observe())
            self.assertIn("us-west-2", sim.state["growing"])
            fake.response = self.response("InService", 1, 2, self.ICE)  # after the provisioning timeout
            o = observe()
            self.assertTrue(o.serving and not o.updating and not o.failed)
            acts = sim.tick(ep(30), o)
        self.assertEqual(sim.state["growing"], {})
        self.assertIn("us-west-2", sim.state["grow_blocked"])
        self.assertIn("InsufficientInstanceCapacity", sim.state["last_grow_failure"]["reason"])
        self.assertEqual(of(acts, SetInstanceCount), [])
        self.assertEqual(sim.state["phase"], SPILLING)
        self.assertGreater(sim.state["weights"]["us-west-2"], 0)       # the serving instance keeps its share


class InstanceCap(unittest.TestCase):
    """[limits] max_total_instances: the budget step() may use for new instances this poll."""

    def test_config(self):
        raw = lambda extra: {"workloads": [{"id": "w", "home": "us-east-1",  # noqa: E731
                             "allowed_regions": ["us-east-1", "us-west-2"],
                             "endpoints": {"us-east-1": {"name": "h", "min": 1}, "us-west-2": {"name": "f", "min": 1}}}],
                             **extra}
        self.assertIsNone(parse_config(raw({}), {}).max_total_instances)
        self.assertEqual(parse_config(raw({"limits": {"max_total_instances": 6}}), {}).max_total_instances, 6)
        for bad in ({"limits": {"max_total_instances": 0}}, {"limits": {"max_total_instances": "6"}},
                    {"limits": {"max_instances": 6}}, {"limit": {"max_total_instances": 6}}):
            with self.assertRaises(Exception):
                parse_config(raw(bad), {})

    def test_no_budget_no_hunt(self):
        w = workload()
        state, acts = step(w, None, {"us-east-1": ep(30), "us-west-2": ABSENT, "us-east-2": ABSENT}, 0.0, budget=0)
        self.assertEqual(of(acts, CreateEndpoint), [])
        self.assertEqual(state["reason"], "stalled, instance cap reached")
        self.assertIn("instance_cap_reached", [a.name for a in acts if type(a).__name__ == "Metric"])
        state, acts = step(w, None, {"us-east-1": ep(30), "us-west-2": ABSENT, "us-east-2": ABSENT}, 0.0, budget=1)
        self.assertEqual([a.region for a in of(acts, CreateEndpoint)], ["us-west-2"])

    def test_budget_limits_growth_and_the_extra_hunt(self):
        sim = Sim(workload())
        MultiOverflow.spill_to_usw2(self, sim)
        # Demand far above capacity, but only one more unit allowed: growth gets it, no extra hunt.
        sim.state, acts = step(sim.w, sim.state, {"us-east-1": ep(30), "us-west-2": ep(70), "us-east-2": ABSENT},
                               sim.t, budget=1)
        self.assertEqual([(a.region, a.count) for a in of(acts, SetInstanceCount)], [("us-west-2", 2)])
        self.assertEqual(of(acts, CreateEndpoint), [])

    def test_counting(self):
        from xr_overflow.controller import added_units, managed_units
        w = workload()
        obs = {"us-east-1": ep(30, current=4), "us-west-2": ep(10, current=1, desired=2), "us-east-2": ABSENT}
        self.assertEqual(managed_units(w, obs), 2)       # home not counted; desired counts
        unknown = {**obs, "us-east-2": RegionObs(ok=False, in_service=False)}
        self.assertEqual(managed_units(w, unknown), 4)   # unobservable counts as max_instances (2)
        self.assertEqual(added_units([CreateEndpoint("us-east-2", "x"), SetInstanceCount("us-west-2", 3, "x"),
                                      SetInstanceCount("us-west-2", 1, "x")], obs), 2)
