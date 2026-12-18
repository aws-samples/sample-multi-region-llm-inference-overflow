# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Handler write-ahead with a version check, against fakes (boto3 not needed)."""

import json
import os
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# The handler imports boto3 through aws.py; provide a stub so the test stays stdlib-only.
if "boto3" not in sys.modules:
    boto3 = types.ModuleType("boto3")
    boto3.__version__ = "stub"
    boto3.client = boto3.resource = lambda *a, **k: None
    botocore = types.ModuleType("botocore")
    botocore.__version__ = "stub"
    botocore_config = types.ModuleType("botocore.config")
    botocore_config.Config = lambda **k: None
    sys.modules.update({"boto3": boto3, "botocore": botocore, "botocore.config": botocore_config})

os.environ.setdefault("XR_CONFIG", str(ROOT / "config.example.toml"))
os.environ.setdefault("XR_TABLE", "t")

from xr_overflow import aws, handler  # noqa: E402
from xr_overflow.controller import RegionObs  # noqa: E402


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeTable:
    """DynamoDB put_item with ConditionExpression on version, enough for StateStore."""

    def __init__(self):
        self.items, self.writes = {}, 0

    def get_item(self, Key, **_):
        item = self.items.get(Key["workload_id"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item, ConditionExpression, ExpressionAttributeValues=None):
        cur = self.items.get(Item["workload_id"])
        if ExpressionAttributeValues:
            ok = cur is not None and cur.get("version") == ExpressionAttributeValues[":v"]
        else:
            ok = cur is None or "version" not in cur
        if not ok:
            raise ClientError("ConditionalCheckFailedException")
        self.items[Item["workload_id"]] = dict(Item)
        self.writes += 1


_REAL_STORE = aws.StateStore


def store_with(table):
    s = _REAL_STORE.__new__(_REAL_STORE)
    s._table = table
    return s


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.applied = []
        self.patches = [(aws, "StateStore", lambda *_a, **_k: store_with(self.table)),
                        (aws, "observe", lambda w, now: {r: RegionObs(desired=1, current=1) for r in w.endpoints}),
                        (aws, "apply", lambda w, acts, dry: self.applied.append(w.id) or []),
                        (aws, "emit_metrics", lambda *a, **k: None),
                        (aws, "emit_region_metrics", lambda *a, **k: None),
                        (handler, "_check_quotas_once", lambda: None)]
        self.saved = [(obj, name, getattr(obj, name)) for obj, name, _ in self.patches]
        for obj, name, value in self.patches:
            setattr(obj, name, value)

    def tearDown(self):
        for obj, name, value in self.saved:
            setattr(obj, name, value)

    def test_versions_increase_and_decisions_are_written_before_acting(self):
        handler.handler({}, None)
        handler.handler({}, None)
        item = self.table.items["chat-us"]
        self.assertEqual(item["version"], 2)
        self.assertEqual(json.loads(item["state"])["phase"], "CLOSED")
        self.assertEqual(self.applied.count("chat-us"), 2)

    def test_a_controller_that_loses_the_race_does_nothing(self):
        handler.handler({}, None)
        real_get = self.table.get_item

        def racing_get(Key, **kw):
            out = real_get(Key, **kw)
            if Key["workload_id"] == "chat-us":  # someone else writes right after we read
                self.table.items["chat-us"]["version"] += 1
            return out
        self.table.get_item = racing_get
        self.applied.clear()
        results = handler.handler({}, None)
        self.assertEqual(results["chat-us"], "SKIPPED")
        self.assertNotIn("chat-us", self.applied)  # no SageMaker change from the loser
        self.assertIn("chat-eu", self.applied)

    def test_instance_cap_is_shared_by_all_workloads(self):
        from dataclasses import replace
        from xr_overflow.controller import added_units
        actions = []
        aws.apply = lambda w, acts, dry: actions.append((w.id, added_units(acts, observe(w, 0)))) or []

        def observe(w, now):  # every home hits its quota at once; no fallback runs anything yet
            return {r: (RegionObs(desired=2, current=1, quota_failure=True) if r == w.home else
                        RegionObs(in_service=False, exists=False, managed=False)) for r in w.endpoints}
        aws.observe = observe
        real = handler._CONFIG
        try:
            handler._CONFIG = replace(real, max_total_instances=1)
            handler.handler({}, None)
            self.assertEqual(sum(n for _, n in actions), 1)   # one new unit for both workloads together
            actions.clear()
            handler._CONFIG = replace(real, max_total_instances=None)
            for wid in list(self.table.items):
                del self.table.items[wid]
            handler.handler({}, None)
            self.assertGreater(sum(n for _, n in actions), 1)  # without the cap both hunt
        finally:
            handler._CONFIG = real


if __name__ == "__main__":
    unittest.main()
