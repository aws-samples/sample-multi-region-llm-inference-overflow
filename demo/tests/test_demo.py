# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import contextlib
import io
import os
import random
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo")]

from config_gen import render_config
from constants import STACK_ID, TABLE, TAG, WORKLOAD_ID
from layout import Slot, names, plan_layout
from load import Step, run_load, schedule, summarize
from profiles import GPU, PROFILES
from teardown import controller_endpoints, delete_endpoint, leftover_models_and_configs
from xr_overflow.config import load_config


class Layout(unittest.TestCase):
    def test_default_is_home_plus_on_demand(self):
        self.assertEqual(plan_layout("us-east-1", ["on-demand"]),
                         [Slot("us-east-1", "home"), Slot("us-west-2", "on-demand")])

    def test_all_three_kinds_get_distinct_regions_in_order(self):
        slots = plan_layout("us-east-1", ["on-demand", "cold", "warm"])
        self.assertEqual([s.kind for s in slots], ["home", "warm", "cold", "on-demand"])
        self.assertEqual(len({s.region for s in slots}), 4)

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            plan_layout("us-east-1", ["hot"])

    def test_too_few_regions_is_rejected(self):
        with self.assertRaises(ValueError):
            plan_layout("us-east-1", ["cold", "warm"], regions=["us-west-2"])

    def test_names_are_short_and_regional(self):
        n = names("us-west-2")
        self.assertEqual(n["endpoint"], "xr-demo-us-west-2")
        self.assertLessEqual(len(n["endpoint"]), 54)
        self.assertEqual(n["ic"], "xr-demo-us-west-2-ic")


class Profiles(unittest.TestCase):
    def test_both_profiles_are_complete(self):
        for p in PROFILES.values():
            self.assertIn("{region}", p.image)
            self.assertTrue(p.instance_types)
            self.assertGreater(p.per_copy_capacity, 0)
            self.assertGreater(p.request_seconds, 0)
            self.assertTrue(p.body)

    def test_gpu_profile_uses_the_instance_pool(self):
        self.assertEqual(PROFILES["gpu"].instance_types, ("ml.g6.2xlarge", "ml.g6e.2xlarge", "ml.g7.2xlarge"))

    def test_constants(self):
        self.assertEqual((WORKLOAD_ID, TABLE), ("xr-demo", "xr-overflow-demo-routing-state"))
        self.assertEqual(STACK_ID, "XrOverflow-demo-controller")
        self.assertEqual(TAG, ("xr:demo", "true"))


ROLE = "arn:aws:iam::111122223333:role/xr-demo-sagemaker"


def _load(text):
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
        f.write(text)
    try:
        return load_config(f.name, env={})
    finally:
        os.unlink(f.name)


class ConfigGen(unittest.TestCase):
    def test_default_layout_loads(self):
        cfg = _load(render_config(plan_layout("us-east-1", ["on-demand"]), GPU, ROLE))
        w = cfg.workloads[0]
        self.assertEqual((w.id, w.home, w.fallbacks), ("xr-demo", "us-east-1", ["us-west-2"]))
        self.assertTrue(w.endpoints["us-west-2"].on_demand)
        self.assertEqual(w.blueprint.instance_types, GPU.instance_types)
        self.assertEqual(w.saturation.per_copy_capacity, GPU.per_copy_capacity)
        self.assertEqual(cfg.max_total_instances, 3)

    def test_all_kinds_load_in_preference_order(self):
        cfg = _load(render_config(plan_layout("us-east-1", ["on-demand", "cold", "warm"]), GPU, ROLE))
        w = cfg.workloads[0]
        self.assertEqual(w.fallbacks, ["us-west-2", "us-east-2", "us-west-1"])
        self.assertEqual(w.endpoints["us-east-2"].min, 0)       # cold
        self.assertEqual(w.endpoints["us-west-2"].min, 1)       # warm

    def test_home_is_an_inference_component(self):
        cfg = _load(render_config(plan_layout("us-east-1", ["on-demand"]), GPU, ROLE))
        self.assertEqual(cfg.workloads[0].endpoints["us-east-1"].inference_component, "xr-demo-us-east-1-ic")


class ConfigGenCpu(unittest.TestCase):
    def test_cpu_profile_renders_and_loads(self):
        from profiles import CPU
        cfg = _load(render_config(plan_layout("us-east-1", ["on-demand"]), CPU, ROLE))
        b = cfg.workloads[0].blueprint
        self.assertIsNone(b.inference_ami_version)
        self.assertEqual(tuple(b.instance_types), ("ml.m5.2xlarge",))
        self.assertEqual(b.environment, CPU.environment)
        self.assertEqual(b.execution_role_arn, ROLE)


class Load(unittest.TestCase):
    def test_schedule_ramps_in_steps_to_a_peak_two_copies_can_serve(self):
        s = schedule(2.0)
        self.assertEqual([x.name for x in s], ["baseline", "ramp-0.5x", "ramp-0.8x", "ramp-1.2x", "overload", "recover"])
        self.assertEqual([x.rps for x in s], [0.5, 1.0, 1.6, 2.4, 3.0, 0.5])
        self.assertEqual([x.max_seconds for x in s], [180, 180, 180, 120, 1200, 1800])

    def test_peak_fits_home_plus_one_overflow(self):
        # default layout: home plus one on-demand Region whose blueprint allows one instance
        import tomllib
        from profiles import CPU
        cfg = tomllib.loads(render_config(plan_layout("us-east-1", ["on-demand"]), CPU, ROLE))
        w = cfg["workloads"][0]
        copies = 1 + w["blueprint"]["max_instances"]
        self.assertLessEqual(max(x.rps for x in schedule(1.0)), copies * 0.8)  # headroom: no copy saturated

    def test_recover_is_the_lightest_step(self):
        s = schedule(1.0)
        self.assertEqual(s[-1].rps, min(x.rps for x in s))

    def test_summary(self):
        recs = [{"ok": True, "region": "us-east-1", "latency": 1.0},
                {"ok": True, "region": "us-west-2", "latency": 3.0},
                {"ok": True, "region": "us-east-1", "latency": 2.0},
                {"ok": False, "error": "ModelError", "latency": 0.1}]
        s = summarize(recs)
        self.assertEqual((s["done"], s["ok"], s["errors"]), (4, 3, 1))
        self.assertEqual(s["p50"], 2.0)
        self.assertAlmostEqual(s["share"]["us-east-1"], 2 / 3)

    def test_empty_summary(self):
        self.assertEqual(summarize([])["done"], 0)


class FakeError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class RunLoad(unittest.TestCase):
    def _run(self, steps, until):
        calls = {"n": 0}
        lock = threading.Lock()

        def send():
            with lock:
                calls["n"] += 1
                n = calls["n"]
            if n % 5 == 0:
                raise FakeError("ThrottlingException")
            return ("us-east-1", "weights", False)

        windows = []
        recs = run_load(send, steps, windows.append, until, rng=random.Random(1),
                        window_seconds=0.1, check_seconds=0.05)
        return recs, windows

    def test_steps_in_order_failures_and_final_flush(self):
        steps = [Step("a", 200, 0.25), Step("b", 200, 0.25), Step("c", 200, 0.25)]
        recs, windows = self._run(steps, lambda step, elapsed: step.name == "b" and elapsed >= 0.08)
        order = [r["step"] for r in sorted(recs, key=lambda r: r["t"])]
        firsts = list(dict.fromkeys(order))
        self.assertEqual(firsts, ["a", "b", "c"])
        counts = {n: order.count(n) for n in firsts}
        self.assertLess(counts["b"], counts["a"] * 0.8)
        failed = [r for r in recs if not r["ok"]]
        self.assertTrue(failed)
        self.assertTrue(all(r["error"] == "ThrottlingException" for r in failed))
        self.assertGreaterEqual(len(windows), 1)
        self.assertEqual(sum(w["done"] for w in windows), len(recs))

    def test_every_window_is_labelled_with_the_step_being_sent(self):
        steps = [Step("a", 200, 0.3), Step("b", 200, 0.3)]
        _, windows = self._run(steps, lambda step, elapsed: False)
        labels = [w["step"] for w in windows]
        self.assertTrue(labels)
        self.assertNotIn("", labels)
        self.assertEqual(list(dict.fromkeys(labels)), ["a", "b"])

    def test_non_positive_rps_is_rejected(self):
        with self.assertRaises(ValueError):
            run_load(lambda: ("r", "w", False), [Step("x", 0, 1)], lambda w: None, lambda s, e: False)


class NotFound(Exception):
    def __init__(self, what):
        super().__init__(f"Could not find {what}.")
        self.response = {"Error": {"Code": "ValidationException"}}


class FakeSM:
    """endpoints: name -> (status, tags). A Creating endpoint stays Creating for `creating_polls` describes."""

    def __init__(self, endpoints, models=None, configs=None, creating_polls=1, pages=1, model_names=None):
        self.eps = dict(endpoints)
        self.models, self.configs = dict(models or {}), dict(configs or {})  # name -> tags
        self.deleted, self.creating_polls, self.pages = [], creating_polls, pages
        self.model_names = model_names  # config name -> model names (default f"{cfg}-model")
        self.describes = {}

    def get_paginator(self, op):
        eps, models, configs = self.eps, self.models, self.configs

        class P:
            def paginate(self, **_):
                if op == "list_models":
                    yield {"Models": [{"ModelName": n, "ModelArn": f"arn:{n}"} for n in models]}
                elif op == "list_endpoint_configs":
                    yield {"EndpointConfigs": [{"EndpointConfigName": n, "EndpointConfigArn": f"arn:{n}"} for n in configs]}
                else:
                    yield {"Endpoints": [{"EndpointName": n, "EndpointArn": f"arn:{n}", "EndpointStatus": eps[n][0]}
                                         for n in eps]}
        return P()

    def list_tags(self, ResourceArn, NextToken=None):
        name = ResourceArn[4:]
        tags = (self.eps[name][1] if name in self.eps else self.models.get(name) or self.configs.get(name) or {})
        items = [{"Key": k, "Value": v} for k, v in tags.items()]
        if self.pages == 1:
            return {"Tags": items}
        start = int(NextToken or 0)
        step = max(1, -(-len(items) // self.pages))
        nxt = start + step
        out = {"Tags": items[start:nxt]}
        if nxt < len(items):
            out["NextToken"] = str(nxt)
        return out

    def describe_endpoint(self, EndpointName):
        if EndpointName not in self.eps:
            raise NotFound(f"endpoint {EndpointName}")
        n = self.describes[EndpointName] = self.describes.get(EndpointName, 0) + 1
        status, tags = self.eps[EndpointName]
        if status == "Creating" and n > self.creating_polls:
            status = "InService"
            self.eps[EndpointName] = (status, tags)
        return {"EndpointStatus": status, "EndpointConfigName": f"{EndpointName}-cfg", "EndpointArn": f"arn:{EndpointName}"}

    def describe_endpoint_config(self, EndpointConfigName):
        models = (self.model_names or {}).get(EndpointConfigName, [f"{EndpointConfigName}-model"])
        return {"EndpointConfigArn": f"arn:{EndpointConfigName}",
                "ProductionVariants": [{"ModelName": m} for m in models] + [{"VariantName": "no-model"}]}

    def describe_model(self, ModelName):
        return {"ModelArn": f"arn:{ModelName}"}

    def delete_endpoint(self, EndpointName):
        self.deleted.append(("endpoint", EndpointName))
        self.eps.pop(EndpointName, None)

    def delete_endpoint_config(self, EndpointConfigName):
        self.deleted.append(("config", EndpointConfigName))
        self.configs.pop(EndpointConfigName, None)

    def delete_model(self, ModelName):
        self.deleted.append(("model", ModelName))
        self.models.pop(ModelName, None)


OWNED = {"xr:managed-by": "xr-overflow", "xr:workload": "xr-demo"}
OTHER = {"xr:managed-by": "xr-overflow", "xr:workload": "prod"}


class Teardown(unittest.TestCase):
    def test_only_demo_endpoints_created_by_the_controller(self):
        sm = FakeSM({"a": ("InService", OWNED), "b": ("InService", {"xr:managed-by": "xr-overflow", "xr:workload": "prod"}),
                     "c": ("InService", {})})
        self.assertEqual(controller_endpoints(sm), ["a"])

    def test_delete_waits_for_creating_then_removes_all_three(self):
        sm = FakeSM({"a": ("Creating", OWNED)}, models={"a-cfg-model": OWNED}, configs={"a-cfg": OWNED})
        delete_endpoint(sm, "a", wait=lambda s: None)
        self.assertEqual(sm.deleted, [("endpoint", "a"), ("config", "a-cfg"), ("model", "a-cfg-model")])

    def test_delete_refuses_an_untagged_endpoint(self):
        sm = FakeSM({"c": ("InService", {})})
        with self.assertRaises(PermissionError):
            delete_endpoint(sm, "c", wait=lambda s: None)
        self.assertEqual(sm.deleted, [])

    def test_leftover_models_and_configs_only_tagged_demo_names(self):
        other = {"xr:managed-by": "xr-overflow", "xr:workload": "prod"}
        sm = FakeSM({}, models={"xr-demo-m1": OWNED, "xr-demo-m2": other, "xr-demo-m3": {}},
                    configs={"xr-demo-c1": OWNED, "xr-demo-c2": {}, "xr-demo-c3": other})
        self.assertEqual(leftover_models_and_configs(sm), (["xr-demo-m1"], ["xr-demo-c1"]))

    def test_untagged_model_is_not_deleted(self):
        sm = FakeSM({"a": ("InService", OWNED)}, models={"a-cfg-model": {}}, configs={"a-cfg": OWNED})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            delete_endpoint(sm, "a", wait=lambda s: None)
        self.assertEqual(sm.deleted, [("endpoint", "a"), ("config", "a-cfg")])
        self.assertIn("a-cfg-model", err.getvalue())

    def test_config_of_another_workload_is_not_deleted(self):
        sm = FakeSM({"a": ("InService", OWNED)}, models={"a-cfg-model": OWNED}, configs={"a-cfg": OTHER})
        with contextlib.redirect_stderr(io.StringIO()):
            delete_endpoint(sm, "a", wait=lambda s: None)
        self.assertEqual(sm.deleted, [("endpoint", "a"), ("model", "a-cfg-model")])

    def test_endpoint_already_gone_is_quiet(self):
        sm = FakeSM({})
        delete_endpoint(sm, "a", wait=lambda s: None)
        self.assertEqual(sm.deleted, [])

    def test_waits_once_per_creating_poll(self):
        sm = FakeSM({"a": ("Creating", OWNED)}, models={"a-cfg-model": OWNED}, configs={"a-cfg": OWNED}, creating_polls=3)
        waits = []
        delete_endpoint(sm, "a", wait=waits.append)
        self.assertEqual(len(waits), 3)
        self.assertEqual(sm.deleted[0], ("endpoint", "a"))

    def test_stuck_updating_times_out(self):
        sm = FakeSM({"a": ("Updating", OWNED)})
        now = [0.0]

        def wait(s):
            now[0] += s
        with self.assertRaises(TimeoutError) as cm:
            delete_endpoint(sm, "a", wait=wait, timeout_seconds=40, clock=lambda: now[0])
        self.assertIn("a", str(cm.exception))
        self.assertIn("Updating", str(cm.exception))
        self.assertEqual(sm.deleted, [])

    def test_tags_split_across_pages_are_found(self):
        sm = FakeSM({"a": ("InService", OWNED)}, pages=2)
        self.assertEqual(controller_endpoints(sm), ["a"])


from unittest import mock

import demo as demo_cli  # demo/demo.py
from demo import build_parser, cdk_commands


class Cli(unittest.TestCase):
    def test_defaults(self):
        a = build_parser().parse_args(["up"])
        self.assertEqual((a.home_region, a.fallbacks, a.gpu, a.dashboard), ("us-east-1", "on-demand", False, False))

    def test_cdk_commands(self):
        a = build_parser().parse_args(["up", "--fallbacks", "on-demand,cold", "--gpu", "--dashboard"])
        c = cdk_commands(a, plan_layout(a.home_region, a.fallbacks.split(",")), "111122223333")
        for cmd in sum(c.values(), []):
            self.assertEqual(cmd[:len(demo_cli.CDK)], demo_cli.CDK)
        demo = c["demo_deploy"][0]
        self.assertIn("--app", demo)
        self.assertIn("app.py", " ".join(demo))
        self.assertIn("demo_profile=gpu", " ".join(demo))
        self.assertIn('[["us-east-1", "home"], ["us-west-2", "cold"], ["us-east-2", "on-demand"]]', " ".join(demo))
        ctl = " ".join(c["controller_deploy"][0])
        for part in ("stack_id=XrOverflow-demo-controller", "table_name=xr-overflow-demo-routing-state", "table_removal=destroy",
                     "dry_run=false", "dashboard=true", "config=config.demo.toml",
                     "dashboard_domain_prefix=xr-overflow-demo-111122223333"):
            self.assertIn(part, ctl)
        self.assertNotIn("skip_validation", ctl)

    def test_no_dashboard_no_domain_prefix(self):
        a = build_parser().parse_args(["up"])
        ctl = " ".join(cdk_commands(a, plan_layout(a.home_region, ["on-demand"]), "111122223333")["controller_deploy"][0])
        self.assertNotIn("dashboard", ctl)

    def test_apps_use_this_interpreter_quoted(self):
        a = build_parser().parse_args(["up"])
        c = cdk_commands(a, plan_layout(a.home_region, ["on-demand"]), "111122223333")
        app = f"{shlex.quote(sys.executable)} app.py"
        for key in ("controller_deploy", "demo_deploy"):
            cmd = c[key][0]
            self.assertEqual(cmd[cmd.index("--app") + 1], app)

    def test_cwds(self):
        self.assertEqual(demo_cli.DEMO, ROOT / "demo")
        self.assertEqual(demo_cli.INFRA, ROOT / "infra")

    def test_profile_flag(self):
        a = build_parser().parse_args(["up", "--profile", "p"])
        c = cdk_commands(a, plan_layout(a.home_region, ["on-demand"]), "111122223333")
        self.assertEqual(c["controller_deploy"][0][len(demo_cli.CDK):][:2], ["--profile", "p"])

    def test_cdk_override(self):
        with mock.patch.dict(os.environ, {"XR_DEMO_CDK": "my cdk 'a b'"}):
            self.assertEqual(demo_cli.cdk_command(), ["my", "cdk", "a b"])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XR_DEMO_CDK", None)
            self.assertEqual(demo_cli.cdk_command(), ["npx", "-y", "aws-cdk@2.1153.0"])

    def test_main_dispatch(self):
        for cmd in ("run", "status", "down"):
            with mock.patch.dict(demo_cli.COMMANDS, {cmd: mock.Mock(return_value=0)}) as _:
                self.assertEqual(demo_cli.main([cmd]), 0)
                demo_cli.COMMANDS[cmd].assert_called_once()


from botocore.exceptions import ClientError


def _ce(code, msg, op="Op"):
    return ClientError({"Error": {"Code": code, "Message": msg}}, op)


class FakeWaiter:
    def __init__(self, cf):
        self.cf = cf

    def wait(self, StackName):
        if self.cf.wait_error:
            from botocore.exceptions import WaiterError
            raise WaiterError("StackDeleteComplete", "failed", {})
        self.cf.log.append(("wait", self.cf.region, StackName))


class FakeCF:
    """stacks: name -> tags list ([{Key, Value}])."""

    def __init__(self, region, stacks, log):
        self.region, self.stacks, self.log = region, dict(stacks), log
        self.wait_error, self.status, self.events = False, {}, []

    def describe_stack_events(self, StackName):
        return {"StackEvents": self.events}

    def describe_stacks(self, StackName):
        if StackName not in self.stacks:
            raise _ce("ValidationError", f"Stack with id {StackName} does not exist", "DescribeStacks")
        return {"Stacks": [{"StackName": StackName, "Tags": self.stacks[StackName],
                                "StackStatus": self.status.get(StackName, "CREATE_COMPLETE"),
                                **({"StackStatusReason": self.status[StackName + "!reason"]}
                                   if StackName + "!reason" in self.status else {})}]}

    def delete_stack(self, StackName):
        self.log.append(("delete_stack", self.region, StackName))
        if not self.wait_error:  # a failed delete leaves the stack behind
            del self.stacks[StackName]

    def get_waiter(self, name):
        assert name == "stack_delete_complete"
        return FakeWaiter(self)


class Aws:
    """boto3.client replacement: per-Region fake SageMaker and CloudFormation, one shared call log."""

    def __init__(self, sm_by_region, cf_stacks):
        self.log = []
        self.sms = sm_by_region
        self.cfs = {r: FakeCF(r, cf_stacks.get(r, {}), self.log) for r in {*sm_by_region, *cf_stacks}}
        self.logs = {}

    def client(self, service, region_name=None, **_):
        if service == "sagemaker":
            return self.sms.setdefault(region_name, FakeSM({}))
        if service == "cloudformation":
            return self.cfs.setdefault(region_name, FakeCF(region_name, {}, self.log))
        if service == "logs":
            return self.logs.setdefault(region_name, FakeLogs(region_name, [], self.log))
        raise AssertionError(service)


class FakeLogs:
    def __init__(self, region, groups, log):
        self.region, self.groups, self.log = region, list(groups), log

    def get_paginator(self, _):
        outer = self

        class P:
            def paginate(self, logGroupNamePrefix):
                yield {"logGroups": [{"logGroupName": g} for g in outer.groups if g.startswith(logGroupNamePrefix)]}
        return P()

    def delete_log_group(self, logGroupName):
        self.log.append(("delete_log_group", self.region, logGroupName))
        self.groups.remove(logGroupName)


DEMO_TAG = [{"Key": "xr:demo", "Value": "true"}]


class _Item:
    def __init__(self, item=None, error=None):
        self.item, self.error = item, error

    def __call__(self, *a, **k):
        return self

    def load_item(self, _):
        if self.error:
            raise self.error
        return self.item


def _down(aws, argv=("down",), store=None):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("boto3.client", aws.client), \
         mock.patch.object(demo_cli, "_who", return_value=("111122223333", "arn:x")), \
         mock.patch("xr_overflow.aws.StateStore", store or _Item(error=_ce("ResourceNotFoundException", "no table"))), \
         mock.patch("teardown.time.sleep"), \
         contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = demo_cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def _populated():
    sms = {r: FakeSM({f"xr-demo-{r}": ("InService", OWNED)}, models={f"xr-demo-m-{r}": OWNED, f"xr-demo-{r}-cfg-model": OWNED},
                     configs={f"xr-demo-c-{r}": OWNED, f"xr-demo-{r}-cfg": OWNED})
           for r in ("us-east-1", "us-west-2", "us-east-2", "us-west-1")}
    stacks = {r: {f"XrOverflow-demo-workload-{r}": DEMO_TAG} for r in sms}
    stacks["us-east-1"]["XrOverflow-demo-controller"] = []
    return Aws(sms, stacks)


class Down(unittest.TestCase):
    def test_no_config_no_flags_deletes_everything_fallbacks_before_home(self):
        aws = _populated()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(demo_cli, "ROOT", Path(d)):
            rc, out, err = _down(aws)
        self.assertEqual((rc, err), (0, ""))
        deleted = [c[1:] for c in aws.log if c[0] == "delete_stack"]
        self.assertEqual(deleted[0], ("us-east-1", "XrOverflow-demo-controller"))
        self.assertEqual(deleted[1:], [("us-west-2", "XrOverflow-demo-workload-us-west-2"), ("us-east-2", "XrOverflow-demo-workload-us-east-2"),
                                       ("us-west-1", "XrOverflow-demo-workload-us-west-1"), ("us-east-1", "XrOverflow-demo-workload-us-east-1")])
        self.assertEqual(len([c for c in aws.log if c[0] == "wait"]), 5)
        for r, sm in aws.sms.items():
            self.assertIn(("endpoint", f"xr-demo-{r}"), sm.deleted)
            self.assertIn(("config", f"xr-demo-c-{r}"), sm.deleted)
            self.assertIn(("model", f"xr-demo-m-{r}"), sm.deleted)
        self.assertIn("controller: not deployed", out)

    def test_skips_untagged_demo_stack(self):
        aws = _populated()
        aws.cfs["us-west-2"].stacks["XrOverflow-demo-workload-us-west-2"] = []
        rc, out, err = _down(aws)
        self.assertEqual(rc, 0)
        self.assertNotIn(("delete_stack", "us-west-2", "XrOverflow-demo-workload-us-west-2"), aws.log)
        self.assertIn("XrOverflow-demo-workload-us-west-2", err)

    def test_second_run_is_clean(self):
        aws = _populated()
        self.assertEqual(_down(aws)[0], 0)
        n = len(aws.log)
        rc, out, err = _down(aws)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(len(aws.log), n)

    def test_controller_in_another_home_region_is_found_by_a_plain_down(self):
        aws = Aws({}, {"us-west-2": {"XrOverflow-demo-controller": [], "XrOverflow-demo-workload-us-west-2": DEMO_TAG},
                       "us-east-2": {"XrOverflow-demo-workload-us-east-2": DEMO_TAG}})
        rc, out, err = _down(aws)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([c[1:] for c in aws.log if c[0] == "delete_stack"],
                         [("us-west-2", "XrOverflow-demo-controller"), ("us-east-2", "XrOverflow-demo-workload-us-east-2"),
                          ("us-west-2", "XrOverflow-demo-workload-us-west-2")])
        self.assertIn("API access log group is retained", out)
        self.assertNotIn("CDN", out)

    def test_home_region_outside_the_demo_regions_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(["down", "--home-region", "eu-west-1"])

    def test_waiter_failure_prints_reason_and_retry_hint_and_continues(self):
        aws = _populated()
        cf = aws.cfs["us-west-2"]
        cf.wait_error = True
        cf.status.update({"XrOverflow-demo-workload-us-west-2": "DELETE_FAILED",
                          "XrOverflow-demo-workload-us-west-2!reason": "The role is in use"})
        rc, _, err = _down(aws)
        self.assertEqual(rc, 1)
        self.assertIn("The role is in use", err)
        self.assertIn("python demo/demo.py down", err)
        self.assertIn(("delete_stack", "us-east-1", "XrOverflow-demo-workload-us-east-1"), aws.log)

    def test_waiter_failure_falls_back_to_the_first_delete_failed_event(self):
        aws = _populated()
        cf = aws.cfs["us-east-2"]
        cf.wait_error = True
        cf.events = [{"ResourceStatus": "DELETE_IN_PROGRESS", "LogicalResourceId": "A"},
                     {"ResourceStatus": "DELETE_FAILED", "LogicalResourceId": "Bucket", "ResourceStatusReason": "not empty"}]
        rc, _, err = _down(aws)
        self.assertEqual(rc, 1)
        self.assertIn("Bucket: not empty", err)

    def test_failure_continues_and_exits_1(self):
        aws = _populated()
        aws.cfs["us-east-1"].delete_stack = mock.Mock(side_effect=_ce("AccessDenied", "nope"))
        rc, _, err = _down(aws)
        self.assertEqual(rc, 1)
        self.assertIn("XrOverflow-demo-controller", err)
        self.assertIn(("endpoint", "xr-demo-us-west-2"), aws.sms["us-west-2"].deleted)


    def test_final_status_failure_is_recorded_and_exits_1(self):
        aws = _populated()
        rc, out, err = _down(aws, store=_Item(error=_ce("AccessDeniedException", "no")))
        self.assertEqual(rc, 1)
        self.assertIn("status", err)
        self.assertIn("AccessDeniedException", err)
        self.assertIn(("delete_stack", "us-east-1", "XrOverflow-demo-workload-us-east-1"), aws.log)


class FailingLogs(FakeLogs):
    def delete_log_group(self, logGroupName):
        if "Endpoints" in logGroupName:
            raise _ce("AccessDeniedException", "no")
        super().delete_log_group(logGroupName)


class DownLogGroups(unittest.TestCase):
    def test_one_failure_does_not_skip_the_other_groups_and_exits_1(self):
        aws = Aws({}, {})
        aws.logs["us-east-1"] = FailingLogs("us-east-1", [
            "/aws/sagemaker/Endpoints/xr-demo-us-east-1", "/aws/sagemaker/InferenceComponents/xr-demo-us-east-1-ic"], aws.log)
        rc, _, err = _down(aws)
        self.assertEqual(rc, 1)
        self.assertIn(("delete_log_group", "us-east-1", "/aws/sagemaker/InferenceComponents/xr-demo-us-east-1-ic"), aws.log)
        self.assertIn("/aws/sagemaker/Endpoints/xr-demo-us-east-1", err)


    def test_deletes_only_the_demo_sagemaker_log_groups(self):
        aws = Aws({}, {})
        aws.logs["us-west-2"] = FakeLogs("us-west-2", [
            "/aws/sagemaker/Endpoints/xr-demo-us-west-2", "/aws/sagemaker/Endpoints/prod-chat",
            "/aws/sagemaker/InferenceComponents/xr-demo-us-west-2-ic", "/aws/lambda/xr-demo-something"], aws.log)
        rc, _, _ = _down(aws)
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(g for op, r, g in aws.log if op == "delete_log_group"),
                         ["/aws/sagemaker/Endpoints/xr-demo-us-west-2",
                          "/aws/sagemaker/InferenceComponents/xr-demo-us-west-2-ic"])
        self.assertIn("/aws/sagemaker/Endpoints/prod-chat", aws.logs["us-west-2"].groups)


class Status(unittest.TestCase):
    def test_missing_table_is_not_deployed(self):
        rc, out, err = _down(Aws({}, {}), ("status",))
        self.assertEqual(rc, 0)
        self.assertIn("controller: not deployed", out)

    def test_table_without_state_yet_is_starting(self):
        rc, out, _ = _down(Aws({}, {}), ("status",), store=_Item(None))
        self.assertEqual(rc, 0)
        self.assertIn("controller: starting (no state written yet)", out)

    def test_other_client_errors_propagate(self):
        with self.assertRaises(ClientError):
            _down(Aws({}, {}), ("status",), store=_Item(error=_ce("AccessDeniedException", "no")))

    def test_lists_endpoints_in_all_regions(self):
        aws = Aws({"us-west-1": FakeSM({"xr-demo-us-west-1": ("InService", OWNED)})}, {})
        rc, out, _ = _down(aws, ("status",), store=_Item({"phase": "CLOSED", "reason": "ok"}))
        self.assertEqual(rc, 0)
        self.assertIn("controller: CLOSED", out)
        self.assertIn("xr-demo-us-west-1", out)


class _RegionItem:
    """StateStore replacement: only some Regions have the table."""

    def __init__(self, item_by_region):
        self.items = item_by_region

    def __call__(self, table, region):
        outer = self

        class S:
            def load_item(self, _):
                if region not in outer.items:
                    raise _ce("ResourceNotFoundException", "no table")
                return outer.items[region]
        return S()


class Up(unittest.TestCase):
    def _up(self, fail_on=None, error=subprocess.CalledProcessError(1, "cdk")):
        calls = []

        def fake_run(cmd, region, cwd):
            name = "demo_deploy" if "--all" in cmd else "controller_deploy"
            calls.append(name)
            if name == fail_on:
                raise error

        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(demo_cli, "ROOT", Path(d)), \
             mock.patch.object(demo_cli, "_run", fake_run), \
             mock.patch.object(demo_cli, "_who", return_value=("111122223333", "arn:x")), \
             mock.patch("shutil.which", return_value="/bin/npx"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            real_write = Path.write_text

            def write(self, *a, **k):
                calls.append("write_config")
                return real_write(self, *a, **k)
            with mock.patch.object(Path, "write_text", write):
                rc = demo_cli.main(["up", "--yes"])
            exists = (Path(d) / demo_cli.CONFIG).exists()
        return rc, calls, exists, err.getvalue()

    def test_config_is_written_before_the_demo_deploy(self):
        rc, calls, exists, _ = self._up()
        self.assertEqual((rc, calls), (0, ["write_config", "demo_deploy", "controller_deploy"]))
        self.assertTrue(exists)

    def test_failed_demo_deploy_exits_1_with_hint_and_keeps_config(self):
        rc, calls, exists, err = self._up(fail_on="demo_deploy")
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["write_config", "demo_deploy"])
        self.assertTrue(exists)
        self.assertIn("demo deploy failed:", err)
        self.assertIn("Remove what was created with: python demo/demo.py down [--profile P]", err)

    def test_botocore_error_exits_1_with_hint(self):
        from botocore.exceptions import NoCredentialsError
        rc, calls, _, err = self._up(fail_on="demo_deploy", error=NoCredentialsError())
        self.assertEqual(rc, 1)
        self.assertIn("Remove what was created with: python demo/demo.py down", err)


class StatusHome(unittest.TestCase):
    def test_finds_the_table_in_us_west_2(self):
        rc, out, _ = _down(Aws({}, {}), ("status",), store=_RegionItem({"us-west-2": {"phase": "CLOSED", "reason": "ok"}}))
        self.assertEqual(rc, 0)
        self.assertIn("controller: CLOSED", out)


class UpHints(unittest.TestCase):
    def test_next_hint_needs_no_flags_and_prints_the_local_dashboard_command(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(demo_cli, "ROOT", Path(d)), \
             mock.patch.object(demo_cli, "_run"), \
             mock.patch.object(demo_cli, "_who", return_value=("111122223333", "arn:x")), \
             mock.patch("shutil.which", return_value="/bin/npx"), contextlib.redirect_stdout(out):
            rc = demo_cli.main(["up", "--yes", "--home-region", "us-west-2"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("python demo/demo.py run\n", text)
        self.assertIn("PYTHONPATH=src python -m xr_overflow.ui config.demo.toml --table xr-overflow-demo-routing-state "
                      "--table-region us-west-2", text)
        self.assertIn("XrOverflow-demo-controller-ControllerLogs", text)  # the note on --log-group


class FakeRouter:
    last = None

    def __init__(self, workload, **kw):
        FakeRouter.last = (workload, kw)

    def invoke(self, body, content_type):
        raise AssertionError("no load in this test")


class StepFinished(unittest.TestCase):
    def test_overload_runs_five_minutes_at_the_peak_even_if_the_spill_began_earlier(self):
        seen = {"CLOSED": 10, "HUNTING": 220, "SPILLING": 460}
        # spill started during the ramp: at the start of the peak it is already old
        self.assertFalse(demo_cli.step_finished("overload", 10, 900, "SPILLING", seen))
        self.assertFalse(demo_cli.step_finished("overload", 299, 1200, "SPILLING", seen))
        self.assertTrue(demo_cli.step_finished("overload", 300, 1200, "SPILLING", seen))

    def test_overload_waits_for_five_minutes_of_spill(self):
        seen = {"CLOSED": 10, "SPILLING": 1000}
        self.assertFalse(demo_cli.step_finished("overload", 400, 1200, "SPILLING", seen))
        self.assertTrue(demo_cli.step_finished("overload", 400, 1300, "SPILLING", seen))
        self.assertFalse(demo_cli.step_finished("overload", 400, 1300, "HUNTING", {"HUNTING": 900}))

    def test_recover_ends_at_closed_after_draining(self):
        self.assertFalse(demo_cli.step_finished("recover", 50, 2000, "CLOSED", {"CLOSED": 10, "SPILLING": 500}))
        self.assertTrue(demo_cli.step_finished("recover", 50, 2000, "CLOSED", {"SPILLING": 500, "DRAINING": 1900}))

    def test_other_steps_run_their_full_time(self):
        for name in ("baseline", "ramp-0.5x", "ramp-0.8x", "ramp-1.2x"):
            self.assertFalse(demo_cli.step_finished(name, 999, 9999, "CLOSED", {"SPILLING": 1, "DRAINING": 2}))


class StepSummary(unittest.TestCase):
    def test_one_line_per_step_with_errors_and_overflow_share(self):
        recs = [{"step": "baseline", "ok": True, "region": "us-east-1"},
                {"step": "overload", "ok": True, "region": "us-west-2"},
                {"step": "overload", "ok": False, "error": "ModelError"},
                {"step": "overload", "ok": True, "region": "us-east-1"}]
        lines = demo_cli.step_summary(recs, "us-east-1", ["baseline", "ramp-0.5x", "overload"])
        self.assertEqual(lines, ["baseline   1 requests, 0 errors, 0 served by the overflow",
                                 "overload   3 requests, 1 errors, 1 served by the overflow"])


class WindowLine(unittest.TestCase):
    def test_shows_step_phase_and_error_codes(self):
        s = {"ok": 3, "errors": 2, "p50": 10.5, "share": {"us-east-1": 1.0},
             "error_codes": {"ModelError": 1, "NoRouteError": 1}, "step": "ramp-0.8x"}
        line = demo_cli.format_window(42.0, {"phase": "HUNTING", "weights": {"us-east-1": 1}, "reason": "hunting us-west-2"}, s)
        self.assertIn("ramp-0.8x", line)
        self.assertIn("HUNTING", line)
        self.assertIn("errors: ModelError=1 NoRouteError=1", line)

    def test_no_errors_no_error_list(self):
        s = {"ok": 1, "errors": 0, "p50": 1.0, "share": {}, "error_codes": {}, "step": "baseline"}
        self.assertNotIn("errors:", demo_cli.format_window(1.0, {}, s))


class RunDiscovery(unittest.TestCase):
    def _run_cmd(self, argv, store, config_text=None):
        out, err = io.StringIO(), io.StringIO()
        captured = {}

        def fake_load(send, steps, on_window, until, **k):
            captured["rps"] = [s.rps for s in steps]
            return []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(demo_cli, "ROOT", Path(d)), \
             mock.patch.object(demo_cli, "_who", return_value=("111122223333", "arn:x")), \
             mock.patch("xr_overflow.aws.StateStore", store), mock.patch("xr_overflow.router.Router", FakeRouter), \
             mock.patch("load.run_load", fake_load), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if config_text is not None:
                (Path(d) / demo_cli.CONFIG).write_text(config_text)
            rc = demo_cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue(), captured

    def test_nothing_deployed_exits_1_with_a_hint(self):
        rc, _, err, _ = self._run_cmd(["run"], _Item(error=_ce("ResourceNotFoundException", "no table")))
        self.assertEqual(rc, 1)
        self.assertIn("nothing deployed: run `python demo/demo.py up` first", err)

    def test_table_without_state_yet_says_wait_not_up(self):
        rc, _, err, captured = self._run_cmd(["run"], _RegionItem({"us-west-2": None}))
        self.assertEqual(rc, 1)
        self.assertIn("has not written its first state yet", err)
        self.assertNotIn("nothing deployed", err)
        self.assertEqual(captured, {})  # no load sent

    def test_a_region_with_state_wins_over_one_without(self):
        rc, _, _, _ = self._run_cmd(["run"], _RegionItem({"us-east-1": None, "us-west-2": {"phase": "CLOSED"}}))
        self.assertEqual(rc, 0)
        self.assertEqual(FakeRouter.last[1]["table_region"], "us-west-2")

    def test_home_region_is_discovered_without_flags(self):
        rc, _, _, captured = self._run_cmd(["run"], _RegionItem({"us-west-2": {"phase": "CLOSED"}}))
        self.assertEqual(rc, 0)
        self.assertEqual(FakeRouter.last[1]["table_region"], "us-west-2")
        self.assertEqual(captured["rps"][0], 4 / 8.9 * 0.25)  # CPU profile: no config file, no --gpu

    def test_profile_comes_from_the_written_config(self):
        gpu_cfg = render_config(plan_layout("us-east-1", ["on-demand"]), GPU, ROLE)
        _, _, _, captured = self._run_cmd(["run"], _Item({"phase": "CLOSED"}), gpu_cfg)
        self.assertEqual(captured["rps"][0], GPU.per_copy_capacity / GPU.request_seconds * 0.25)
        from profiles import CPU
        cpu_cfg = render_config(plan_layout("us-east-1", ["on-demand"]), CPU, ROLE)
        _, _, _, captured = self._run_cmd(["run"], _Item({"phase": "CLOSED"}), cpu_cfg)
        self.assertEqual(captured["rps"][0], CPU.per_copy_capacity / CPU.request_seconds * 0.25)

    def test_gpu_flag_overrides_the_config(self):
        from profiles import CPU
        cpu_cfg = render_config(plan_layout("us-east-1", ["on-demand"]), CPU, ROLE)
        _, _, _, captured = self._run_cmd(["run", "--gpu"], _Item({"phase": "CLOSED"}), cpu_cfg)
        self.assertEqual(captured["rps"][0], GPU.per_copy_capacity / GPU.request_seconds * 0.25)
