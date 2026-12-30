# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Find and delete the on-demand endpoints the controller created for the demo. Needs no local state."""
from __future__ import annotations

import sys
import time
from typing import Any, Callable

from constants import WORKLOAD_ID

WAIT_STATES = ("Creating", "Updating", "SystemUpdating", "RollingBack")
PREFIX = f"{WORKLOAD_ID}-"
OWNED = {"xr:managed-by": "xr-overflow", "xr:workload": WORKLOAD_ID}


def _code(e: Exception) -> str:
    return (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")


def _not_found(e: Exception) -> bool:
    """Mirrors xr_overflow.aws._not_found: a definite "the resource is gone" answer, unlike an API error."""
    msg = str(e).lower()
    return _code(e) in {"ValidationException", "ResourceNotFound"} and (
        "could not find" in msg or "not found" in msg or "does not exist" in msg)


def _owned(sm: Any, arn: str) -> bool:
    tags: dict[str, str] = {}
    kwargs: dict[str, Any] = {}
    while True:
        page = sm.list_tags(ResourceArn=arn, **kwargs)
        tags.update({t["Key"]: t["Value"] for t in page.get("Tags", [])})
        token = page.get("NextToken")
        if not token:
            break
        kwargs = {"NextToken": token}
    return all(tags.get(k) == v for k, v in OWNED.items())


def controller_endpoints(sm: Any) -> list[str]:
    out = []
    for page in sm.get_paginator("list_endpoints").paginate(NameContains=WORKLOAD_ID):
        out += [e["EndpointName"] for e in page["Endpoints"] if _owned(sm, e["EndpointArn"])]
    return out


def leftover_models_and_configs(sm: Any) -> tuple[list[str], list[str]]:
    """Models and endpoint configs the controller never deletes (one pair per blueprint digest stays behind)."""
    models = [m["ModelName"] for page in sm.get_paginator("list_models").paginate(NameContains=PREFIX)
              for m in page["Models"] if _owned(sm, m["ModelArn"])]
    configs = [c["EndpointConfigName"] for page in sm.get_paginator("list_endpoint_configs").paginate(NameContains=PREFIX)
               for c in page["EndpointConfigs"] if _owned(sm, c["EndpointConfigArn"])]
    return models, configs


def _skip(kind: str, name: str) -> None:
    print(f"skipping {kind} {name}: not tagged as owned by the controller for {WORKLOAD_ID}", file=sys.stderr)


def delete_endpoint(sm: Any, name: str, wait: Callable[[float], None] = time.sleep, *,
                    timeout_seconds: float = 2400, clock: Callable[[], float] = time.monotonic) -> None:
    """Delete an owned endpoint, then its config and models if (and only if) those are owned too.

    An endpoint that is already gone is fine; leftovers are collected by leftover_models_and_configs.
    """
    deadline = clock() + timeout_seconds
    try:
        ep = sm.describe_endpoint(EndpointName=name)
        if not _owned(sm, ep["EndpointArn"]):
            raise PermissionError(f"{name} is not tagged as a demo endpoint created by the controller; not deleting it")
        while ep["EndpointStatus"] in WAIT_STATES:  # a Creating endpoint cannot be deleted
            if clock() >= deadline:
                raise TimeoutError(f"{name} still {ep['EndpointStatus']} after {timeout_seconds}s")
            wait(15)
            ep = sm.describe_endpoint(EndpointName=name)
        if not _owned(sm, ep["EndpointArn"]):  # re-check at the moment of deletion
            raise PermissionError(f"{name} is not tagged as a demo endpoint created by the controller; not deleting it")
    except Exception as e:  # noqa: BLE001
        if _not_found(e):
            return
        raise
    cfg = ep["EndpointConfigName"]
    cfg_arn, models = None, []
    try:
        d = sm.describe_endpoint_config(EndpointConfigName=cfg)
        cfg_arn = d["EndpointConfigArn"]
        models = [m for m in (v.get("ModelName") for v in d.get("ProductionVariants", [])) if m]
    except Exception as e:  # noqa: BLE001
        if not _not_found(e):
            raise
    try:
        sm.delete_endpoint(EndpointName=name)
    except Exception as e:  # noqa: BLE001
        if not _not_found(e):
            raise
    if cfg_arn is None:
        return
    if _owned(sm, cfg_arn):
        _ignore_missing(sm.delete_endpoint_config, EndpointConfigName=cfg)
    else:
        _skip("endpoint config", cfg)
    for m in dict.fromkeys(models):
        try:
            owned = _owned(sm, sm.describe_model(ModelName=m)["ModelArn"])
        except Exception as e:  # noqa: BLE001
            if _not_found(e):
                continue
            raise
        if owned:
            _ignore_missing(sm.delete_model, ModelName=m)
        else:
            _skip("model", m)


def _ignore_missing(fn: Callable[..., Any], **kwargs: Any) -> None:
    try:
        fn(**kwargs)
    except Exception as e:  # noqa: BLE001
        if not _not_found(e):
            raise
