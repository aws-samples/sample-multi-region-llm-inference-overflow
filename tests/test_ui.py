# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Read-only dashboard: the view built from state + observations, and the loopback-only HTTP server."""

import http.client
import json
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow import ui  # noqa: E402
from xr_overflow.config import parse_config  # noqa: E402
from xr_overflow.controller import RegionObs, step  # noqa: E402

CFG = parse_config({"workloads": [{
    "id": "llm", "home": "us-east-1", "allowed_regions": ["us-east-1", "us-west-2"],
    "saturation": {"per_copy_capacity": 32, "per_copy_capacity_by_type": {"ml.g7e.2xlarge": 56}},
    "blueprint": {"image": "i", "execution_role_arn": "arn:aws:iam::111122223333:role/x",
                  "instance_types": ["ml.g7.2xlarge"]},
    "endpoints": {"us-east-1": {"name": "home", "inference_component": "home-ic", "min": 1},
                  "us-west-2": {"name": "od-usw2", "on_demand": True}}}]}, {})
W = CFG.workloads[0]
HOT = {"us-east-1": RegionObs(desired=1, current=1, exists=True, concurrency=40, instance_type="ml.g7.2xlarge"),
       "us-west-2": RegionObs(in_service=False, exists=False, managed=False)}


def stored_item(now, age=30.0):
    state, _ = step(W, None, HOT, now - age)
    return {"workload_id": "llm", "state": json.dumps(state), "updated_at": now - age, "version": 7}


class Views(unittest.TestCase):
    def test_view_from_stored_state_and_live_observation(self):
        now = 1_000_000.0
        item = stored_item(now)
        before = item["state"]
        v = ui.workload_view(W, item, HOT, now)
        self.assertEqual(v["stored"]["phase"], "HUNTING")
        self.assertEqual(v["stored"]["version"], 7)
        self.assertFalse(v["stale"])
        self.assertEqual(v["age_seconds"], 30.0)
        self.assertEqual(item["state"], before)  # the dry step never touches the stored state
        home = next(r for r in v["regions"] if r["region"] == "us-east-1")
        self.assertEqual((home["role"], home["status"], home["capacity"]), ("home", "serving", 32.0))
        od = next(r for r in v["regions"] if r["region"] == "us-west-2")
        self.assertEqual((od["role"], od["status"]), ("on-demand", "not created"))
        missing_home = ui.region_view(W, "us-east-1", RegionObs(in_service=False, exists=False), {})
        self.assertEqual(missing_home["status"], "not found")
        self.assertEqual(v["saturation"]["by_type"], {"ml.g7e.2xlarge": 56.0})

    def test_ownership_flag_only_for_on_demand_endpoints(self):
        """A home or standby is created by its owner and never carries the controller's mark; only an on-demand
        endpoint under the configured name without the mark is flagged (round 22: a HyperPod standby the
        controller had just scaled read "not managed by the controller")."""
        standby = ui.region_view(W, "us-east-1", RegionObs(desired=1, current=1, exists=True, managed=False), {})
        self.assertEqual(standby["flags"], [])
        foreign = ui.region_view(W, "us-west-2", RegionObs(desired=1, current=1, exists=True, managed=False), {})
        self.assertEqual(foreign["flags"], ["not created by the controller: left alone"])
        own = ui.region_view(W, "us-west-2", RegionObs(desired=1, current=1, exists=True, managed=True), {})
        self.assertEqual(own["flags"], [])

    def test_caller_networks_view(self):
        raw = {"workloads": [{"id": "llm", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1"],
                              "endpoints": {"eu-central-1": {"name": "h", "min": 1},
                                            "eu-north-1": {"name": "f", "inference_component": "f-ic", "min": 0}}}],
               "caller_networks": [{"id": "eks", "region": "eu-central-1", "mode": "private", "cidrs": ["10.40.0.0/16"],
                                    "transit_gateways": {"eu-north-1": "tgw-0123456789abcdef0"}},
                                   {"id": "batch", "region": "eu-central-1", "mode": "nat", "cidrs": ["10.41.0.0/16"]}]}
        private, nat = ui.caller_networks_view(parse_config(raw, {}))
        self.assertEqual(private["regions"], [{"region": "eu-north-1", "transit_gateway": "tgw-0123456789abcdef0",
                                               "endpoint_vpc_cidr": "10.255.0.0/24"}])
        self.assertEqual(private["stacks"], ["XrOverflowNet-eks-eu-north-1"])
        self.assertEqual((nat["mode"], nat["stacks"]), ("nat", ["XrOverflowEgress-batch"]))

    def test_stale_and_missing_state(self):
        now = 1_000_000.0
        self.assertTrue(ui.workload_view(W, stored_item(now, age=900), HOT, now)["stale"])
        v = ui.workload_view(W, None, HOT, now)
        self.assertIsNone(v["stored"])
        self.assertTrue(v["stale"])
        self.assertTrue(v["now"]["actions"])  # the controller would start a hunt

    def test_decisions_from_controller_log_lines(self):
        events = [
            {"timestamp": 2000, "message": "[INFO] 2026-11-15T16:47:43Z abc workload=llm region=us-west-2 "
                                           "SetInstanceCount(region='us-west-2', count=2, reason='demand')"},
            {"timestamp": 3000, "message": "[ERROR] x workload=llm region=us-west-2 action failed: "
                                           "SetInstanceCount(region='us-west-2', count=3, reason='demand') Trace"},
            {"timestamp": 1000, "message": "workload=llm skipped: another controller wrote it first"},
            {"timestamp": 4000, "message": "[INFO] x workload=llm region=eu-west-1 "
                                           "ScaleInstanceGroup(cluster='xr-hp', group='gpu', count=1) from 0"},
            {"timestamp": 5000, "message": "[INFO] x workload=llm region=eu-west-1 "
                                           "SpotFallback(spot=1->0, on_demand=1->2, reason='1 Spot copy pending for 4 min')"},
        ]
        d = ui.parse_decisions(events)
        self.assertEqual([x["t"] for x in d], [5.0, 4.0, 3.0, 2.0])
        self.assertTrue(d[0]["text"].startswith("SpotFallback(spot=1->0"))
        d = d[1:]
        self.assertEqual(d[0]["text"], "ScaleInstanceGroup(cluster='xr-hp', group='gpu', count=1)")
        self.assertTrue(d[1]["failed"])
        self.assertTrue(d[2]["text"].startswith("SetInstanceCount("))

    def test_one_failing_workload_does_not_hide_the_rest(self):
        class Reader:
            def item(self, wid):
                raise RuntimeError("AccessDenied")

            def observe(self, w, now):
                return HOT

            def decisions(self):
                return [], "controller log group not found (pass --log-group)"

        snap = ui.build_snapshot(CFG, Reader(), now=1_000_000.0)
        self.assertEqual(snap["workloads"], [])
        self.assertTrue(any("AccessDenied" in e for e in snap["errors"]))
        self.assertTrue(any("log group" in e for e in snap["errors"]))


class EarlierDecisions(unittest.TestCase):
    """'Load earlier': newest page older than a cursor, searching back in growing windows."""

    @staticmethod
    def fetch_from(times):
        calls = []

        def fetch(start, end):
            calls.append((start, end))
            return [{"timestamp": int(t * 1000), "message": f"workload=llm region=r SetInstanceCount(n={i})"}
                    for i, t in enumerate(times) if start <= t < end]
        return fetch, calls

    def test_pages_newest_first_without_gaps_or_repeats(self):
        now = 2_000_000_000.0
        times = [now - 60 * i for i in range(1, 130)]  # one decision a minute, 129 of them
        fetch, _ = self.fetch_from(times)
        seen, before = [], now
        for _ in range(4):
            page = ui.earlier_decisions(fetch, before, limit=50, now=now)
            seen += [d["t"] for d in page["decisions"]]
            if not page["decisions"]:
                break
            before = page["next_before"]
        self.assertEqual(sorted(seen, reverse=True), seen)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), set(times))

    def test_quiet_period_widens_the_search_then_stops_at_retention(self):
        now = 2_000_000_000.0
        fetch, calls = self.fetch_from([now - 3 * 86400])  # one decision 3 days ago
        page = ui.earlier_decisions(fetch, now, limit=50, now=now)
        self.assertEqual(len(page["decisions"]), 1)
        self.assertEqual(len(calls), 5)                        # 2 h, 6 h, 24 h, 72 h, 7 days
        self.assertEqual(page["next_before"], now - 7 * 86400)
        self.assertTrue(page["more"])
        page = ui.earlier_decisions(fetch, now - 28 * 86400, limit=50, now=now)
        self.assertFalse(page["more"])                         # past the 30-day log retention

    def test_before_parameter_validation(self):
        self.assertEqual(ui._before_param("before=1794816163.7"), 1794816163.7)
        for q in ("", "before=", "before=abc", "before=12", "before=1e20", "x=1"):
            self.assertIsNone(ui._before_param(q), q)


class Metrics(unittest.TestCase):
    """build_metrics: which queries go to which Region, and how answers are mapped back."""

    class Reader:
        metrics_region = "us-east-1"

        def __init__(self):
            self.calls = []

        def get_metric_data(self, region, queries, hours):
            self.calls.append((region, [q["MetricStat"]["Metric"]["Namespace"] for q in queries],
                               {q["MetricStat"]["Period"] for q in queries}))
            out = {}
            for q in queries:
                m = q["MetricStat"]["Metric"]
                if m["Namespace"] == "AWS/SageMaker":
                    out[q["Id"]] = [[1.0, 2_500_000.0]]  # 2.5 s in microseconds
                elif m["MetricName"] == "demand":
                    out[q["Id"]] = [[1.0, 40.0]]
                elif m["MetricName"] == "running_units":
                    out[q["Id"]] = [[1.0, 2.0]]
            return out

    def test_queries_and_mapping(self):
        r = self.Reader()
        m = ui.build_metrics(CFG, r, 24, router_region="eu-west-1")
        self.assertEqual((m["hours"], m["period"]), (24, 300))
        by_region = {}
        for region, namespaces, _ in r.calls:
            by_region.setdefault(region, set()).update(namespaces)
        self.assertEqual(by_region["us-east-1"], {"XrOverflow", "AWS/SageMaker"})  # controller + home ModelLatency
        self.assertEqual(by_region["eu-west-1"], {"XrOverflow/Router"})           # where routers publish
        self.assertEqual(by_region["us-west-2"], {"AWS/SageMaker"})               # ModelLatency in its own Region
        self.assertEqual({p for c in r.calls for p in c[2]}, {300})
        wl = m["workloads"]["llm"]
        self.assertEqual(wl["series"]["demand"], [[1.0, 40.0]])
        self.assertEqual(wl["regions"]["us-west-2"]["running_units"], [[1.0, 2.0]])
        self.assertEqual(wl["regions"]["us-east-1"]["model_latency_p90"], [[1.0, 2.5]])  # seconds
        self.assertFalse(m["router_metrics"])

    def test_eks_regions_get_the_vllm_queue_instead_of_model_latency(self):
        """kind = "eks": no ModelLatency query; two Metrics Insights queries (running, waiting) summed over pods."""
        cfg = parse_config({"workloads": [{"id": "llm", "home": "eu-west-1", "allowed_regions": ["eu-west-1", "eu-north-1"], "endpoints": {
            "eu-west-1": {"kind": "eks", "cluster": "ai-euw1", "namespace": "llm", "deployment": "vllm",
                          "url": "https://h/v1/chat/completions", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "hp-eun1", "namespace": "llm", "deployment": "vllm-hp",
                           "url": "https://runtime.sagemaker.eu-north-1.amazonaws.com/endpoints/x/invocations",
                           "auth": "sigv4:sagemaker", "hyperpod": True, "min": 0}}}]}, {})
        r = self.Reader()
        r.insights_calls = []

        def insights(region, expression, hours, period):
            r.insights_calls.append((region, expression, period))
            return [[1.0, 6.0]] if "running" in expression else [[1.0, 3.0]]
        r.insights = insights
        m = ui.build_metrics(cfg, r, 3)
        self.assertFalse(any("AWS/SageMaker" in ns for _, ns, _ in r.calls))
        self.assertEqual(len(r.insights_calls), 4)
        regions = {reg for reg, _, _ in r.insights_calls}
        self.assertEqual(regions, {"eu-west-1", "eu-north-1"})
        expr = next(e for reg, e, _ in r.insights_calls if reg == "eu-north-1" and "waiting" in e)
        self.assertIn("SUM(\"vllm:num_requests_waiting\")", expr)
        self.assertIn("ClusterName = 'hp-eun1' AND Namespace = 'llm'", expr)
        self.assertEqual(m["workloads"]["llm"]["regions"]["eu-north-1"]["queue_running"], [[1.0, 6.0]])
        self.assertEqual(m["workloads"]["llm"]["regions"]["eu-north-1"]["queue_waiting"], [[1.0, 3.0]])
        self.assertNotIn("model_latency_p90", m["workloads"]["llm"]["regions"]["eu-north-1"])

    def test_one_region_failing_is_reported_not_fatal(self):
        r = self.Reader()
        real = r.get_metric_data

        def flaky(region, queries, hours):
            if region == "us-west-2":
                raise RuntimeError("AccessDenied")
            return real(region, queries, hours)
        r.get_metric_data = flaky
        m = ui.build_metrics(CFG, r, 3)
        self.assertTrue(any("us-west-2" in e for e in m["errors"]))
        self.assertEqual(m["workloads"]["llm"]["series"]["demand"], [[1.0, 40.0]])

    def test_hours_parameter_and_cache(self):
        self.assertEqual([ui._hours_param(q) for q in ("", "hours=24", "hours=168", "hours=5", "hours=x")],
                         [3, 24, 168, None, None])
        calls = []
        c = ui.MetricsCache(lambda h: calls.append(h) or {"hours": h}, ttl=60)
        c.get(3), c.get(3), c.get(24)
        self.assertEqual(calls, [3, 24])


class HostedApi(unittest.TestCase):
    """lambda_handler: API Gateway has verified the token; the group decides."""

    def setUp(self):
        import os
        self.env = dict(os.environ)
        os.environ.update(XR_REQUIRED_GROUP="xr-overflow-operators", XR_TABLE="t", AWS_REGION="us-east-1")
        ui._LAMBDA_CACHE = ui.SnapshotCache(lambda: {"workloads": [], "errors": []}, ttl=60)

    def tearDown(self):
        import os
        os.environ.clear()
        os.environ.update(self.env)
        ui._LAMBDA_CACHE = None

    @staticmethod
    def event(groups=None, method="GET"):
        claims = {"sub": "u", "username": "u"}
        if groups is not None:
            claims["cognito:groups"] = groups
        return {"requestContext": {"http": {"method": method}, "authorizer": {"jwt": {"claims": claims}}}}

    def test_operators_get_the_snapshot(self):
        for groups in ("[xr-overflow-operators]", "[admins xr-overflow-operators]", ["xr-overflow-operators"]):
            r = ui.lambda_handler(self.event(groups))
            self.assertEqual(r["statusCode"], 200, groups)
            self.assertIn("workloads", json.loads(r["body"]))
            self.assertEqual(r["headers"]["Cache-Control"], "no-store")

    def test_everyone_else_is_refused(self):
        for event in (self.event(None), self.event("[admins]"), self.event("[xr-overflow-operators-x]"),
                      {"requestContext": {}}, {}):
            self.assertEqual(ui.lambda_handler(event)["statusCode"], 403)

    def test_no_group_configured_refuses_all(self):
        import os
        os.environ["XR_REQUIRED_GROUP"] = ""
        self.assertEqual(ui.lambda_handler(self.event("[xr-overflow-operators]"))["statusCode"], 403)

    def test_only_reads(self):
        self.assertEqual(ui.lambda_handler(self.event("[xr-overflow-operators]", "POST"))["statusCode"], 405)

    def test_earlier_decisions_route(self):
        class Reader:
            def earlier(self, before):
                return {"decisions": [{"t": before - 5}], "next_before": before - 5, "more": True}
        ui._LAMBDA_READER = Reader()
        e = self.event("[xr-overflow-operators]")
        e["requestContext"]["http"]["path"] = "/api/decisions"
        e["rawQueryString"] = "before=1794816163"
        r = ui.lambda_handler(e)
        self.assertEqual(r["statusCode"], 200)
        self.assertEqual(json.loads(r["body"])["next_before"], 1794816158)
        e["rawQueryString"] = "before=nope"
        self.assertEqual(ui.lambda_handler(e)["statusCode"], 400)
        e["rawQueryString"] = "before=1794816163"
        e["requestContext"]["authorizer"]["jwt"]["claims"]["cognito:groups"] = "[admins]"
        self.assertEqual(ui.lambda_handler(e)["statusCode"], 403)  # the group check comes first


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calls = 0

        def compute():
            cls.calls += 1
            return {"generated_at": time.time(), "workloads": [], "errors": [], "decisions": [], "metrics": {}}
        cls.server = ui.serve(ui.SnapshotCache(compute, ttl=60), port=0,
                              earlier_fn=lambda before: {"decisions": [], "next_before": before - 3600, "more": True})
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_page_and_api_with_security_headers(self):
        r, body = self.request("GET", "/")
        self.assertEqual(r.status, 200)
        self.assertIn(b"read-only", body)
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))
        r, body = self.request("GET", "/api/snapshot")
        self.assertEqual(r.status, 200)
        self.assertIn("workloads", json.loads(body))
        self.assertEqual(self.request("GET", "/app.js")[0].status, 200)

    def test_snapshot_is_cached(self):
        self.request("GET", "/api/snapshot")
        n = self.calls
        self.request("GET", "/api/snapshot")
        self.assertEqual(self.calls, n)

    def test_foreign_host_header_is_refused(self):  # DNS rebinding
        self.assertEqual(self.request("GET", "/api/snapshot", host="evil.example:%d" % self.port)[0].status, 403)
        self.assertEqual(self.request("GET", "/", host="localhost:%d" % self.port)[0].status, 200)

    def test_metrics_endpoint(self):
        r, body = self.request("GET", "/api/metrics?hours=24")
        self.assertEqual((r.status, json.loads(body)["hours"]), (200, 24))
        self.assertEqual(self.request("GET", "/api/metrics?hours=7")[0].status, 400)

    def test_earlier_decisions_endpoint(self):
        r, body = self.request("GET", "/api/decisions?before=1794816163")
        self.assertEqual((r.status, json.loads(body)["next_before"]), (200, 1794812563))
        self.assertEqual(self.request("GET", "/api/decisions?before=x")[0].status, 400)
        self.assertEqual(self.request("GET", "/api/decisions")[0].status, 400)

    def test_local_mode_has_no_sign_in(self):
        r, body = self.request("GET", "/ui-config.json")
        self.assertEqual((r.status, json.loads(body)), (200, {"auth": None}))

    def test_configuration_view(self):
        v = ui.workload_view(W, None, HOT, 1_000_000.0)["config"]
        self.assertEqual(v["fallback_order"], ["us-west-2"])
        od = next(e for e in v["endpoints"] if e["region"] == "us-west-2")
        self.assertEqual((od["fallback_rank"], od["instance_types"], od["types_from"]), (1, ["ml.g7.2xlarge"], "blueprint"))
        self.assertEqual(v["blueprint"]["environment_keys"], [])  # names only, never values
        self.assertIn("max_overflow_regions", [x["key"] for x in v["settings"]])

    def test_existing_endpoints_show_their_deployed_instance_types(self):
        v = ui.workload_view(W, None, HOT, 1_000_000.0,
                             deployed={"us-east-1": ["ml.g7.2xlarge", "ml.g7e.2xlarge"], "us-west-2": ["ml.g6e.xlarge"]})
        home = next(e for e in v["config"]["endpoints"] if e["region"] == "us-east-1")
        self.assertEqual((home["instance_types"], home["types_from"], home["instance_pool"]),
                         (["ml.g7.2xlarge", "ml.g7e.2xlarge"], "deployed endpoint config", True))
        od = next(e for e in v["config"]["endpoints"] if e["region"] == "us-west-2")
        self.assertEqual((od["instance_types"], od["types_from"], od["deployed_types"]),
                         (["ml.g7.2xlarge"], "blueprint", ["ml.g6e.xlarge"]))  # config wins; running one is noted

    def test_nothing_but_reads(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self.request(method, "/api/snapshot")[0].status, 405)
        self.assertEqual(self.request("GET", "/../config.toml")[0].status, 404)
        self.assertEqual(self.request("GET", "/ui.py")[0].status, 404)


if __name__ == "__main__":
    unittest.main()
