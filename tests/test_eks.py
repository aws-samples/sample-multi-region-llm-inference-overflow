# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""EKS provider: a Deployment as a Region, Kubernetes events as the capacity signal, labels as the
ownership check. Runs without boto3 or a cluster: a fake Cluster records the calls."""

import base64
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if "boto3" not in sys.modules:  # keep the suite stdlib-only (see test_multi_overflow)
    import types
    _boto3 = types.ModuleType("boto3")
    _boto3.__version__ = "stub"
    _boto3.client = _boto3.resource = _boto3.Session = lambda *a, **k: None
    _botocore = types.ModuleType("botocore")
    _botocore.__version__ = "stub"
    _cfg = types.ModuleType("botocore.config")
    _cfg.Config = lambda **k: None
    sys.modules.update({"boto3": _boto3, "botocore": _botocore, "botocore.config": _cfg})

from xr_overflow import eks, k8s  # noqa: E402

# The reference blueprint k8s/vllm.yaml is YAML: tests that render it need PyYAML (infra/requirements.txt; the
# Lambda bundle has it). Without it they are skipped, so `unittest discover` still runs on the stdlib alone.
NEEDS_YAML = unittest.skipUnless(__import__("importlib.util").util.find_spec("yaml"), "k8s/vllm.yaml needs PyYAML to load")
from xr_overflow.config import ConfigError, parse_config  # noqa: E402
from xr_overflow.controller import (CreateEndpoint, DeleteEndpoint, SetInstanceCount,  # noqa: E402
                                    SetMinCapacity, step)

NOW = 1_700_000_000.0
MANIFEST = json.dumps([
    {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "{name}"},
     "spec": {"replicas": 0, "selector": {"matchLabels": {"app": "{name}"}},
              "template": {"metadata": {"labels": {"app": "{name}"}},
                           "spec": {"containers": [{"name": "vllm", "image": "vllm/vllm-openai:v0.34.0",
                                                    "args": ["--model", "s3://models/{workload}/{model_version}"]}]}}}},
    {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "{name}"},
     "spec": {"selector": {"app": "{name}"}, "ports": [{"port": 8000}]}},
])


def iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def workload(manifest_path=None, model_version=None, extra=None):
    raw = {"workloads": [{
        "id": "llm", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1", "eu-west-1"],
        "stall_minutes": 2, "cooldown_minutes": 0, "clean_windows": 1, "drain_minutes": 1, "ice_lookback_minutes": 5,
        "saturation": {"per_copy_capacity": 8, "max_step": 1.0, "window_seconds": 120},
        **({"model_version": model_version} if model_version else {}),
        "eks_blueprint": {"manifest": manifest_path or "k8s/vllm.yaml", "node_pool_replicas": 1},
        "endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "ai-euc1", "namespace": "llm", "deployment": "gemma",
                             "url": "https://gemma.euc1.example/v1/chat/completions", "auth": "sigv4:vpc-lattice-svcs"},
            "eu-north-1": {"kind": "eks", "cluster": "ai-eun1", "namespace": "llm", "deployment": "gemma",
                           "url": "https://gemma.eun1.example/v1/chat/completions", "auth": "none", "min": 0,
                           "node_pool": "gpu-warm"},
            "eu-west-1": {"kind": "eks", "cluster": "ai-euw1", "namespace": "llm", "deployment": "gemma",
                          "url": "https://gemma.euw1.example/v1/chat/completions", "auth": "mtls", "on_demand": True},
        }, **(extra or {})}]}
    return parse_config(raw, {}).workloads[0]


class FakeCluster:
    """In-memory objects keyed by (kind, namespace, name); records every change."""

    def __init__(self):
        self.objects = {}
        self.events = []
        self.calls = []

    def put(self, obj):
        m = obj["metadata"]
        self.objects[(obj["kind"], m.get("namespace"), m["name"])] = obj

    def get(self, api_version, kind, namespace, name):
        return self.objects.get((kind, namespace, name))

    def list(self, api_version, kind, namespace, **selectors):
        if kind == "Event":
            return [e for e in self.events if e.get("_ns", namespace) == namespace]
        sel = dict(p.split("=") for p in selectors.get("labelSelector", "").split(",") if p)
        out = []
        for (k, ns, _), o in self.objects.items():
            if k == kind and ns == namespace:
                labels = o["metadata"].get("labels") or {}
                if all(labels.get(a) == b for a, b in sel.items()):
                    out.append(o)
        return out

    def scale(self, namespace, deployment, replicas):
        self.calls.append(("scale", namespace, deployment, replicas))
        self.objects[("Deployment", namespace, deployment)]["spec"]["replicas"] = replicas

    def merge_patch(self, api_version, kind, namespace, name, patch):
        self.calls.append(("patch", kind, name, json.dumps(patch, sort_keys=True)))
        obj = self.objects.get((kind, namespace, name))
        if obj is not None and "annotations" in (patch.get("metadata") or {}):  # metadata merge, enough for the tests
            obj.setdefault("metadata", {}).setdefault("annotations", {}).update(patch["metadata"]["annotations"])

    def request(self, method, path, body=None, content_type="application/json", query=None):
        self.calls.append(("request", method, path, json.dumps(body, sort_keys=True)))

    def apply(self, obj, field_manager="xr-overflow"):
        self.calls.append(("apply", obj["kind"], obj["metadata"]["name"]))
        self.put(obj)
        return obj

    def delete(self, api_version, kind, namespace, name):
        self.calls.append(("delete", kind, name))
        return self.objects.pop((kind, namespace, name), None) is not None


def deployment(name="gemma", ns="llm", replicas=1, ready=1, labels=None, status_replicas=None):
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": ns, "labels": labels or {}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}}},
            "status": {"replicas": replicas if status_replicas is None else status_replicas,
                       "readyReplicas": ready, "updatedReplicas": replicas}}


def pod(name, phase="Running", node=None, waiting=None, ns="llm", app="gemma"):
    p = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns, "labels": {"app": app}},
         "spec": {"nodeName": node} if node else {}, "status": {"phase": phase}}
    if waiting:
        p["status"]["containerStatuses"] = [{"name": "vllm", "state": {"waiting": {"reason": waiting}}}]
    return p


def node(name, itype):
    return {"apiVersion": "v1", "kind": "Node", "metadata": {"name": name, "labels": {eks.INSTANCE_TYPE_LABEL: itype}}}


class Fixture(unittest.TestCase):
    def setUp(self):
        eks.reset_cache()
        self.w = workload()
        self.clusters = {}
        for region, ep in self.w.endpoints.items():
            fc = FakeCluster()
            self.clusters[region] = fc
            eks._clusters[(region, ep.eks.cluster, None)] = fc

    def tearDown(self):
        eks.reset_cache()


class Observe(Fixture):
    def test_serving_deployment(self):
        fc = self.clusters["eu-central-1"]
        fc.put(deployment(replicas=2, ready=2))
        fc.put(pod("gemma-a", node="n1")); fc.put(pod("gemma-b", node="n2"))
        fc.put(node("n1", "g6e.xlarge")); fc.put(node("n2", "g6e.xlarge"))
        o = eks.observe(self.w, self.w.endpoints["eu-central-1"], NOW)
        self.assertTrue(o.serving)
        self.assertEqual((o.desired, o.current), (2, 2))
        self.assertEqual(o.instance_type, "g6e.xlarge")
        self.assertEqual(o.instance_mix, (("g6e.xlarge", 2),))
        self.assertFalse(o.creating or o.ice_failure or o.failed)

    def test_missing_deployment_is_absent_and_unmanaged(self):
        o = eks.observe(self.w, self.w.endpoints["eu-west-1"], NOW)
        self.assertTrue(o.ok)
        self.assertFalse(o.exists or o.managed or o.serving)

    def test_pending_pod_without_event_is_creating(self):
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=1, ready=0, status_replicas=1)); fc.put(pod("gemma-x", phase="Pending"))
        o = eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW)
        self.assertTrue(o.creating)
        self.assertFalse(o.ice_failure)
        self.assertEqual((o.desired, o.current), (1, 0))

    def test_insufficient_capacity_event_is_an_ice_failure(self):
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=1, ready=0)); fc.put(pod("gemma-x", phase="Pending"))
        fc.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 60),
                          "involvedObject": {"kind": "Pod", "name": "gemma-x"},
                          "message": "launching nodeclaim, insufficient capacity for g6e.xlarge in eu-north-1a"})
        o = eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW)
        self.assertTrue(o.ice_failure)
        self.assertFalse(o.creating)
        self.assertIn("insufficient capacity", o.failure_reason)

    def test_nodeclaim_event_in_default_namespace_counts_and_old_events_do_not(self):
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=1, ready=0)); fc.put(pod("gemma-x", phase="Pending"))
        fc.events.append({"type": "Normal", "reason": "Nominated", "lastTimestamp": iso(NOW - 40),
                          "involvedObject": {"kind": "Pod", "name": "gemma-x"},
                          "message": "Pod should schedule on: nodeclaim/gpu-def"})
        fc.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 10 * 60),
                          "involvedObject": {"kind": "NodeClaim", "name": "gpu-def"}, "message": "old", "_ns": "default"})
        self.assertFalse(eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW).ice_failure)
        fc.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 30),
                          "involvedObject": {"kind": "NodeClaim", "name": "gpu-def"}, "message": "fresh", "_ns": "default"})
        self.assertTrue(eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW).ice_failure)

    def test_nodeclaim_event_of_an_earlier_attempt_does_not_fail_the_current_pod(self):
        # Round 18: the hunt before this one ended on ICE two minutes ago; its pod and NodeClaim are gone,
        # the NodeClaim's Warning event is still inside the lookback. The new pod has its own NodeClaim.
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=1, ready=0)); fc.put(pod("gemma-y", phase="Pending"))
        fc.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 120),
                          "involvedObject": {"kind": "NodeClaim", "name": "gpu-old"}, "message": "insufficient capacity",
                          "_ns": "default"})
        fc.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 120),
                          "involvedObject": {"kind": "Pod", "name": "gemma-x"}, "message": "insufficient capacity"})
        fc.events.append({"type": "Normal", "reason": "Nominated", "lastTimestamp": iso(NOW - 30),
                          "involvedObject": {"kind": "Pod", "name": "gemma-y"},
                          "message": "Pod should schedule on: nodeclaim/gpu-new"})
        o = eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW)
        self.assertFalse(o.ice_failure)
        self.assertTrue(o.creating)

    def test_event_from_another_pod_is_ignored(self):
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=1, ready=0)); fc.put(pod("gemma-x", phase="Pending"))
        fc.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 30),
                          "involvedObject": {"kind": "Pod", "name": "other-pod"}, "message": "not ours"})
        self.assertFalse(eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW).ice_failure)

    def test_quota_event(self):
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=1, ready=0)); fc.put(pod("gemma-x", phase="Pending"))
        fc.events.append({"type": "Warning", "reason": "LaunchFailed", "lastTimestamp": iso(NOW - 30),
                          "involvedObject": {"kind": "Pod", "name": "gemma-x"}, "message": "VcpuLimitExceeded: ..."})
        o = eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW)
        self.assertTrue(o.quota_failure)
        self.assertFalse(o.ice_failure)

    def test_labels_decide_managed_and_version(self):
        w = workload(model_version="v7")
        fc = self.clusters["eu-west-1"]
        eks._clusters[("eu-west-1", "ai-euw1", None)] = fc
        fc.put(deployment(replicas=1, ready=1, labels={eks.LABEL_MANAGED: eks.MANAGED_VALUE, eks.LABEL_WORKLOAD: "llm",
                                                       eks.LABEL_VERSION: "v7"}))
        fc.put(pod("gemma-a"))
        o = eks.observe(w, w.endpoints["eu-west-1"], NOW)
        self.assertTrue(o.managed and o.version_ok and o.serving)
        fc.put(deployment(replicas=1, ready=1, labels={eks.LABEL_MANAGED: eks.MANAGED_VALUE, eks.LABEL_WORKLOAD: "other",
                                                       eks.LABEL_VERSION: "v6"}))
        o = eks.observe(w, w.endpoints["eu-west-1"], NOW)
        self.assertFalse(o.managed)
        self.assertFalse(o.version_ok)
        self.assertFalse(o.serving)  # wrong version: not a target

    def test_crashlooping_on_demand_is_failed(self):
        fc = self.clusters["eu-west-1"]
        fc.put(deployment(replicas=1, ready=0)); fc.put(pod("gemma-a", waiting="CrashLoopBackOff"))
        o = eks.observe(self.w, self.w.endpoints["eu-west-1"], NOW)
        self.assertTrue(o.failed)
        self.assertEqual(o.failure_reason, "CrashLoopBackOff")

    def test_cold_below_min_is_stalled_like_sagemaker(self):
        w = workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "ai-euc1", "namespace": "llm", "deployment": "gemma",
                             "url": "https://h/v1", "auth": "none", "min": 2},
            "eu-north-1": {"kind": "eks", "cluster": "ai-eun1", "namespace": "llm", "deployment": "gemma",
                           "url": "https://h2/v1", "auth": "none"}}})
        fc = FakeCluster(); eks._clusters[("eu-central-1", "ai-euc1", None)] = fc
        fc.put(deployment(replicas=1, ready=1)); fc.put(pod("gemma-a"))
        o = eks.observe(w, w.endpoints["eu-central-1"], NOW)
        self.assertEqual((o.desired, o.current), (2, 1))

    def test_api_error_is_not_ok(self):
        class Broken:
            def get(self, *a, **k):
                raise k8s.ApiError(500, "GET", "/x", "boom")
        eks._clusters[("eu-central-1", "ai-euc1", None)] = Broken()
        o = eks.observe(self.w, self.w.endpoints["eu-central-1"], NOW)
        self.assertFalse(o.ok)


class Apply(Fixture):
    def test_prewarm_scales_deployment_and_static_node_pool(self):
        fc = self.clusters["eu-north-1"]
        fc.put(deployment(replicas=0, ready=0))
        eks.apply(self.w, self.w.endpoints["eu-north-1"], SetMinCapacity("eu-north-1", 1, "pre-warm"))
        self.assertIn(("scale", "llm", "gemma", 1), fc.calls)
        self.assertIn(("patch", "NodePool", "gpu-warm", '{"spec": {"replicas": 1}}'), fc.calls)
        eks.apply(self.w, self.w.endpoints["eu-north-1"], SetMinCapacity("eu-north-1", 0, "release"))
        self.assertIn(("scale", "llm", "gemma", 0), fc.calls)
        self.assertIn(("patch", "NodePool", "gpu-warm", '{"spec": {"replicas": 0}}'), fc.calls)

    def test_grow(self):
        fc = self.clusters["eu-west-1"]
        fc.put(deployment(replicas=1, ready=1))
        eks.apply(self.w, self.w.endpoints["eu-west-1"], SetInstanceCount("eu-west-1", 2, "demand"))
        self.assertEqual(fc.objects[("Deployment", "llm", "gemma")]["spec"]["replicas"], 2)

    def test_create_applies_labelled_objects_and_delete_removes_them(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "vllm.yaml")
            Path(path).write_text(MANIFEST)
            w = workload(manifest_path=path, model_version="v7")
            fc = FakeCluster(); eks._clusters[("eu-west-1", "ai-euw1", None)] = fc
            ep = w.endpoints["eu-west-1"]
            eks.apply(w, ep, CreateEndpoint("eu-west-1", "create"))
            dep = fc.objects[("Deployment", "llm", "gemma")]
            self.assertEqual(dep["metadata"]["labels"][eks.LABEL_MANAGED], "xr-overflow")
            self.assertEqual(dep["metadata"]["labels"][eks.LABEL_WORKLOAD], "llm")
            self.assertEqual(dep["metadata"]["labels"][eks.LABEL_VERSION], "v7")
            self.assertEqual(dep["spec"]["replicas"], 1)
            self.assertEqual(dep["spec"]["template"]["metadata"]["labels"][eks.LABEL_WORKLOAD], "llm")
            self.assertEqual(dep["spec"]["template"]["spec"]["containers"][0]["args"][-1], "s3://models/llm/v7")
            self.assertIn(("Service", "llm", "gemma"), fc.objects)
            self.assertIn(("apply", "Service", "gemma"), fc.calls)
            # Observe sees it as ours and serving once a pod is ready.
            dep["status"] = {"replicas": 1, "readyReplicas": 1, "updatedReplicas": 1}
            fc.put(pod("gemma-a"))
            self.assertTrue(eks.observe(w, ep, NOW).managed)
            eks.apply(w, ep, DeleteEndpoint("eu-west-1", "closed"))
            self.assertEqual([c for c in fc.calls if c[0] == "delete"], [("delete", "Service", "gemma"), ("delete", "Deployment", "gemma")])
            self.assertNotIn(("Deployment", "llm", "gemma"), fc.objects)

    def test_create_never_adopts_a_foreign_deployment(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "vllm.yaml")
            Path(path).write_text(MANIFEST)
            w = workload(manifest_path=path)
            fc = FakeCluster(); eks._clusters[("eu-west-1", "ai-euw1", None)] = fc
            fc.put(deployment(replicas=1, ready=1))  # someone else's, same name
            with self.assertRaises(PermissionError):
                eks.apply(w, w.endpoints["eu-west-1"], CreateEndpoint("eu-west-1", "create"))
            self.assertEqual([c for c in fc.calls if c[0] == "apply"], [])
            self.assertNotIn(eks.LABEL_MANAGED, fc.objects[("Deployment", "llm", "gemma")]["metadata"]["labels"])
            # Re-applying over its own earlier Deployment (e.g. after a crash) is fine.
            fc.put(deployment(replicas=1, ready=1, labels={eks.LABEL_MANAGED: "xr-overflow", eks.LABEL_WORKLOAD: "llm"}))
            eks.apply(w, w.endpoints["eu-west-1"], CreateEndpoint("eu-west-1", "create"))
            self.assertTrue(any(c[0] == "apply" for c in fc.calls))

    def test_delete_refuses_a_deployment_it_did_not_create(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "vllm.yaml")
            Path(path).write_text(MANIFEST)
            w = workload(manifest_path=path)
            fc = FakeCluster(); eks._clusters[("eu-west-1", "ai-euw1", None)] = fc
            fc.put(deployment(replicas=1, ready=1))  # no labels: someone else's
            with self.assertRaises(PermissionError):
                eks.apply(w, w.endpoints["eu-west-1"], DeleteEndpoint("eu-west-1", "closed"))
            self.assertIn(("Deployment", "llm", "gemma"), fc.objects)
            fc.put(deployment(replicas=1, ready=1, labels={eks.LABEL_MANAGED: "xr-overflow", eks.LABEL_WORKLOAD: "other"}))
            with self.assertRaises(PermissionError):
                eks.apply(w, w.endpoints["eu-west-1"], DeleteEndpoint("eu-west-1", "closed"))

    def test_hyperpod_scales_the_deployment_and_records_it_on_the_inference_config(self):
        # Round 19: the operator applies spec.replicas only at creation and leaves a direct scale alone.
        w = workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "hp-euc1", "namespace": "llm", "deployment": "gemma",
                             "url": "https://h/v1", "auth": "sigv4:execute-api", "hyperpod": True},
            "eu-north-1": {"kind": "eks", "cluster": "hp-eun1", "namespace": "llm", "deployment": "gemma",
                           "url": "https://h2/v1", "auth": "sigv4:execute-api", "hyperpod": True, "min": 0}}})
        fc = FakeCluster(); eks._clusters[("eu-north-1", "hp-eun1", None)] = fc
        fc.put(deployment(replicas=0, ready=0))
        fc.put({"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject", "metadata": {"name": "gemma-scaled-object", "namespace": "llm"},
                "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "gemma"}}})
        eks.apply(w, w.endpoints["eu-north-1"], SetMinCapacity("eu-north-1", 1, "pre-warm"))
        self.assertIn(("scale", "llm", "gemma", 1), fc.calls)
        self.assertIn(("request", "PATCH", "/apis/inference.sagemaker.aws.amazon.com/v1/namespaces/llm/inferenceendpointconfigs/gemma/scale",
                       '{"spec": {"replicas": 1}}'), fc.calls)
        self.assertIn(("patch", "ScaledObject", "gemma-scaled-object",
                       '{"metadata": {"annotations": {"autoscaling.keda.sh/paused-replicas": "1"}}}'), fc.calls)
        eks.apply(w, w.endpoints["eu-north-1"], SetMinCapacity("eu-north-1", 0, "release"))
        self.assertIn(("patch", "ScaledObject", "gemma-scaled-object",
                       '{"metadata": {"annotations": {"autoscaling.keda.sh/paused-replicas": null}}}'), fc.calls)


class Concurrency(Fixture):
    def test_running_plus_waiting_per_ready_replica(self):
        class CW:
            calls = []

            def get_metric_data(self, **kw):
                self.calls.append(kw)
                expr = kw["MetricDataQueries"][0]["Expression"]
                # One series per pod (GROUP BY PodName), two periods each: pod a running 6,4; pod b running 2,2.
                if "running" in expr:
                    return {"MetricDataResults": [{"Id": "m", "Label": "a", "Values": [6.0, 4.0]}, {"Id": "m", "Label": "b", "Values": [2.0, 2.0]}]}
                return {"MetricDataResults": [{"Id": "m", "Label": "a", "Values": [2.0, 0.0]}, {"Id": "m", "Label": "b", "Values": []}]}
        cw = CW()
        c = eks.concurrency(self.w, self.w.endpoints["eu-central-1"], ready=2, cloudwatch=cw)
        self.assertAlmostEqual(c, (5.0 + 2.0 + 1.0) / 2)  # per-pod averages summed, divided by ready replicas
        self.assertEqual(len(cw.calls), 2)  # one Metrics Insights query per GetMetricData call (API limit)
        self.assertTrue(all(len(k["MetricDataQueries"]) == 1 for k in cw.calls))
        exprs = [k["MetricDataQueries"][0]["Expression"] for k in cw.calls]
        self.assertTrue(all("ClusterName = 'ai-euc1'" in e and "Namespace = 'llm'" in e and "GROUP BY PodName" in e for e in exprs))
        self.assertIn('AVG("vllm:num_requests_running")', exprs[0])

    def test_no_replicas_or_no_data_is_unknown(self):
        class CW:
            def get_metric_data(self, **kw):
                return {"MetricDataResults": [{"Id": "m", "Values": []}]}
        self.assertIsNone(eks.concurrency(self.w, self.w.endpoints["eu-central-1"], ready=0, cloudwatch=CW()))
        self.assertIsNone(eks.concurrency(self.w, self.w.endpoints["eu-central-1"], ready=1, cloudwatch=CW()))


class EndToEnd(Fixture):
    """The controller's own logic on EKS observations: a stalled home spills to the cold Deployment."""

    def test_stall_prewarms_then_spills(self):
        w = self.w
        home = self.clusters["eu-central-1"]; cold = self.clusters["eu-north-1"]
        home.put(deployment(replicas=2, ready=1, status_replicas=2)); home.put(pod("gemma-a", node="n1")); home.put(pod("gemma-b", phase="Pending"))
        home.put(node("n1", "g6e.xlarge"))
        home.events.append({"type": "Warning", "reason": "InsufficientCapacityError", "lastTimestamp": iso(NOW - 30),
                            "involvedObject": {"kind": "Pod", "name": "gemma-b"}, "message": "ICE"})
        cold.put(deployment(replicas=0, ready=0))
        obs = {r: eks.observe(w, ep, NOW) for r, ep in w.endpoints.items()}
        self.assertTrue(obs["eu-central-1"].ice_failure)
        state, acts = step(w, None, obs, NOW)
        self.assertEqual(state["phase"], "HUNTING")
        self.assertIn(SetMinCapacity("eu-north-1", 1, "pre-warm for spill"), acts)
        for a in acts:
            if isinstance(a, SetMinCapacity):
                eks.apply(w, w.endpoints[a.region], a)
        self.assertEqual(cold.objects[("Deployment", "llm", "gemma")]["spec"]["replicas"], 1)
        cold.objects[("Deployment", "llm", "gemma")]["status"] = {"replicas": 1, "readyReplicas": 1, "updatedReplicas": 1}
        cold.put(pod("gemma-z", node="n9")); cold.put(node("n9", "g6.xlarge"))
        obs = {r: eks.observe(w, ep, NOW + 60) for r, ep in w.endpoints.items()}
        state, acts = step(w, state, obs, NOW + 60)
        self.assertEqual(state["phase"], "SPILLING")
        self.assertEqual(state["overflow"], "eu-north-1")
        # No vLLM metrics scraped yet (concurrency None): the stall-opened spill still moves traffic, in
        # the ramp's fixed steps, instead of publishing 0% to the overflow.
        self.assertIsNone(state["utilization"])
        self.assertEqual(state["weights"]["eu-north-1"], w.settings["ramp"][0])
        state, acts = step(w, state, obs, NOW + 120)  # home still stalled: next ramp step
        self.assertEqual(state["weights"]["eu-north-1"], w.settings["ramp"][1])


class Config(unittest.TestCase):
    def test_eks_endpoint_fields(self):
        w = workload()
        ep = w.endpoints["eu-central-1"]
        self.assertEqual(ep.kind, "eks")
        self.assertTrue(ep.warm)
        self.assertEqual(ep.eks.sigv4_service, "vpc-lattice-svcs")
        self.assertFalse(w.endpoints["eu-north-1"].warm)      # min 0: cold
        self.assertTrue(w.endpoints["eu-west-1"].on_demand)
        self.assertIsNone(w.endpoints["eu-north-1"].eks.sigv4_service)

    def test_eks_errors(self):
        bad = {"workloads": [{"id": "x", "home": "eu-central-1", "allowed_regions": ["eu-central-1", "eu-north-1"],
                              "endpoints": {"eu-central-1": {"kind": "eks", "cluster": "c", "deployment": "Bad_Name",
                                                             "url": "http://plain", "auth": "basic", "bogus": 1},
                                            "eu-north-1": {"kind": "eks", "cluster": "c", "deployment": "d",
                                                           "url": "https://h", "auth": "none", "on_demand": True}}}]}
        with self.assertRaises(ConfigError) as cm:
            parse_config(bad, {})
        msg = str(cm.exception)
        for needle in ("unknown key 'bogus'", "not a Kubernetes name", "must start with https://",
                       "auth must be", "need a [workloads.eks_blueprint]"):
            self.assertIn(needle, msg)

    def test_routing_target(self):
        t = eks.target(workload().endpoints["eu-central-1"])
        self.assertEqual(t, {"kind": "eks", "url": "https://gemma.euc1.example/v1/chat/completions",
                             "auth": "sigv4:vpc-lattice-svcs", "endpoint": "gemma"})


class K8sClient(unittest.TestCase):
    def test_resource_paths(self):
        self.assertEqual(k8s.resource_path("apps/v1", "Deployment", "llm", "gemma", "scale"),
                         "/apis/apps/v1/namespaces/llm/deployments/gemma/scale")
        self.assertEqual(k8s.resource_path("v1", "Pod", "llm"), "/api/v1/namespaces/llm/pods")
        self.assertEqual(k8s.resource_path("karpenter.sh/v1", "NodePool", None, "gpu"), "/apis/karpenter.sh/v1/nodepools/gpu")
        self.assertEqual(k8s.resource_path("v1", "Node", "ignored", "n1"), "/api/v1/nodes/n1")

    def test_requests_carry_the_token_and_patch_types(self):
        seen = []

        class Resp:
            def __init__(self, body): self.body = body
            def read(self): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout):
            seen.append((req.get_method(), req.full_url, dict(req.header_items()), req.data))
            return Resp(b'{"items": []}')
        info = k8s.ClusterInfo("c", "eu-central-1", "https://api.example", "-----BEGIN CERTIFICATE-----\n", "arn")
        c = k8s.Cluster(info, lambda: "k8s-aws-v1.tok", opener=opener)
        c.scale("llm", "gemma", 3)
        c.list("v1", "Pod", "llm", labelSelector="app=gemma")
        c.apply({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "s", "namespace": "llm"}})
        m, url, headers, data = seen[0]
        self.assertEqual((m, url), ("PATCH", "https://api.example/apis/apps/v1/namespaces/llm/deployments/gemma/scale"))
        self.assertEqual(headers["Authorization"], "Bearer k8s-aws-v1.tok")
        self.assertEqual(headers["Content-type"], "application/merge-patch+json")
        self.assertEqual(json.loads(data), {"spec": {"replicas": 3}})
        self.assertIn("labelSelector=app%3Dgemma", seen[1][1])
        self.assertEqual(seen[2][2]["Content-type"], "application/apply-patch+yaml")
        self.assertIn("fieldManager=xr-overflow", seen[2][1])

    def test_not_found_is_none_and_errors_raise(self):
        import urllib.error

        def opener(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)
        info = k8s.ClusterInfo("c", "eu-central-1", "https://api.example", "", "arn")
        c = k8s.Cluster(info, lambda: "t", opener=opener)
        self.assertIsNone(c.get("apps/v1", "Deployment", "llm", "x"))
        self.assertFalse(c.delete("apps/v1", "Deployment", "llm", "x"))

    def test_status_failure_body_is_an_error_not_an_object(self):
        """The API's Status body for a 404/403 must never be returned as if it were the object (round 23: the
        bare OpenerDirector had no error processor, so a missing on-demand Deployment came back as
        {"kind": "Status", "status": "Failure"} and observe crashed on status.get)."""
        class Resp:
            status = 404
            def read(self): return b'{"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": 404, "reason": "NotFound"}'
            def __enter__(self): return self
            def __exit__(self, *a): return False
        info = k8s.ClusterInfo("c", "eu-central-1", "https://api.example", "", "arn")
        c = k8s.Cluster(info, lambda: "t", opener=lambda req, timeout: Resp())
        self.assertIsNone(c.get("apps/v1", "Deployment", "llm", "x"))
        Resp.status = 403
        Resp.read = lambda self: b'{"kind": "Status", "status": "Failure", "code": 403, "reason": "Forbidden"}'
        with self.assertRaises(k8s.ApiError) as cm:
            c.get("apps/v1", "Deployment", "llm", "x")
        self.assertEqual(cm.exception.status, 403)

    def test_real_opener_has_the_error_handlers(self):
        """The production opener must turn 4xx/5xx into HTTPError (so ApiError): urllib's bare OpenerDirector
        does not, and it must still have no file:, ftp: or redirect handlers."""
        import urllib.request
        info = k8s.ClusterInfo("c", "eu-central-1", "https://api.example", "", "arn")
        c = k8s.Cluster(info, lambda: "t")
        c._context = lambda: None
        kinds = {type(h) for h in c._build_opener().handlers}
        self.assertIn(urllib.request.HTTPErrorProcessor, kinds)
        self.assertIn(urllib.request.HTTPDefaultErrorHandler, kinds)
        self.assertIn(urllib.request.HTTPSHandler, kinds)
        self.assertFalse(kinds & {urllib.request.FileHandler, urllib.request.FTPHandler, urllib.request.HTTPRedirectHandler,
                                  urllib.request.HTTPHandler})


if __name__ == "__main__":
    unittest.main()


class AccessAndRbac(unittest.TestCase):
    @unittest.skipUnless(__import__("importlib.util").util.find_spec("yaml"), "k8s/rbac.yaml needs PyYAML to load")
    def test_rbac_renders_cluster_objects_once_and_namespace_objects_per_namespace(self):
        from xr_overflow import eks_access
        objs = eks_access.rbac_objects(["llm", "chat"])
        kinds = [(o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]) for o in objs]
        self.assertEqual(kinds.count(("ClusterRole", None, "xr-overflow-cluster-read")), 1)
        self.assertEqual(kinds.count(("ClusterRoleBinding", None, "xr-overflow-nodepools")), 1)
        self.assertIn(("Role", "llm", "xr-overflow-write"), kinds)
        self.assertIn(("Role", "chat", "xr-overflow-write"), kinds)
        self.assertIn(("RoleBinding", "chat", "xr-overflow-read"), kinds)
        write = next(o for o in objs if o["kind"] == "Role" and o["metadata"]["name"] == "xr-overflow-write")
        verbs = {r["resources"][0]: r["verbs"] for r in write["rules"]}
        self.assertIn("patch", verbs["deployments/scale"])
        self.assertIn("delete", verbs["deployments"])
        self.assertTrue(all(o["metadata"]["labels"]["xr.aws/managed-by"] == "xr-overflow" for o in objs))
        read_only_subjects = [s["name"] for o in objs if o["kind"] == "RoleBinding" and o["metadata"]["name"] == "xr-overflow-write"
                              for s in o["subjects"]]
        self.assertEqual(set(read_only_subjects), {"xr-overflow-controller"})  # the dry-run group cannot write

    def test_clusters_of_groups_endpoints_by_region_and_cluster(self):
        from xr_overflow import eks_access
        from xr_overflow.config import Config
        from types import MappingProxyType
        w = workload()
        cfg = Config(MappingProxyType({}), (w,), None, (), None)
        groups = eks_access.clusters_of(cfg)
        self.assertEqual(sorted(groups), [("eu-central-1", "ai-euc1"), ("eu-north-1", "ai-eun1"), ("eu-west-1", "ai-euw1")])


class ManifestPathTest(unittest.TestCase):
    def test_manifest_is_resolved_against_the_config_file_not_the_cwd(self):
        # Round 18: `cdk deploy` from infra/ validated the config and could not open a manifest given
        # relative to the config file at the repository root.
        import tempfile
        from xr_overflow.config import load_config
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "bp.yaml").write_text('{"apiVersion": "apps/v1", "kind": "Deployment", '
                                             '"metadata": {"name": "{name}", "namespace": "{namespace}"}}')  # JSON is YAML too
            (Path(d) / "c.toml").write_text(
                '[[workloads]]\nid = "w"\nhome = "eu-west-1"\nallowed_regions = ["eu-west-1", "eu-north-1"]\n'
                '[workloads.endpoints.eu-west-1]\nkind = "eks"\ncluster = "a"\nnamespace = "llm"\ndeployment = "m"\n'
                'url = "https://h/v1"\nauth = "none"\n'
                '[workloads.endpoints.eu-north-1]\nkind = "eks"\ncluster = "b"\nnamespace = "llm"\ndeployment = "m"\n'
                'url = "https://n/v1"\nauth = "none"\non_demand = true\n[workloads.eks_blueprint]\nmanifest = "bp.yaml"\n')
            cfg = load_config(str(Path(d) / "c.toml"), env={})
            w = cfg.workloads[0]
            self.assertEqual(w.eks_blueprint.manifest, "bp.yaml")  # the stack bundles it under this relative path
            self.assertEqual(w.eks_blueprint.path, str(Path(d) / "bp.yaml"))
            objs = eks.render_manifest(w, w.endpoints["eu-north-1"])
            self.assertEqual(objs[0]["metadata"]["name"], "m")
            # A path that leaves the config directory cannot be bundled under the same relative path (round 23).
            for bad in ("../bp.yaml", "/etc/bp.yaml", "x/../../bp.yaml"):
                (Path(d) / "c.toml").write_text((Path(d) / "c.toml").read_text().replace('manifest = "bp.yaml"', f'manifest = "{bad}"')
                                                .replace(f'manifest = "{bad}"', f'manifest = "{bad}"'))
                with self.assertRaises(ConfigError) as cm:
                    load_config(str(Path(d) / "c.toml"), env={})
                self.assertIn("inside the config file's directory", str(cm.exception))
                (Path(d) / "c.toml").write_text((Path(d) / "c.toml").read_text().replace(f'manifest = "{bad}"', 'manifest = "bp.yaml"'))


class HyperPodInstanceGroup(Fixture):
    """Round 22: a HyperPod standby whose GPU instance group sits at 0 until the controller pre-warms."""

    def _workload(self):
        return workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "hp-euc1", "namespace": "llm", "deployment": "gemma",
                             "url": "https://h/v1", "auth": "sigv4:sagemaker", "hyperpod": True},
            "eu-north-1": {"kind": "eks", "cluster": "hp-eun1", "namespace": "llm", "deployment": "gemma",
                           "url": "https://h2/v1", "auth": "sigv4:sagemaker", "hyperpod": True, "min": 0,
                           "hyperpod_cluster": "xr-hp", "hyperpod_instance_group": "gpu"}}})

    class FakeSageMaker:
        def __init__(self, target=0, events=()):
            self.target, self.events, self.updates = target, list(events), []

        def list_tags(self, ResourceArn):
            return {"Tags": [{"Key": k, "Value": v} for k, v in getattr(self, "tags", {}).items()]}

        def add_tags(self, ResourceArn, Tags):
            self.tags = {**getattr(self, "tags", {}), **{t["Key"]: t["Value"] for t in Tags}}

        def describe_cluster(self, ClusterName):
            return {"ClusterName": ClusterName, "ClusterStatus": "InService", "ClusterArn": "arn:aws:sagemaker:eu-north-1:111122223333:cluster/x",
                    "InstanceGroups": [
                {"InstanceGroupName": "system", "InstanceType": "ml.c5.2xlarge", "CurrentCount": 2, "TargetCount": 2,
                 "ExecutionRole": "arn:aws:iam::111122223333:role/hp", "ThreadsPerCore": 1, "Status": "InService",
                 "LifeCycleConfig": {"SourceS3Uri": "s3://b/", "OnCreate": "on_create.sh"}, "CurrentImageId": "ami-1"},
                {"InstanceGroupName": "gpu", "InstanceType": "ml.g5.xlarge", "CurrentCount": 0, "TargetCount": self.target,
                 "ExecutionRole": "arn:aws:iam::111122223333:role/hp", "ThreadsPerCore": 1, "Status": "InService",
                 "LifeCycleConfig": {"SourceS3Uri": "s3://b/", "OnCreate": "on_create.sh"},
                 "InstanceStorageConfigs": [{"EbsVolumeConfig": {"VolumeSizeInGB": 200}}]}]}

        def update_cluster(self, **kw):
            self.updates.append(kw)
            return {"ClusterArn": "arn"}

        def list_cluster_events(self, **kw):
            return {"Events": self.events}

        def describe_cluster_event(self, ClusterName, EventId):
            return {"EventDetails": {"EventMetadata": {"Instance": {"FailureMessage": "We currently do not have sufficient "
                    "capacity to launch new ml.g5.xlarge instances. Please try again."}}}}

    def test_config_requires_both_keys_and_hyperpod(self):
        from xr_overflow.config import parse_config, ConfigError
        base = {"workloads": [{"id": "w", "home": "eu-west-1", "allowed_regions": ["eu-west-1", "eu-north-1"], "endpoints": {
            "eu-west-1": {"kind": "eks", "cluster": "a", "namespace": "llm", "deployment": "m", "url": "https://h/v1", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "b", "namespace": "llm", "deployment": "m", "url": "https://n/v1", "auth": "none",
                           "min": 0, "hyperpod": True, "hyperpod_cluster": "xr-hp", "hyperpod_instance_group": "gpu"}}}]}
        cfg = parse_config(base, {})
        self.assertEqual(cfg.workloads[0].endpoints["eu-north-1"].eks.hyperpod_instance_group, "gpu")
        import copy
        bad = copy.deepcopy(base); del bad["workloads"][0]["endpoints"]["eu-north-1"]["hyperpod_cluster"]
        with self.assertRaises(ConfigError):
            parse_config(bad, {})
        bad = copy.deepcopy(base); bad["workloads"][0]["endpoints"]["eu-north-1"]["hyperpod"] = False
        with self.assertRaises(ConfigError):
            parse_config(bad, {})

    def test_prewarm_raises_the_group_then_the_deployment_and_release_lowers_it(self):
        w = self._workload(); ep = w.endpoints["eu-north-1"]
        fc = FakeCluster(); eks._clusters[("eu-north-1", "hp-eun1", None)] = fc
        fc.put(deployment(replicas=0, ready=0))
        sm = self.FakeSageMaker(target=0)
        eks._scale_instance_group(ep, 1, sagemaker=sm)
        self.assertEqual(len(sm.updates), 1)
        groups = {g["InstanceGroupName"]: g for g in sm.updates[0]["InstanceGroups"]}
        self.assertEqual(sm.updates[0]["ClusterName"], "xr-hp")
        self.assertEqual(groups["gpu"]["InstanceCount"], 1)
        self.assertEqual(groups["system"]["InstanceCount"], 2)  # every other group resent unchanged
        self.assertEqual(groups["gpu"]["InstanceStorageConfigs"][0]["EbsVolumeConfig"]["VolumeSizeInGB"], 200)
        for g in groups.values():  # only UpdateCluster's own fields go back
            self.assertNotIn("CurrentCount", g); self.assertNotIn("TargetCount", g); self.assertNotIn("Status", g)
            self.assertNotIn("CurrentImageId", g)
        sm = self.FakeSageMaker(target=1)
        eks._scale_instance_group(ep, 1, sagemaker=sm)
        self.assertEqual(sm.updates, [])  # already there: no call
        eks._scale_instance_group(ep, 0, sagemaker=sm)
        self.assertEqual({g["InstanceGroupName"]: g["InstanceCount"] for g in sm.updates[0]["InstanceGroups"]}, {"system": 2, "gpu": 0})

    def test_unknown_group_or_api_error_is_logged_not_raised(self):
        w = self._workload(); ep = w.endpoints["eu-north-1"]

        class Broken:
            def describe_cluster(self, **kw):
                raise RuntimeError("ValidationException")
        with self.assertLogs("xr_overflow.eks", level="WARNING") as logs:
            eks._scale_instance_group(ep, 1, sagemaker=Broken(), workload="llm")  # no exception
        # The failure is a failed action line, which the dashboard's Decisions tab lists (round 22).
        self.assertIn("workload=llm region=eu-north-1 action failed: ScaleInstanceGroup(", logs.output[0])

    def test_described_kubernetes_config_is_folded_for_update(self):
        """DescribeCluster returns KubernetesConfig as Current*/Desired* pairs that UpdateCluster rejects (round 24)."""
        g = {"InstanceGroupName": "gpu", "InstanceType": "ml.g5.xlarge", "TargetCount": 1, "ExecutionRole": "r",
             "KubernetesConfig": {"CurrentLabels": {}, "DesiredLabels": {"a": "b"}, "CurrentTaints": [],
                                  "DesiredTaints": [{"Key": "xr/gpu", "Value": "model", "Effect": "NoSchedule"}]}}
        spec = eks._group_spec(g, 0)
        self.assertEqual(spec["KubernetesConfig"], {"Labels": {"a": "b"}, "Taints": [{"Key": "xr/gpu", "Value": "model", "Effect": "NoSchedule"}]})
        self.assertEqual((spec["InstanceCount"], "TargetCount" in spec), (0, False))
        g["KubernetesConfig"] = {"CurrentLabels": {}, "DesiredLabels": {}, "CurrentTaints": [], "DesiredTaints": []}
        self.assertNotIn("KubernetesConfig", eks._group_spec(g, 2))
        g["KubernetesConfig"] = {"Taints": [{"Key": "k", "Effect": "NoSchedule"}]}  # already the update shape
        self.assertEqual(eks._group_spec(g, 2)["KubernetesConfig"], {"Taints": [{"Key": "k", "Effect": "NoSchedule"}]})
        # A flexible group (InstanceRequirements, several types in priority order) is described the same way.
        flex = {"InstanceGroupName": "gpu", "TargetCount": 1, "ExecutionRole": "r",
                "InstanceRequirements": {"CurrentInstanceTypes": ["ml.g6.xlarge"], "DesiredInstanceTypes": ["ml.g6e.xlarge", "ml.g6.xlarge"]},
                "InstanceTypeDetails": [{"InstanceType": "ml.g6.xlarge", "CurrentCount": 1}]}
        spec = eks._group_spec(flex, 2)
        self.assertEqual(spec["InstanceRequirements"], {"InstanceTypes": ["ml.g6e.xlarge", "ml.g6.xlarge"]})
        self.assertNotIn("InstanceType", spec)
        self.assertNotIn("InstanceTypeDetails", spec)

    def test_hyperpod_capacity_failure_counts_as_ice(self):
        w = self._workload(); ep = w.endpoints["eu-north-1"]
        sm = self.FakeSageMaker(events=[{"EventId": "e1", "EventLevel": "Error", "ResourceType": "Instance",
                                         "Description": "Failed to provision EC2 Instance in Cluster xr-hp and InstanceGroup gpu"}])
        ice, reason = eks._hyperpod_capacity_events(ep, NOW, 300, sagemaker=sm)
        self.assertTrue(ice); self.assertIn("sufficient capacity", reason)
        sm = self.FakeSageMaker(events=[{"EventId": "e2", "EventLevel": "Info", "ResourceType": "Instance",
                                         "Description": "Instance creation started successfully"}])
        self.assertEqual(eks._hyperpod_capacity_events(ep, NOW, 300, sagemaker=sm), (False, None))


class S3Weights(Fixture):
    """[workloads.eks_blueprint] model / model_s3: {model} in the template, and with S3 an init container that
    copies the prefix into an emptyDir before vLLM starts."""

    @NEEDS_YAML
    def test_reference_blueprint_runs_as_non_root(self):
        w = workload(extra={"eks_blueprint": {"manifest": "k8s/vllm.yaml", "model": "Qwen/Qwen2.5-7B-Instruct"}})
        pod = next(o for o in eks.render_manifest(w, w.endpoints["eu-north-1"]) if o["kind"] == "Deployment")["spec"]["template"]["spec"]
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        c = pod["containers"][0]["securityContext"]
        self.assertFalse(c["allowPrivilegeEscalation"])
        self.assertTrue(c["readOnlyRootFilesystem"])
        self.assertEqual(c["capabilities"]["drop"], ["ALL"])

    @NEEDS_YAML
    def test_hugging_face_id_fills_model(self):
        w = workload(extra={"eks_blueprint": {"manifest": "k8s/vllm.yaml", "model": "Qwen/Qwen2.5-7B-Instruct"}})
        objs = eks.render_manifest(w, w.endpoints["eu-north-1"])
        dep = next(o for o in objs if o["kind"] == "Deployment")
        args = dep["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertEqual(args[args.index("--model") + 1], "Qwen/Qwen2.5-7B-Instruct")
        self.assertNotIn("initContainers", dep["spec"]["template"]["spec"])

    @NEEDS_YAML
    def test_s3_prefix_adds_the_init_container(self):
        w = workload(extra={"eks_blueprint": {"manifest": "k8s/vllm.yaml", "model_s3": "s3://my-models-{region}/qwen/v7/"}})
        self.assertEqual(w.eks_blueprint.s3_source("eu-north-1"), "s3://my-models-eu-north-1/qwen/v7/")
        objs = eks.render_manifest(w, w.endpoints["eu-north-1"])
        pod = next(o for o in objs if o["kind"] == "Deployment")["spec"]["template"]["spec"]
        args = pod["containers"][0]["args"]
        self.assertEqual(args[args.index("--model") + 1], "/models")
        init = pod["initContainers"][0]
        self.assertEqual(init["name"], "model-weights")
        self.assertEqual(init["command"][:2], ["sh", "-c"])
        self.assertIn("preferred_transfer_client crt", init["command"][2])
        self.assertIn("preferred_transfer_client classic", init["command"][2])   # second try names the cause
        self.assertIn('aws s3 sync "$XR_MODEL_SOURCE" "$XR_MODEL_PATH"', init["command"][2])   # values are not shell text
        self.assertEqual({e["name"]: e["value"] for e in init["env"]},
                         {"XR_MODEL_SOURCE": "s3://my-models-eu-north-1/qwen/v7/", "XR_MODEL_PATH": "/models", "HOME": "/tmp"})  # nosec B108 - expected manifest value
        self.assertTrue(init["securityContext"]["runAsNonRoot"])   # PCSR review: no container runs as root
        self.assertFalse(init["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(init["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertIn({"name": "model-weights", "mountPath": "/models"}, pod["containers"][0]["volumeMounts"])
        self.assertIn({"name": "model-weights", "emptyDir": {}}, pod["volumes"])
        self.assertEqual(pod["serviceAccountName"], "model-reader")
        # Rendering twice (the Spot twin) does not double the init container or the mounts.
        objs = eks.render_manifest(w, w.endpoints["eu-north-1"], name="gemma-spot", capacity_types=("spot",))
        pod = next(o for o in objs if o["kind"] == "Deployment")["spec"]["template"]["spec"]
        self.assertEqual(len(pod["initContainers"]), 1)

    def test_validation(self):
        for bad, msg in (({"model_s3": "https://x"}, "s3://bucket/prefix"), ({"model": "a", "model_s3": "s3://b/p"}, "not both"),
                         ({"model_s3": "s3://b/p", "model_path": "models"}, "absolute path")):
            with self.assertRaises(ConfigError) as cm:
                workload(extra={"eks_blueprint": {"manifest": "k8s/vllm.yaml", **bad}})
            self.assertIn(msg, str(cm.exception))


class SpotSplit(Fixture):
    """Round 24: a share of a Region's copies on Spot. EKS: a second Deployment pinned to Spot nodes; HyperPod: a
    second instance group with CapacityRequirements Spot. The controller sees one Region; Spot copies that do
    not come are moved to On-Demand by the per-poll fallback."""

    def spot_workload(self, fraction=0.5, **extra_ep):
        self.w = workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "ai-euc1", "namespace": "llm", "deployment": "gemma",
                             "url": "https://gemma.euc1.example/v1/chat/completions", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "ai-eun1", "namespace": "llm", "deployment": "gemma",
                           "url": "https://gemma.eun1.example/v1/chat/completions", "auth": "none", "min": 0,
                           "spot_fraction": fraction, **extra_ep},
            "eu-west-1": {"kind": "eks", "cluster": "ai-euw1", "namespace": "llm", "deployment": "gemma",
                          "url": "https://gemma.euw1.example/v1/chat/completions", "auth": "none", "on_demand": True,
                          "spot_fraction": fraction}}})
        for region, ep in self.w.endpoints.items():
            eks._clusters[(region, ep.eks.cluster, None)] = self.clusters[region]
        return self.w

    def test_split_rule(self):
        e = self.spot_workload(0.5).endpoints["eu-north-1"].eks
        self.assertEqual([e.split(n) for n in (0, 1, 2, 3, 4)], [(0, 0), (1, 0), (1, 1), (2, 1), (2, 2)])
        self.assertEqual(self.spot_workload(1.0).endpoints["eu-north-1"].eks.split(3), (0, 3))
        self.assertEqual(self.spot_workload(0.25).endpoints["eu-north-1"].eks.split(3), (3, 0))
        self.assertEqual(e.spot_name, "gemma-spot")

    def test_config_rules(self):
        for bad, needle in (({"spot_fraction": 1.5}, "between 0 and 1"), ({"spot_fraction": "half"}, "between 0 and 1"),
                            ({"spot_deployment": "gemma"}, "must differ"), ({"spot_fallback_minutes": 0}, ">= 0.5"),
                            ({"capacity_reservation": "odcr-1"}, "cr-...")):
            with self.assertRaises(ConfigError) as cm:
                self.spot_workload(0.5, **bad)
            self.assertIn(needle, str(cm.exception))
        with self.assertRaises(ConfigError) as cm:
            workload(extra={"endpoints": {"eu-central-1": {"kind": "eks", "cluster": "a", "namespace": "llm", "deployment": "m",
                                                           "url": "https://h/v1", "auth": "none"},
                                          "eu-north-1": {"kind": "eks", "cluster": "b", "namespace": "llm", "deployment": "m",
                                                         "url": "https://n/v1", "auth": "sigv4:sagemaker", "hyperpod": True,
                                                         "min": 0, "spot_fraction": 0.5}}})
        self.assertIn("needs hyperpod_spot_instance_group", str(cm.exception))

    def test_observe_sums_both_deployments_and_reports_capacity_mix(self):
        self.spot_workload(0.5)
        fc = self.clusters["eu-north-1"]
        fc.put(deployment("gemma", replicas=1, ready=1)); fc.put(deployment("gemma-spot", replicas=2, ready=1))
        fc.put(pod("gemma-a", node="n1")); fc.put(pod("spot-a", node="n2", app="gemma-spot"))
        fc.put(pod("spot-b", phase="Pending", app="gemma-spot"))
        n1, n2 = node("n1", "g6e.xlarge"), node("n2", "g6.xlarge")
        n1["metadata"]["labels"][eks.CAPACITY_TYPE_LABEL] = "reserved"
        n2["metadata"]["labels"][eks.CAPACITY_TYPE_LABEL] = "spot"
        fc.put(n1); fc.put(n2)
        o = eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW)
        self.assertEqual((o.desired, o.current, o.creating), (3, 2, True))
        self.assertEqual(o.capacity_mix, (("reserved", 1), ("spot", 1)))
        self.assertEqual(o.instance_mix, (("g6.xlarge", 1), ("g6e.xlarge", 1)))

    def test_spot_ice_is_not_the_regions_ice(self):
        self.spot_workload(0.5)
        fc = self.clusters["eu-north-1"]
        fc.put(deployment("gemma", replicas=1, ready=1)); fc.put(deployment("gemma-spot", replicas=1, ready=0))
        fc.put(pod("gemma-a", node="n1")); fc.put(node("n1", "g6e.xlarge"))
        fc.put(pod("spot-a", phase="Pending", app="gemma-spot"))
        fc.events.append({"type": "Warning", "reason": "FailedScheduling", "lastTimestamp": iso(NOW - 30),
                          "involvedObject": {"kind": "Pod", "name": "spot-a"},
                          "message": "InsufficientInstanceCapacity for g6.xlarge spot"})
        o = eks.observe(self.w, self.w.endpoints["eu-north-1"], NOW)
        self.assertFalse(o.ice_failure)
        self.assertTrue(o.serving)

    @NEEDS_YAML
    def test_scale_splits_and_creates_the_spot_twin_pinned_to_spot(self):
        self.spot_workload(0.5)
        fc = self.clusters["eu-west-1"]
        fc.put(deployment("gemma", replicas=1, ready=1, labels={eks.LABEL_MANAGED: eks.MANAGED_VALUE, eks.LABEL_WORKLOAD: "llm"}))
        eks.apply(self.w, self.w.endpoints["eu-west-1"], SetInstanceCount("eu-west-1", 4, "demand"))
        self.assertEqual(fc.objects[("Deployment", "llm", "gemma")]["spec"]["replicas"], 2)
        spot = fc.objects[("Deployment", "llm", "gemma-spot")]
        self.assertEqual(spot["spec"]["replicas"], 2)
        self.assertEqual(spot["metadata"]["labels"][eks.LABEL_MANAGED], eks.MANAGED_VALUE)
        terms = spot["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual(terms[0]["matchExpressions"][-1], {"key": eks.CAPACITY_TYPE_LABEL, "operator": "In", "values": ["spot"]})
        # The On-Demand half is pinned too: without it Karpenter hands its pods the cheapest capacity, Spot (round 24).
        eks.apply(self.w, self.w.endpoints["eu-west-1"], DeleteEndpoint("eu-west-1", "reset"))
        eks.apply(self.w, self.w.endpoints["eu-west-1"], CreateEndpoint("eu-west-1", "create"))
        od = fc.objects[("Deployment", "llm", "gemma")]
        od_terms = od["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual(od_terms[0]["matchExpressions"][-1]["values"], ["reserved", "on-demand"])
        od["metadata"]["labels"].update({eks.LABEL_MANAGED: eks.MANAGED_VALUE, eks.LABEL_WORKLOAD: "llm"})
        eks.apply(self.w, self.w.endpoints["eu-west-1"], SetInstanceCount("eu-west-1", 4, "demand"))
        spot = fc.objects[("Deployment", "llm", "gemma-spot")]
        # The twin exists now: a later count only scales it. A single copy is On-Demand.
        eks.apply(self.w, self.w.endpoints["eu-west-1"], SetInstanceCount("eu-west-1", 1, "demand"))
        self.assertEqual((fc.objects[("Deployment", "llm", "gemma")]["spec"]["replicas"], spot["spec"]["replicas"]), (1, 0))
        # Release deletes both.
        eks.apply(self.w, self.w.endpoints["eu-west-1"], DeleteEndpoint("eu-west-1", "closed"))
        self.assertNotIn(("Deployment", "llm", "gemma"), fc.objects)
        self.assertNotIn(("Deployment", "llm", "gemma-spot"), fc.objects)

    def test_spot_fallback_moves_pending_spot_copies_to_on_demand(self):
        self.spot_workload(0.5, spot_fallback_minutes=2)
        fc = self.clusters["eu-north-1"]
        fc.put(deployment("gemma", replicas=2, ready=2)); fc.put(deployment("gemma-spot", replicas=2, ready=0))
        young = pod("spot-a", phase="Pending", app="gemma-spot"); young["metadata"]["creationTimestamp"] = iso(NOW - 30)
        old = pod("spot-b", phase="Pending", app="gemma-spot"); old["metadata"]["creationTimestamp"] = iso(NOW - 300)
        fc.put(young); fc.put(old)
        ep = self.w.endpoints["eu-north-1"]
        self.assertIn("SpotFallback(spot=2->1", eks.spot_fallback(self.w, ep, NOW, dry_run=True))  # dry run: said, not done
        self.assertEqual(fc.objects[("Deployment", "llm", "gemma-spot")]["spec"]["replicas"], 2)
        line = eks.spot_fallback(self.w, ep, NOW, dry_run=False)
        self.assertIn("SpotFallback(spot=2->1, on_demand=2->3", line)
        self.assertEqual(fc.objects[("Deployment", "llm", "gemma-spot")]["spec"]["replicas"], 1)
        self.assertEqual(fc.objects[("Deployment", "llm", "gemma")]["spec"]["replicas"], 3)
        del fc.objects[("Pod", "llm", "spot-b")]  # the ReplicaSet removes an unready pod first
        self.assertIsNone(eks.spot_fallback(self.w, ep, NOW, dry_run=False))  # the young one gets its time

    def test_spot_retry_adds_a_spot_copy_then_releases_on_demand(self):
        """After a fallback the Region sits below its Spot share; spot_retry_minutes later one Spot copy is added
        with On-Demand kept (the probe), the clock restarts, and only once that copy serves does one On-Demand copy
        go. A probe that stays Pending is dropped by the fallback with On-Demand untouched (round 25: the old swap
        killed the On-Demand copy first and the Region sat a copy short through the whole model load). Per Region,
        from markers on the twin, so a controller restart does not forget."""
        self.spot_workload(0.5, spot_fallback_minutes=2, spot_retry_minutes=10)
        fc = self.clusters["eu-north-1"]
        ep = self.w.endpoints["eu-north-1"]
        fc.put(deployment("gemma", replicas=2, ready=2)); fc.put(deployment("gemma-spot", replicas=2, ready=0))
        old = pod("spot-b", phase="Pending", app="gemma-spot"); old["metadata"]["creationTimestamp"] = iso(NOW - 300)
        fc.put(old)
        self.assertIn("SpotFallback(spot=2->1", eks.spot_fallback(self.w, ep, NOW, dry_run=False))
        spot = fc.objects[("Deployment", "llm", "gemma-spot")]
        od = fc.objects[("Deployment", "llm", "gemma")]
        self.assertEqual(spot["metadata"]["annotations"][eks.FALLBACK_AT], str(int(NOW)))
        del fc.objects[("Pod", "llm", "spot-b")]
        spot["status"]["readyReplicas"] = 1                                  # the remaining Spot copy serves: 3 OD + 1 Spot
        # Too early: nothing. (The On-Demand side was raised to 3 by the fallback.)
        self.assertIsNone(eks.spot_fallback(self.w, ep, NOW + 5 * 60, dry_run=False))
        # Share says 2/2 for 4 copies; at 10 min one Spot copy is added, On-Demand kept.
        line = eks.spot_fallback(self.w, ep, NOW + 10 * 60, dry_run=False)
        self.assertIn("SpotRetry(spot=1->2, on_demand=3 kept", line)
        self.assertEqual((spot["spec"]["replicas"], od["spec"]["replicas"]), (2, 3))
        self.assertEqual(spot["metadata"]["annotations"][eks.FALLBACK_AT], str(int(NOW + 10 * 60)))
        self.assertEqual(spot["metadata"]["annotations"][eks.RETRY_AT], str(int(NOW + 10 * 60)))
        # The probe is not the Region's copy until it serves: the observation counts 4 desired, not 5.
        od["status"]["readyReplicas"] = 3
        obs = eks.observe(self.w, ep, NOW + 10 * 60)
        self.assertEqual((obs.desired, obs.current), (4, 4))
        # Probe Pending, young: nothing yet.
        probe = pod("spot-c", phase="Pending", app="gemma-spot"); probe["metadata"]["creationTimestamp"] = iso(NOW + 10 * 60)
        fc.put(probe)
        self.assertIsNone(eks.spot_fallback(self.w, ep, NOW + 11 * 60, dry_run=False))
        # Probe ready: the On-Demand copy it stands in for is released; marker gone.
        spot["status"]["readyReplicas"] = 2; del fc.objects[("Pod", "llm", "spot-c")]
        line = eks.spot_fallback(self.w, ep, NOW + 13 * 60, dry_run=False)
        self.assertIn("SpotRetry(spot=2 serving, on_demand=3->2", line)
        self.assertEqual((spot["spec"]["replicas"], od["spec"]["replicas"]), (2, 2))
        self.assertIsNone(spot["metadata"]["annotations"].get(eks.RETRY_AT))
        # At the share: no further retry even much later.
        self.assertIsNone(eks.spot_fallback(self.w, ep, NOW + 60 * 60, dry_run=False))

        # A probe that stays Pending: the fallback drops it and leaves On-Demand alone.
        od["spec"]["replicas"] = 3; spot["spec"]["replicas"] = 1; spot["status"]["readyReplicas"] = 1
        spot["metadata"]["annotations"][eks.FALLBACK_AT] = str(int(NOW))
        self.assertIn("SpotRetry(spot=1->2, on_demand=3 kept", eks.spot_fallback(self.w, ep, NOW + 10 * 60, dry_run=False))
        probe = pod("spot-d", phase="Pending", app="gemma-spot"); probe["metadata"]["creationTimestamp"] = iso(NOW + 10 * 60)
        fc.put(probe)
        line = eks.spot_fallback(self.w, ep, NOW + 12 * 60, dry_run=False)
        self.assertIn("SpotFallback(spot=2->1, on_demand=3->3, reason='1 Spot copy pending for 2 min, retry dropped'", line)
        self.assertEqual((spot["spec"]["replicas"], od["spec"]["replicas"]), (1, 3))
        self.assertIsNone(spot["metadata"]["annotations"].get(eks.RETRY_AT))
        self.assertEqual(spot["metadata"]["annotations"][eks.FALLBACK_AT], str(int(NOW + 12 * 60)))
        # A SetInstanceCount in the middle of a probe supersedes it: the split is applied and the marker cleared.
        spot["metadata"]["annotations"][eks.RETRY_AT] = "1"
        eks._scale_split(self.w, fc, ep, 4)
        self.assertEqual((spot["spec"]["replicas"], od["spec"]["replicas"]), (2, 2))
        self.assertIsNone(spot["metadata"]["annotations"].get(eks.RETRY_AT))

        # spot_retry_minutes = 0: never.
        self.spot_workload(0.5, spot_fallback_minutes=2, spot_retry_minutes=0)
        fc = self.clusters["eu-north-1"]; eks._clusters[("eu-north-1", "ai-eun1", None)] = fc
        fc.put(deployment("gemma", replicas=3, ready=3)); sp = deployment("gemma-spot", replicas=1, ready=1)
        sp["metadata"]["annotations"] = {eks.FALLBACK_AT: str(int(NOW))}; fc.put(sp)
        self.assertIsNone(eks.spot_fallback(self.w, self.w.endpoints["eu-north-1"], NOW + 24 * 3600, dry_run=False))
        with self.assertRaises(ConfigError):
            self.spot_workload(0.5, spot_fallback_minutes=4, spot_retry_minutes=2)   # retry sooner than the fallback

    def test_hyperpod_spot_retry(self):
        w = workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "a", "namespace": "llm", "deployment": "m", "url": "https://h/v1", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "xr-hp-eks", "namespace": "llm", "deployment": "vllm-hp",
                           "url": "https://h2/v1", "auth": "sigv4:sagemaker", "hyperpod": True, "min": 0,
                           "hyperpod_cluster": "xr-hp", "hyperpod_instance_group": "gpu-od",
                           "hyperpod_spot_instance_group": "gpu-spot", "spot_fraction": 0.5, "spot_retry_minutes": 10}}})
        ep = w.endpoints["eu-north-1"]

        class SM(HyperPodInstanceGroup.FakeSageMaker):
            def __init__(self, od, spot, tags=None):
                super().__init__(); self.od, self.spot, self.tags = od, spot, dict(tags or {})

            def describe_cluster(self, ClusterName):
                d = super().describe_cluster(ClusterName); d["ClusterArn"] = "arn:c"
                g = d["InstanceGroups"][1]; g["InstanceGroupName"], g["TargetCount"], g["CurrentCount"] = "gpu-od", self.od, self.od
                d["InstanceGroups"].append(dict(g, InstanceGroupName="gpu-spot", TargetCount=self.spot, CurrentCount=self.spot,
                                               CapacityRequirements={"Spot": {}}))
                return d

            def list_tags(self, ResourceArn): return {"Tags": [{"Key": k, "Value": v} for k, v in self.tags.items()]}
            def add_tags(self, ResourceArn, Tags): self.tags.update({t["Key"]: t["Value"] for t in Tags})
            def delete_tags(self, ResourceArn, TagKeys): [self.tags.pop(k, None) for k in TagKeys]
        sm = SM(od=2, spot=0, tags={eks.FALLBACK_AT: str(int(NOW))})
        self.assertIsNone(eks._hyperpod_spot_retry(w, ep, NOW + 5 * 60, dry_run=False, sagemaker=sm))
        # Start: one Spot node asked for, the On-Demand group kept; both markers set.
        line = eks._hyperpod_spot_retry(w, ep, NOW + 10 * 60, dry_run=False, sagemaker=sm)
        self.assertIn("SpotRetry(spot=0->1, on_demand=2 kept", line)
        counts = {g["InstanceGroupName"]: g["InstanceCount"] for g in sm.updates[0]["InstanceGroups"]}
        self.assertEqual(counts, {"system": 2, "gpu-od": 2, "gpu-spot": 1})
        self.assertEqual(sm.tags[eks.FALLBACK_AT], str(int(NOW + 10 * 60)))
        self.assertEqual(sm.tags[eks.RETRY_AT], str(int(NOW + 10 * 60)))
        # Settle: the Spot node present (CurrentCount == TargetCount) releases one On-Demand node; marker gone.
        sm.od, sm.spot = 2, 1
        line = eks._hyperpod_spot_retry(w, ep, NOW + 12 * 60, dry_run=False, sagemaker=sm)
        self.assertIn("SpotRetry(spot=1 present, on_demand=2->1", line)
        counts = {g["InstanceGroupName"]: g["InstanceCount"] for g in sm.updates[1]["InstanceGroups"]}
        self.assertEqual(counts, {"system": 2, "gpu-od": 1, "gpu-spot": 1})
        self.assertNotIn(eks.RETRY_AT, sm.tags)
        self.assertIsNone(eks._hyperpod_spot_retry(w, ep, NOW + 10 * 60, dry_run=False, sagemaker=SM(od=1, spot=1)))  # at share, no tag
        # A probe the Spot pool cannot fill: the fallback drops it and leaves On-Demand alone.
        sm2 = SM(od=2, spot=0, tags={eks.FALLBACK_AT: str(int(NOW))})
        eks._hyperpod_spot_retry(w, ep, NOW + 10 * 60, dry_run=False, sagemaker=sm2)
        sm2.spot = 0
        orig = sm2.describe_cluster
        def short(ClusterName):
            d = orig(ClusterName); d["InstanceGroups"][-1]["TargetCount"] = 1; return d
        sm2.describe_cluster = short
        with patch.object(eks, "_hyperpod_capacity_events", return_value=(True, "InsufficientCapacity")):
            line = eks._hyperpod_spot_fallback(w, ep, NOW + 14 * 60, dry_run=False, sagemaker=sm2)
        self.assertIn("SpotFallback(spot=1->0, on_demand=2->2, reason='InsufficientCapacity; retry dropped'", line)
        counts = {g["InstanceGroupName"]: g["InstanceCount"] for g in sm2.updates[-1]["InstanceGroups"]}
        self.assertEqual(counts, {"system": 2, "gpu-od": 2, "gpu-spot": 0})
        self.assertNotIn(eks.RETRY_AT, sm2.tags)

    def test_hyperpod_split_and_fallback(self):
        w = workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "a", "namespace": "llm", "deployment": "m",
                             "url": "https://h/v1", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "xr-hp-eks", "namespace": "llm", "deployment": "vllm-hp",
                           "url": "https://h2/v1", "auth": "sigv4:sagemaker", "hyperpod": True, "min": 0,
                           "hyperpod_cluster": "xr-hp", "hyperpod_instance_group": "gpu-od",
                           "hyperpod_spot_instance_group": "gpu-spot", "spot_fraction": 0.5}}})
        ep = w.endpoints["eu-north-1"]

        class SM(HyperPodInstanceGroup.FakeSageMaker):
            def __init__(self, od=0, spot=0, spot_current=0, events=()):
                super().__init__(events=events); self.od, self.spot, self.spot_current = od, spot, spot_current

            def describe_cluster(self, ClusterName):
                d = super().describe_cluster(ClusterName)
                g = d["InstanceGroups"][1]
                g["InstanceGroupName"], g["TargetCount"] = "gpu-od", self.od
                spot = dict(g, InstanceGroupName="gpu-spot", TargetCount=self.spot, CurrentCount=self.spot_current,
                            CapacityRequirements={"Spot": {}})
                d["InstanceGroups"].append(spot)
                return d
        sm = SM()
        eks._scale_instance_group(ep, 4, sagemaker=sm, workload="llm")
        counts = {g["InstanceGroupName"]: g["InstanceCount"] for g in sm.updates[0]["InstanceGroups"]}
        self.assertEqual(counts, {"system": 2, "gpu-od": 2, "gpu-spot": 2})
        self.assertEqual(sm.updates[0]["InstanceGroups"][2]["CapacityRequirements"], {"Spot": {}})  # re-sent as described
        # Spot group short with a capacity event on it: the shortfall goes to On-Demand, the total is kept.
        sm = SM(od=2, spot=2, spot_current=1, events=[{"EventId": "e1", "EventLevel": "Error", "ResourceType": "Instance",
                                                      "Description": "Failed to provision"}])
        line = eks._hyperpod_spot_fallback(w, ep, NOW, dry_run=False, sagemaker=sm)
        self.assertIn("SpotFallback(spot=2->1, on_demand=2->3", line)
        counts = {g["InstanceGroupName"]: g["InstanceCount"] for g in sm.updates[0]["InstanceGroups"]}
        self.assertEqual(counts, {"system": 2, "gpu-od": 3, "gpu-spot": 1})
        # A Spot quota at 0 denies the whole UpdateCluster: retried with everything On-Demand, reason logged.
        class QuotaSM(SM):
            def update_cluster(self, **kw):
                spot = next(g for g in kw["InstanceGroups"] if g["InstanceGroupName"] == "gpu-spot")
                if spot["InstanceCount"] > 0:
                    raise RuntimeError("ResourceLimitExceeded: ml.g5.xlarge for cluster spot instance usage is 0")
                return super().update_cluster(**kw)
        sm = QuotaSM()
        with self.assertLogs("xr_overflow.eks", level="WARNING") as logs:
            eks._scale_instance_group(ep, 2, sagemaker=sm, workload="llm")
        counts = {g["InstanceGroupName"]: g["InstanceCount"] for g in sm.updates[0]["InstanceGroups"]}
        self.assertEqual(counts, {"system": 2, "gpu-od": 2, "gpu-spot": 0})
        self.assertIn("SpotFallback(spot=1->0, on_demand=1->2, reason='quota", logs.output[0])
        # No event: a Spot node that is simply still coming is left alone.
        sm = SM(od=2, spot=2, spot_current=1)
        self.assertIsNone(eks._hyperpod_spot_fallback(w, ep, NOW, dry_run=False, sagemaker=sm))
        self.assertEqual(sm.updates, [])


class HyperPodPrepare(Fixture):
    """Round 24: a fresh HyperPod GPU node holds 14 pods and the cluster's helpers fill it before the model pod comes.
    `prepare-hyperpod` taints the controller's GPU groups; validate warns when the model does not tolerate it or the
    system nodes have no pod room left."""

    def hp_workload(self):
        return workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "a", "namespace": "llm", "deployment": "m",
                             "url": "https://h/v1", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "xr-hp-eks", "namespace": "llm", "deployment": "vllm-hp",
                           "url": "https://h2/v1", "auth": "sigv4:sagemaker", "hyperpod": True, "min": 0,
                           "hyperpod_cluster": "xr-hp", "hyperpod_instance_group": "gpu-od",
                           "hyperpod_spot_instance_group": "gpu-spot", "spot_fraction": 0.5}}})

    def test_prepare_taints_the_gpu_groups_once(self):
        w = self.hp_workload(); ep = w.endpoints["eu-north-1"]

        class SM(HyperPodInstanceGroup.FakeSageMaker):
            def describe_cluster(self, ClusterName):
                d = super().describe_cluster(ClusterName)
                g = d["InstanceGroups"][1]; g["InstanceGroupName"] = "gpu-od"
                d["InstanceGroups"].append(dict(g, InstanceGroupName="gpu-spot", CapacityRequirements={"Spot": {}},
                                               KubernetesConfig={"CurrentTaints": [], "DesiredTaints": [dict(eks.GPU_TAINT)],
                                                                 "CurrentLabels": {}, "DesiredLabels": {}}))
                return d
        sm = SM()
        lines = eks.prepare_hyperpod(ep, sagemaker=sm, dry_run=True)
        self.assertEqual(sm.updates, [])
        self.assertTrue(any("gpu-od: taint nvidia.com/gpu=model:NoSchedule added" in l for l in lines))
        self.assertTrue(any("gpu-spot: taint already set" in l for l in lines))
        eks.prepare_hyperpod(ep, sagemaker=sm)
        by = {g["InstanceGroupName"]: g for g in sm.updates[0]["InstanceGroups"]}
        self.assertEqual(by["gpu-od"]["KubernetesConfig"]["Taints"], [eks.GPU_TAINT])
        self.assertEqual(by["gpu-spot"]["KubernetesConfig"]["Taints"], [eks.GPU_TAINT])   # folded, not duplicated
        self.assertNotIn("KubernetesConfig", by["system"])
        self.assertEqual(by["gpu-od"]["InstanceCount"], 0)                                  # counts untouched

    def test_group_advice(self):
        w = self.hp_workload(); ep = w.endpoints["eu-north-1"]

        class SM(HyperPodInstanceGroup.FakeSageMaker):
            def describe_cluster(self, ClusterName):
                d = super().describe_cluster(ClusterName); d["NodeProvisioningMode"] = "Continuous"
                g = d["InstanceGroups"][1]; g["InstanceGroupName"] = "gpu-od"               # single type: advice
                d["InstanceGroups"].append({**g, "InstanceGroupName": "gpu-spot", "InstanceType": None,  # flexible + On-Demand: wrong kind
                                            "InstanceRequirements": {"CurrentInstanceTypes": [], "DesiredInstanceTypes": ["ml.g6e.xlarge", "ml.g5.xlarge"]}})
                return d
        msgs = eks.hyperpod_group_advice(ep, sagemaker=SM())
        self.assertTrue(any("gpu-od has one instance type (ml.g5.xlarge); a flexible group" in m for m in msgs))
        self.assertTrue(any("gpu-spot is On-Demand capacity but configured as the Spot group" in m for m in msgs))
        self.assertFalse(any("gpu-spot has one instance type" in m for m in msgs))

    def test_readiness_warns_on_missing_toleration_and_full_system_nodes(self):
        w = self.hp_workload(); ep = w.endpoints["eu-north-1"]
        fc = self.clusters["eu-north-1"]; eks._clusters[("eu-north-1", "xr-hp-eks", None)] = fc
        fc.put({"apiVersion": eks.HYPERPOD_API, "kind": eks.HYPERPOD_KIND, "metadata": {"name": "vllm-hp", "namespace": "llm"},
                "spec": {"replicas": 1, "kubernetes": {"tolerations": [{"key": "some.other/taint", "operator": "Exists"}]}}})
        sysnode = {"apiVersion": "v1", "kind": "Node", "metadata": {"name": "hp-sys-1", "labels": {eks.HP_GROUP_LABEL: "system"}},
                   "status": {"allocatable": {"pods": "14"}}}
        fc.put(sysnode)
        for i in range(14):
            fc.put({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": f"helper-{i}", "namespace": None, "labels": {}},
                    "spec": {"nodeName": "hp-sys-1"}, "status": {"phase": "Running"}})
        msgs = eks.hyperpod_readiness(ep, fc)
        self.assertTrue(any("no toleration for nvidia.com/gpu" in m for m in msgs))
        self.assertTrue(any("every non-GPU node is at its pod limit (hp-sys-1 14/14)" in m for m in msgs))
        # With the toleration and a second system node with room: quiet.
        fc.objects[(eks.HYPERPOD_KIND, "llm", "vllm-hp")]["spec"]["kubernetes"]["tolerations"].append({"key": eks.GPU_TAINT["Key"], "operator": "Exists", "effect": "NoSchedule"})
        fc.put({"apiVersion": "v1", "kind": "Node", "metadata": {"name": "hp-sys-2", "labels": {eks.HP_GROUP_LABEL: "system"}},
                "status": {"allocatable": {"pods": "14"}}})
        self.assertEqual(eks.hyperpod_readiness(ep, fc), [])


class ReservationUsage(Fixture):
    """Backlog item 3: the Region's reservation (EC2 for EKS, ML for a SageMaker endpoint) is read as (in use, total)
    for the dashboard and the metrics; an unreadable or ended reservation reads as None."""

    def test_ec2_reservation_usage(self):
        w = workload(extra={"endpoints": {
            "eu-central-1": {"kind": "eks", "cluster": "a", "namespace": "llm", "deployment": "m", "url": "https://h/v1", "auth": "none"},
            "eu-north-1": {"kind": "eks", "cluster": "ai-eun1", "namespace": "llm", "deployment": "gemma", "url": "https://n/v1",
                           "auth": "none", "min": 0, "capacity_reservation": "cr-0123456789abcdef0"}}})
        ep = w.endpoints["eu-north-1"]

        class EC2:
            def __init__(self, state="active", total=2, available=1): self.r = {"State": state, "TotalInstanceCount": total, "AvailableInstanceCount": available}
            def describe_capacity_reservations(self, CapacityReservationIds): return {"CapacityReservations": [self.r]}
        self.assertEqual(eks._reservation_usage(ep, ec2=EC2()), (1, 2))
        self.assertIsNone(eks._reservation_usage(ep, ec2=EC2(state="expired")))

        class Broken:
            def describe_capacity_reservations(self, **kw): raise RuntimeError("UnauthorizedOperation")
        self.assertIsNone(eks._reservation_usage(ep, ec2=Broken()))

    def test_ml_reservation_usage_from_describe_endpoint(self):
        from xr_overflow import aws
        pv = {"CapacityReservationConfig": {"MlReservationArn": "arn:x", "TotalInstanceCount": 3, "AvailableInstanceCount": 1}}
        self.assertEqual(aws._ml_reservation_usage(pv), (2, 3))
        self.assertIsNone(aws._ml_reservation_usage({}))
