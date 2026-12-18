# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Show what the controller would decide right now, without changing anything.

    python -m xr_overflow.plan config.toml [--table xr-overflow-state --table-region us-east-1]

Runs the same observation and decision code as the Lambda, with your credentials, and prints
what it sees in every Region and the actions it would take. It reads the stored state from the
table if you name one; it never writes to it and never calls SageMaker write APIs. Use it before
the first deploy, and any time you want to know why the controller did or did not spill.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from .config import load_config
from .controller import (ConfigureScaling, added_units, managed_units, CreateEndpoint, DeleteEndpoint, Metric, RegionObs, SetInstanceCount,
                         SetMinCapacity, step)


def describe(o: RegionObs) -> str:
    if not o.ok:
        return "cannot be observed (permissions? Region API?)"
    if not o.exists:
        return "does not exist"
    parts = ["serving" if o.serving else ("creating" if o.creating else "NOT serving"),
             f"copies/instances {o.current}/{o.desired}"]
    if o.concurrency is not None:
        parts.append(f"concurrency {o.concurrency:.1f} per copy")
    for flag, label in ((o.ice_failure, "capacity failure"), (o.quota_failure, "QUOTA failure"),
                        (o.metric_breach, "trigger past threshold"), (not o.version_ok, "model-version tag missing"),
                        (o.failed, "Failed")):
        if flag and label:
            parts.append(label)
    if o.instance_type:
        parts.append(o.instance_type)
    return ", ".join(parts)


def action_text(a) -> str:
    if isinstance(a, SetMinCapacity):
        return f"{a.region}: set min capacity to {a.min} ({a.reason})"
    if isinstance(a, CreateEndpoint):
        return f"{a.region}: CREATE on-demand endpoint ({a.reason})"
    if isinstance(a, DeleteEndpoint):
        return f"{a.region}: DELETE on-demand endpoint ({a.reason})"
    if isinstance(a, SetInstanceCount):
        return f"{a.region}: set instance count to {a.count} ({a.reason})"
    if isinstance(a, ConfigureScaling):
        return f"{a.region}: register autoscaling on the overflow"
    return str(a)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("config")
    ap.add_argument("--table", help="read the stored state from this table (read-only)")
    ap.add_argument("--table-region")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args(argv)
    from . import aws  # needs boto3
    cfg = load_config(a.config)
    store = aws.StateStore(a.table, a.table_region) if a.table else None
    report = []
    observed = {w.id: aws.observe(w, time.time()) for w in cfg.workloads}
    used = sum(managed_units(w, observed[w.id]) for w in cfg.workloads)
    budget = None if cfg.max_total_instances is None else cfg.max_total_instances - used
    if budget is not None:
        print(f"Instances the controller runs: {used} of max_total_instances {cfg.max_total_instances}")
    for w in cfg.workloads:
        now = time.time()
        state = store.load(w.id) if store else None
        obs = observed[w.id]
        new, acts = step(w, state, obs, now, budget=budget)
        if budget is not None:
            budget -= added_units(acts, obs)
        report.append({"workload": w.id, "phase_before": (state or {}).get("phase", "CLOSED (no stored state)"),
                       "phase_after": new["phase"], "reason": new["reason"], "weights": new["weights"],
                       "utilization": new.get("utilization"),
                       "regions": {r: describe(o) for r, o in obs.items()},
                       "actions": [action_text(x) for x in acts if not isinstance(x, Metric)]})
    if a.json:
        print(json.dumps(report, indent=2, default=str))
        return 0
    for r in report:
        print(f"\n== {r['workload']}: {r['phase_before']} -> {r['phase_after']} ({r['reason']})")
        home = next(w for w in cfg.workloads if w.id == r["workload"]).home
        if r["regions"][home] in ("does not exist", "cannot be observed (permissions? Region API?)"):
            print(f"   WARNING        the home endpoint in {home} {r['regions'][home]}: check the config")
        for region, text in r["regions"].items():
            print(f"   {region:15} {text}")
        if r["utilization"] is not None:
            print(f"   utilization    {r['utilization']:.2f} of home capacity")
        print(f"   weights        {r['weights']}")
        print("   would do       " + ("; ".join(r["actions"]) if r["actions"] else "nothing"))
    print("\nNothing was changed. The deployed controller repeats this every minute.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
