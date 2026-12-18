# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Lambda entry point. Run on an EventBridge schedule (rate(1 minute)) with reserved concurrency 1.

Environment:
    XR_CONFIG      path to the TOML config bundled with the function (default: config.toml)
    XR_TABLE       DynamoDB state/routing table name (required)
    XR_DRY_RUN     "false" to apply capacity changes. Anything else (or unset) is a dry run: the
                   controller logs what it would do, saves its state, and publishes 100% home so
                   routers never move traffic on a dry-run decision.
    XR_DEFAULT_*   override any default for all workloads, value as JSON (e.g. XR_DEFAULT_RAMP=[0.3,0.6])
"""

from __future__ import annotations

import logging
import os
import time

from . import aws
from .config import load_config
from .controller import added_units, managed_units, step
from .validate import validate

logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger(__name__)

_CONFIG = load_config(os.environ.get("XR_CONFIG", "config.toml"))  # fail fast at cold start
log.info("boto3=%s botocore=%s", aws.boto3.__version__, aws.botocore_version())
_QUOTAS_CHECKED = False


def _check_quotas_once() -> None:
    """Quotas can be lowered after a deploy. Warn only: the hunt still tries other Regions."""
    global _QUOTAS_CHECKED
    if _QUOTAS_CHECKED:
        return
    _QUOTAS_CHECKED = True
    try:
        report = validate(_CONFIG, client=aws.client, only=["quota"])
        for problem in report.errors + report.warnings:
            log.warning("config check: %s", problem)
        if report.errors:
            aws.emit_metrics("_controller", {"quota_problems": len(report.errors)})
    except Exception:  # noqa: BLE001 - a failed check must never stop the controller
        log.exception("quota check failed")


def handler(event, context):
    _check_quotas_once()  # first poll of each Lambda instance, not at import (init has a 10 s limit)
    store = aws.StateStore(os.environ["XR_TABLE"])
    dry_run = os.environ.get("XR_DRY_RUN", "true").lower() != "false"  # dry run unless told otherwise
    me = f"{os.environ.get('AWS_REGION', '?')}/{getattr(context, 'aws_request_id', '?')}"
    results = {}
    # Observe every workload first: the account-wide instance cap ([limits] max_total_instances)
    # needs the total before any workload decides.
    observed = {}
    for w in _CONFIG.workloads:
        try:
            observed[w.id] = (time.time(), aws.observe(w, time.time()))
        except Exception:  # noqa: BLE001 - handled per workload below
            log.exception("workload=%s observe failed", w.id)
        # Spot housekeeping, every poll: Spot copies that will not come move to On-Demand (EKS, HyperPod).
        for ep in w.endpoints.values():
            if ep.kind == "eks" and ep.eks.spot_fraction:
                from . import eks
                eks.spot_fallback(w, ep, time.time(), dry_run)
    cap = _CONFIG.max_total_instances
    used = sum(managed_units(w, observed[w.id][1]) for w in _CONFIG.workloads if w.id in observed)
    budget = None if cap is None else cap - used
    if cap is not None:
        aws.emit_metrics("_controller", {"managed_units": used, "max_total_instances": cap})
    for w in _CONFIG.workloads:
        if w.id not in observed:
            aws.emit_metrics(w.id, {"workload_error": 1})
            results[w.id] = "ERROR"
            continue
        now, obs = observed[w.id]
        try:
            item = store.load_item(w.id)
            version = int(item["version"]) if item and "version" in item else None
            prev = aws.json.loads(item["state"]) if item else None
            state, actions = step(w, prev, obs, now, budget=budget)
            if budget is not None:
                budget -= added_units(actions, obs)
            # Write the decision first, conditional on the version we read, then act. A second
            # controller that read the same version loses the write and does nothing.
            version = store.save(w, state, now, obs, version=version, controller=me, dry_run=dry_run)
            failed = aws.apply(w, actions, dry_run)
            aws.emit_region_metrics(w.id, obs)
            results[w.id] = state["phase"]
            if failed:
                state["action_errors"] = failed  # the next step gives up on these Regions
                state["action_error_reasons"] = {r: aws.LAST_ERRORS[r] for r in failed if r in aws.LAST_ERRORS}
                try:
                    store.save(w, state, now, obs, version=version, controller=me, dry_run=dry_run)
                except aws.StaleState:
                    # The actions were applied; only the error flags are lost. Say so instead of
                    # reporting the workload as skipped.
                    log.warning("workload=%s actions applied, but another controller wrote the state first; "
                                "error flags for %s not saved", w.id, failed)
                    aws.emit_metrics(w.id, {"stale_write": 1})
        except aws.StaleState:
            log.warning("workload=%s skipped: another controller wrote it first", w.id)
            aws.emit_metrics(w.id, {"stale_write": 1})
            results[w.id] = "SKIPPED"
        except Exception:  # isolate workloads: one failure never blocks the rest
            log.exception("workload=%s failed", w.id)
            aws.emit_metrics(w.id, {"workload_error": 1})
            results[w.id] = "ERROR"
    log.info("results=%s", results)
    return results
