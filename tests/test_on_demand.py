# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""On-demand fallbacks (created when hunted, deleted when released) and the metric trigger."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.controller import (CLOSED, DRAINING, HUNTING, SPILLING, ConfigureScaling,  # noqa: E402
                                    CreateEndpoint, DeleteEndpoint, RegionObs, SetMinCapacity, step)

MIN = 60.0
ROLE = "arn:aws:iam::111122223333:role/xr-overflow-endpoint"
ABSENT = RegionObs(in_service=False, exists=False, managed=False)
CREATING = RegionObs(in_service=False, exists=True, current=0)
SERVING = RegionObs(desired=1, current=1, exists=True, instance_type="ml.g6e.xlarge")


def raw(**overrides):
    w = {
        "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-east-2", "us-west-2"],
        "stall_minutes": 2, "hunt_parallelism": 2, "hunt_timeout_minutes": 20,
        "blueprint": {"image": "img.{region}", "execution_role_arn": ROLE,
                      "instance_types": ["ml.g6e.xlarge", "ml.g6.xlarge", "ml.g7e.2xlarge"]},
        "endpoints": {
            "us-east-1": {"name": "llm-use1", "inference_component": "llm-use1-ic", "min": 1},
            "us-east-2": {"name": "llm-use2-od", "on_demand": True},
            "us-west-2": {"name": "llm-usw2-od", "on_demand": True, "instance_types": ["ml.g6.xlarge"]},
        }}
    w.update(overrides)
    return {"workloads": [w]}


def kinds(actions, cls):
    return sorted(a.region for a in actions if isinstance(a, cls))


class OnDemandConfig(unittest.TestCase):
    def test_parses(self):
        w = parse_config(raw(), {}).workloads[0]
        self.assertTrue(w.endpoints["us-east-2"].on_demand)
        self.assertFalse(w.endpoints["us-east-2"].warm)
        self.assertEqual(w.endpoints["us-east-2"].resource_id, "endpoint/llm-use2-od/variant/AllTraffic")
        self.assertEqual(w.endpoints["us-west-2"].instance_types, ("ml.g6.xlarge",))
        self.assertEqual(w.blueprint.instance_types[0], "ml.g6e.xlarge")

    def test_rules(self):
        r = raw()
        del r["workloads"][0]["blueprint"]
        r["workloads"][0]["endpoints"]["us-east-1"]["on_demand"] = True
        r["workloads"][0]["endpoints"]["us-east-2"]["min"] = 1
        r["workloads"][0]["endpoints"]["us-west-2"]["instance_types"] = ["g6.xlarge"] * 6
        with self.assertRaises(ConfigError) as err:
            parse_config(r, {})
        msg = str(err.exception)
        for expected in ("need a [workloads.blueprint]", "home endpoint cannot be on_demand",
                         "'min' does not apply", "at most 5 entries"):
            self.assertIn(expected, msg)

    def test_blueprint_and_trigger_validation(self):
        r = raw(trigger={"namespace": "AWS/SageMaker", "metric": "X", "threshold": "high", "period": 45})
        r["workloads"][0]["blueprint"].update(execution_role_arn="not-a-role", model_data="s3://b/model.tar.gz",
                                              scaling_metric="SageMakerVariantInvocationsPerInstance")
        with self.assertRaises(ConfigError) as err:
            parse_config(r, {})
        msg = str(err.exception)
        for expected in ("execution_role_arn must be an IAM role ARN", "S3 prefix ending in '/'",
                         "scaling_metric and scaling_target together", "threshold is required",
                         "period must be"):
            self.assertIn(expected, msg)

    def test_trigger_parses(self):
        w = parse_config(raw(trigger={"namespace": "AWS/SageMaker", "metric": "ModelLatency",
                                      "dimensions": {"EndpointName": "llm-use1"}, "stat": "p90",
                                      "threshold": 2_000_000, "comparison": ">"}), {}).workloads[0]
        self.assertTrue(w.trigger.breached(2_000_001))
        self.assertFalse(w.trigger.breached(2_000_000))


class OnDemandLifecycle(unittest.TestCase):
    def setUp(self):
        self.w = parse_config(raw(), {}).workloads[0]
        self.state, self.t = None, 0.0

    def tick(self, home, **fallbacks):
        obs = {"us-east-2": ABSENT, "us-west-2": ABSENT, **{k.replace("_", "-"): v for k, v in fallbacks.items()}}
        obs["us-east-1"] = home
        self.state, acts = step(self.w, self.state, obs, self.t)
        self.t += MIN
        return acts

    def test_create_spill_drain_delete(self):
        stalled, healthy = RegionObs(desired=2, current=1), RegionObs(desired=1, current=1)
        self.tick(stalled)
        self.tick(stalled)
        acts = self.tick(stalled)  # 2 min stalled -> create both
        self.assertEqual(self.state["phase"], HUNTING)
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-east-2", "us-west-2"])

        acts = self.tick(stalled, us_east_2=CREATING, us_west_2=CREATING)  # nothing re-created
        self.assertEqual(kinds(acts, CreateEndpoint), [])
        self.assertEqual(kinds(acts, DeleteEndpoint), [])  # in-use endpoints are not collected

        acts = self.tick(stalled, us_east_2=CREATING, us_west_2=SERVING)  # us-west-2 wins
        self.assertEqual((self.state["phase"], self.state["overflow"]), (SPILLING, "us-west-2"))
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-east-2"])  # loser deleted
        self.assertEqual(kinds(acts, ConfigureScaling), [])  # no scaling_metric: the controller sizes it
        self.assertEqual(self.state["deleting"], ["us-east-2"])
        self.assertEqual(self.state["weights"]["us-west-2"], 0.2)

        # DeleteEndpoint on a Creating endpoint can fail: it is retried until gone.
        acts = self.tick(stalled, us_east_2=CREATING, us_west_2=SERVING)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-east-2"])
        acts = self.tick(stalled, us_east_2=RegionObs(in_service=False, deleting=True), us_west_2=SERVING)
        self.assertEqual(kinds(acts, DeleteEndpoint), [])
        self.tick(stalled, us_west_2=SERVING)  # us-east-2 gone
        self.assertEqual(self.state["deleting"], [])

        for _ in range(30):
            if self.state["phase"] == DRAINING:
                break
            self.tick(healthy, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], DRAINING)
        acts = []
        while self.state["phase"] == DRAINING:
            acts = self.tick(healthy, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], CLOSED)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-west-2"])
        self.assertFalse(any(isinstance(a, SetMinCapacity) for a in acts))
        acts = self.tick(healthy, us_west_2=RegionObs(in_service=False, exists=True, deleting=True))
        self.assertEqual(kinds(acts, DeleteEndpoint), [])  # already deleting: no repeat
        self.tick(healthy)
        self.assertEqual(self.state["deleting"], [])

    def test_failed_create_moves_on_without_waiting_for_timeout(self):
        ice = RegionObs(desired=2, current=1, ice_failure=True)
        failed = RegionObs(in_service=False, exists=True, failed=True, ice_failure=True)
        self.w = parse_config(raw(hunt_parallelism=1), {}).workloads[0]
        acts = self.tick(ice)
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-east-2"])
        acts = self.tick(ice, us_east_2=failed)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-east-2"])  # failed endpoint cleaned up
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-west-2"])  # next Region right away
        self.assertEqual(self.state["hunting"], ["us-west-2"])

    def test_unmanaged_endpoint_with_same_name_is_never_touched(self):
        foreign = RegionObs(desired=1, current=1, exists=True, managed=False)
        acts = self.tick(RegionObs(desired=2, current=1, ice_failure=True), us_east_2=foreign)
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-west-2"])
        self.assertEqual(kinds(acts, DeleteEndpoint), [])

    def test_leftover_managed_endpoint_is_collected(self):
        acts = self.tick(RegionObs(desired=1, current=1), us_east_2=SERVING)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-east-2"])
        self.assertNotIn("us-east-2", self.state["serving"])

    def test_home_recovers_while_creating(self):
        stalled = RegionObs(desired=2, current=1, ice_failure=True)
        self.tick(stalled)
        acts = self.tick(RegionObs(desired=1, current=1), us_east_2=CREATING, us_west_2=CREATING)
        self.assertEqual(self.state["phase"], CLOSED)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-east-2", "us-west-2"])


class MetricTrigger(unittest.TestCase):
    def test_home_still_creating_is_not_a_stall(self):
        # Sandbox finding: a new home inference component (Creating, desired 1, current 0)
        # opened spill before it ever served.
        w = parse_config(raw(), {}).workloads[0]
        state, t = None, 0.0
        creating = RegionObs(in_service=False, desired=1, current=0)
        for _ in range(5):
            state, acts = step(w, state, {"us-east-1": creating, "us-east-2": ABSENT, "us-west-2": ABSENT}, t)
            t += MIN
        self.assertEqual(state["phase"], CLOSED)
        self.assertEqual(kinds(acts, CreateEndpoint), [])

    def test_failed_prewarm_call_moves_on(self):
        # Sandbox finding: RegisterScalableTarget was rejected (missing permission); the hunt
        # should give up on that Region at the next poll, not after hunt_timeout_minutes.
        w = parse_config(raw(hunt_parallelism=1), {}).workloads[0]
        ice = RegionObs(desired=2, current=1, ice_failure=True)
        state, acts = step(w, None, {"us-east-1": ice, "us-east-2": ABSENT, "us-west-2": ABSENT}, 0.0)
        self.assertEqual(state["hunting"], ["us-east-2"])
        state["action_errors"] = ["us-east-2"]
        state, acts = step(w, state, {"us-east-1": ice, "us-east-2": ABSENT, "us-west-2": ABSENT}, MIN)
        self.assertEqual(state["hunting"], ["us-west-2"])
        self.assertNotIn("action_errors", state)

    def test_metric_breach_counts_as_stall(self):
        w = parse_config(raw(trigger={"namespace": "AWS/SageMaker", "metric": "ModelLatency",
                                      "threshold": 1}), {}).workloads[0]
        state, t = None, 0.0
        breach = RegionObs(desired=1, current=1, metric_breach=True)
        for _ in range(3):
            state, acts = step(w, state, {"us-east-1": breach, "us-east-2": ABSENT, "us-west-2": ABSENT}, t)
            t += MIN
        self.assertEqual(state["phase"], HUNTING)
        state, acts = step(w, state, {"us-east-1": RegionObs(desired=1, current=1),
                                      "us-east-2": CREATING, "us-west-2": CREATING}, t)
        self.assertEqual(state["phase"], CLOSED)  # breach gone during the hunt: stand down


if __name__ == "__main__":
    unittest.main()


class UnhealthyHome(unittest.TestCase):
    """[workloads.health]: a home that is up but failing opens a spill at once and hands the overflow
    everything but the probe share; when the metrics clear, the share steps down and the spill drains."""

    def setUp(self):
        self.w = parse_config(raw(health={"error_rate": 0.2, "minutes": 2, "probe_share": 0.1}), {}).workloads[0]
        self.state, self.t = None, 0.0

    def tick(self, home, **fallbacks):
        obs = {"us-east-2": ABSENT, "us-west-2": ABSENT, **{k.replace("_", "-"): v for k, v in fallbacks.items()}}
        obs["us-east-1"] = home
        self.state, acts = step(self.w, self.state, obs, self.t)
        self.t += MIN
        return acts

    def test_parses_and_validates(self):
        self.assertEqual((self.w.health.error_rate, self.w.health.minutes, self.w.health.min_requests,
                          self.w.health.source, self.w.health.probe_share), (0.2, 2, 20, "sagemaker", 0.1))
        with self.assertRaises(ConfigError) as cm:
            parse_config(raw(health={"error_rate": 2, "source": "router", "bogus": 1}), {})
        msg = str(cm.exception)
        for part in ("error_rate", "unknown key 'bogus'", "needs namespace"):
            self.assertIn(part, msg)

    def test_unhealthy_home_spills_all_but_the_probe_share(self):
        self.tick(HEALTHY)
        sick = RegionObs(desired=1, current=1, unhealthy=True, health_detail="45% errors over 2 min")
        acts = self.tick(sick)
        self.assertEqual(self.state["phase"], HUNTING)          # at once: the window in the metric is the damping
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-east-2", "us-west-2"])
        self.tick(sick, us_east_2=CREATING, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], SPILLING)
        self.assertEqual(self.state["reason"], "home unhealthy (45% errors over 2 min), us-west-2 serving")
        self.assertEqual(self.state["weights"], {"us-east-1": 0.1, "us-east-2": 0.0, "us-west-2": 0.9})
        for _ in range(10):
            self.tick(sick, us_west_2=SERVING)
        self.assertEqual(self.state["weights"]["us-west-2"], 0.9)  # stays while unhealthy, cooldown or not
        self.tick(HEALTHY, us_west_2=SERVING)                      # metrics clear: back to the ramp
        self.assertEqual(self.state["weights"]["us-west-2"], 0.5)
        self.assertEqual(self.state["reason"], "home back, us-west-2 serving")
        for _ in range(15):
            if self.state["phase"] == DRAINING:
                break
            self.tick(HEALTHY, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], DRAINING)

    def test_unhealthy_while_draining_reopens(self):
        self.tick(HEALTHY)
        sick = RegionObs(desired=1, current=1, unhealthy=True, health_detail="30% errors over 2 min")
        self.tick(sick)
        self.tick(sick, us_west_2=SERVING)
        self.state.update(phase=DRAINING, drain_since=self.t)
        self.tick(sick, us_west_2=SERVING)
        self.assertEqual((self.state["phase"], self.state["reason"]), (SPILLING, "home unhealthy again"))


class HomeHealthMetrics(unittest.TestCase):
    """aws._home_health: the CloudWatch read behind [workloads.health], SageMaker and router sources."""

    class CW:
        def __init__(self, values):
            self.values, self.calls = values, []

        def get_metric_data(self, **kw):
            self.calls.append(kw)
            return {"MetricDataResults": [{"Id": q["Id"], "Values": self.values.get(q["Id"], [])}
                                          for q in kw["MetricDataQueries"]]}

    def health(self, cw, **h):
        from unittest.mock import patch
        from xr_overflow import aws
        w = parse_config(raw(health={"error_rate": 0.2, "minutes": 3, **h}), {}).workloads[0]
        with patch.object(aws, "client", lambda service, region: cw):
            return aws._home_health(w)

    def test_sagemaker_source_reads_the_inference_component_metrics(self):
        cw = self.CW({"e": [30.0], "t": [100.0]})
        self.assertEqual(self.health(cw), (True, "30% errors over 3 min"))
        q = cw.calls[0]["MetricDataQueries"]
        self.assertEqual([x["MetricStat"]["Metric"]["MetricName"] for x in q], ["Invocation5XXErrors", "Invocations"])
        self.assertEqual(q[0]["MetricStat"]["Metric"]["Dimensions"], [{"Name": "InferenceComponentName", "Value": "llm-use1-ic"}])
        self.assertEqual(q[0]["MetricStat"]["Period"], 180)
        # Few requests: not unhealthy, whatever the rate.
        self.assertEqual(self.health(self.CW({"e": [5.0], "t": [10.0]}))[0], False)
        # No traffic: healthy.
        self.assertEqual(self.health(self.CW({})), (False, "0% errors, 0 requests"))

    def test_latency_bound_and_router_source(self):
        cw = self.CW({"e": [0.0], "t": [100.0], "l": [12_000_000.0]})   # ModelLatency p50 12 s in microseconds
        self.assertEqual(self.health(cw, latency_seconds=10), (True, "p50 12.0s"))
        cw = self.CW({"e": [0.0], "t": [100.0], "l": [11.0]})           # router RequestLatency in seconds
        self.assertEqual(self.health(cw, latency_seconds=10, source="router", namespace="XrOverflow/Router"), (True, "p50 11.0s"))
        q = cw.calls[0]["MetricDataQueries"]
        self.assertEqual([x["MetricStat"]["Metric"]["MetricName"] for x in q],
                         ["Errors", "Requests", "RequestLatency", "CircuitOpen", "OutlierShift", "OutlierActive"])
        self.assertEqual(q[0]["MetricStat"]["Metric"]["Dimensions"],
                         [{"Name": "Workload", "Value": "llm"}, {"Name": "Region", "Value": "us-east-1"}])
        # The routers' verdicts count even when they starve the home of requests (one probe per 30 s).
        cw = self.CW({"e": [4.0], "t": [4.0], "c": [3.0], "o": [0.0]})
        self.assertEqual(self.health(cw, source="router", namespace="XrOverflow/Router"),
                         (True, "routers opened the circuit 3x, shifted traffic 0x in 3 min"))
        cw = self.CW({"e": [0.0], "t": [2.0], "a": [57.0]})   # routers still hold the Region at their probe share
        self.assertEqual(self.health(cw, source="router", namespace="XrOverflow/Router"),
                         (True, "routers opened the circuit 0x, shifted traffic 0x, hold it at their probe share in 3 min"))

    def test_unreadable_metrics_mean_unknown(self):
        class Broken:
            def get_metric_data(self, **kw):
                raise RuntimeError("cloudwatch down")
        self.assertIsNone(self.health(Broken()))


class ColdLoserRelease(unittest.TestCase):
    """Sandbox finding: a cold fallback that lost the hunt kept scaling out (desired copies 1)
    after its MinCapacity went back to 0. It must be released again until desired drops to 0."""

    def test_cold_component_still_asking_for_copies_is_released(self):
        r = raw()
        r["workloads"][0]["endpoints"]["us-east-2"] = {"name": "llm-use2", "inference_component": "llm-use2-ic",
                                                      "min": 0}
        w = parse_config(r, {}).workloads[0]
        stalled = RegionObs(desired=2, current=1)
        state, t = None, 0.0
        for _ in range(3):
            state, acts = step(w, state, {"us-east-1": stalled, "us-east-2": RegionObs(), "us-west-2": ABSENT}, t)
            t += MIN
        self.assertEqual(state["hunting"], ["us-east-2", "us-west-2"])
        scaling_up = RegionObs(in_service=True, desired=1, current=0)
        state, acts = step(w, state, {"us-east-1": stalled, "us-east-2": scaling_up, "us-west-2": SERVING}, t)
        self.assertEqual(state["overflow"], "us-west-2")
        self.assertEqual([(a.region, a.min) for a in acts if isinstance(a, SetMinCapacity)], [("us-east-2", 0)])
        t += MIN
        state, acts = step(w, state, {"us-east-1": stalled, "us-east-2": scaling_up, "us-west-2": SERVING}, t)
        self.assertEqual([(a.region, a.min) for a in acts if isinstance(a, SetMinCapacity)], [("us-east-2", 0)])
        t += MIN
        state, acts = step(w, state, {"us-east-1": stalled, "us-east-2": RegionObs(), "us-west-2": SERVING}, t)
        self.assertEqual([a for a in acts if isinstance(a, SetMinCapacity)], [])


HEALTHY = RegionObs(desired=1, current=1)
LOST = RegionObs(in_service=True, desired=0, current=0)   # component at zero copies after a failure


class HomeQuotaAndDown(unittest.TestCase):
    def setUp(self):
        self.w = parse_config(raw(down_minutes=2), {}).workloads[0]
        self.state, self.t = None, 0.0

    def tick(self, home, **fallbacks):
        obs = {"us-east-2": ABSENT, "us-west-2": ABSENT, **{k.replace("_", "-"): v for k, v in fallbacks.items()}}
        obs["us-east-1"] = home
        self.state, acts = step(self.w, self.state, obs, self.t)
        self.t += MIN
        return acts

    def test_quota_failure_triggers_at_once(self):
        # A plain-variant home whose scale-out was refused for quota keeps desired == current.
        acts = self.tick(RegionObs(desired=1, current=1, quota_failure=True))
        self.assertEqual(self.state["phase"], HUNTING)
        self.assertEqual(kinds(acts, CreateEndpoint), ["us-east-2", "us-west-2"])

    def test_home_down_spills_everything_and_comes_back(self):
        self.tick(HEALTHY)
        for _ in range(2):  # down for less than down_minutes: wait
            self.tick(LOST)
        self.assertEqual(self.state["phase"], CLOSED)
        acts = self.tick(LOST)
        self.assertEqual(self.state["phase"], HUNTING)
        self.tick(LOST, us_east_2=CREATING, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], SPILLING)
        self.assertTrue(self.state["reason"].startswith("home down"))
        self.assertEqual(self.state["weights"], {"us-east-1": 0.0, "us-east-2": 0.0, "us-west-2": 1.0})
        for _ in range(10):  # stays at 100% while home has no capacity, cooldown or not
            self.tick(LOST, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], SPILLING)
        self.assertEqual(self.state["weights"]["us-west-2"], 1.0)
        self.tick(HEALTHY, us_west_2=SERVING)  # home back: step down to the ramp's share, then close
        self.assertEqual(self.state["weights"]["us-west-2"], 0.5)
        self.assertEqual(self.state["reason"], "home back, us-west-2 serving")
        for _ in range(15):
            if self.state["phase"] == DRAINING:
                break
            self.tick(HEALTHY, us_west_2=SERVING)
        self.assertEqual(self.state["phase"], DRAINING)

    def test_deleted_home_counts_as_down(self):
        self.tick(HEALTHY)
        gone = RegionObs(in_service=False, exists=False)
        for _ in range(3):
            self.tick(gone)
        self.assertEqual(self.state["phase"], HUNTING)

    def test_home_never_served_is_not_down(self):
        for _ in range(5):
            self.tick(RegionObs(in_service=False, creating=True, desired=1, current=0))
        self.assertEqual(self.state["phase"], CLOSED)

    def test_unobservable_home_freezes_decisions_then_counts_as_down_after_default_5_min(self):
        self.tick(HEALTHY)
        unknown = RegionObs(ok=False, in_service=False)
        for _ in range(5):  # within unobservable_minutes (default 5): no decision
            acts = self.tick(unknown)
            self.assertEqual(self.state["phase"], CLOSED)
            self.assertEqual(kinds(acts, CreateEndpoint), [])
        for _ in range(3):  # past it: a home that served and went dark is down -> hunt
            acts = self.tick(unknown)
        self.assertEqual(self.state["phase"], HUNTING)

    def test_unobservable_home_off_never_decides_but_housekeeping_runs(self):
        self.w = parse_config(raw(unobservable_minutes=0), {}).workloads[0]
        self.tick(HEALTHY)
        # A leftover managed endpoint is still collected while home is unobservable.
        acts = self.tick(RegionObs(ok=False, in_service=False), us_west_2=SERVING)
        self.assertEqual(self.state["phase"], CLOSED)
        self.assertEqual(kinds(acts, DeleteEndpoint), ["us-west-2"])
        for _ in range(10):
            acts = self.tick(RegionObs(ok=False, in_service=False))
        self.assertEqual(self.state["phase"], CLOSED)
        self.assertEqual(kinds(acts, CreateEndpoint), [])

    def test_unobservable_home_spills_when_opted_in(self):
        self.w = parse_config(raw(unobservable_minutes=3), {}).workloads[0]
        for _ in range(8):  # never served yet (for example still deploying): never "down"
            self.tick(RegionObs(ok=False, in_service=False))
        self.assertEqual(self.state["phase"], CLOSED)
        self.state, self.t = None, 0.0
        self.tick(HEALTHY)
        unknown = RegionObs(ok=False, in_service=False)
        for _ in range(3):
            self.tick(unknown)
        self.assertEqual(self.state["phase"], CLOSED)  # 2 min unobserved: still waiting
        for _ in range(3):  # 3 min unobservable, then down_minutes
            self.tick(unknown)
        self.assertEqual(self.state["phase"], HUNTING)
        self.tick(unknown, us_west_2=SERVING)
        self.assertEqual(self.state["weights"]["us-west-2"], 1.0)


class ConfigChange(unittest.TestCase):
    def test_state_from_an_older_config_is_trimmed(self):
        # Redeploying with fewer Regions: the saved state can name a Region the config dropped,
        # and obs has no entry for it (KeyError on every poll without this).
        w = parse_config(raw(), {}).workloads[0]
        old = {"phase": SPILLING, "overflow": "eu-west-1", "hunting": [], "tried": ["eu-west-1"],
               "deleting": ["eu-west-1"], "releasing": ["eu-west-1", "us-east-2"], "spill_since": 0.0,
               "ramp_idx": 1, "weights": {"eu-west-1": 0.5}}
        obs = {"us-east-1": HEALTHY, "us-east-2": ABSENT, "us-west-2": ABSENT}
        state, _ = step(w, old, obs, 60.0)
        self.assertEqual(state["phase"], CLOSED)
        self.assertIsNone(state["overflow"])
        self.assertEqual(set(state["weights"]), {"us-east-1", "us-east-2", "us-west-2"})
        self.assertNotIn("eu-west-1", state["deleting"] + state["releasing"] + state["tried"])


class SandboxRound2(unittest.TestCase):
    def test_hunt_reclaims_an_endpoint_pending_delete(self):
        # Follows from sandbox S7: the hunt stood down while the endpoint was still Creating. If the
        # home stalls again before the delete goes through, reuse that endpoint, don't wait for it.
        w = parse_config(raw(hunt_parallelism=1), {}).workloads[0]
        ice = RegionObs(desired=2, current=1, ice_failure=True)
        state, _ = step(w, None, {"us-east-1": ice, "us-east-2": ABSENT, "us-west-2": ABSENT}, 0.0)
        state, acts = step(w, state, {"us-east-1": HEALTHY, "us-east-2": CREATING, "us-west-2": ABSENT}, 60.0)
        self.assertEqual(state["deleting"], ["us-east-2"])
        state, acts = step(w, state, {"us-east-1": ice, "us-east-2": CREATING, "us-west-2": ABSENT}, 120.0)
        self.assertEqual(state["hunting"], ["us-east-2"])
        self.assertEqual(state["deleting"], [])
        self.assertEqual(kinds(acts, DeleteEndpoint), [])
        self.assertEqual(kinds(acts, CreateEndpoint), [])  # reused, not recreated
