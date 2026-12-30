# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Which Region holds which part of the demo workload."""
from __future__ import annotations

from dataclasses import dataclass

KINDS = ("warm", "cold", "on-demand")          # fallback preference order in the config
DEFAULT_REGIONS = ["us-west-2", "us-east-2", "us-west-1"]


@dataclass(frozen=True)
class Slot:
    region: str
    kind: str   # home | warm | cold | on-demand


def plan_layout(home: str, fallbacks: list[str], regions: list[str] | None = None) -> list[Slot]:
    unknown = set(fallbacks) - set(KINDS)
    if unknown:
        raise ValueError(f"unknown fallback kind(s): {', '.join(sorted(unknown))}; use {', '.join(KINDS)}")
    wanted = [k for k in KINDS if k in fallbacks]
    free = [r for r in (regions or DEFAULT_REGIONS) if r != home]
    if len(free) < len(wanted):
        raise ValueError(f"{len(wanted)} fallback kinds need {len(wanted)} Regions other than {home}")
    return [Slot(home, "home")] + [Slot(r, k) for r, k in zip(free, wanted)]


def names(region: str) -> dict[str, str]:
    base = f"xr-demo-{region}"
    return {"endpoint": base, "ic": f"{base}-ic", "model": f"{base}-model", "config": f"{base}-cfg"}
