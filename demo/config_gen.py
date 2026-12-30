# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Write the demo workload's config.toml from the layout and the profile."""
from __future__ import annotations

import json

from constants import WORKLOAD_ID
from layout import Slot, names
from profiles import Profile


def _q(v) -> str:
    return json.dumps(v)  # TOML basic strings and arrays are JSON-compatible here


def render_config(slots: list[Slot], profile: Profile, role_arn: str) -> str:
    home = slots[0].region
    regions = [s.region for s in slots]
    out = [
        "# Written by python demo/demo.py up. Demo timings: faster spill and close, longer hunt timeout for slow starts.",
        "[defaults]",
        "stall_minutes = 2", "cooldown_minutes = 5", "drain_minutes = 2", "clean_windows = 2",
        "hunt_timeout_minutes = 30",
        "", "[limits]", f"max_total_instances = {len(slots) + 1}",
        "", "[[workloads]]", f"id = {_q(WORKLOAD_ID)}", f"home = {_q(home)}", f"allowed_regions = {_q(regions)}",
    ]
    for s in slots:
        n = names(s.region)
        out += ["", f"[workloads.endpoints.{s.region}]   # {s.kind}", f"name = {_q(n['endpoint'])}"]
        if s.kind == "on-demand":
            out.append("on_demand = true")
        else:
            out += [f"inference_component = {_q(n['ic'])}", f"min = {0 if s.kind == 'cold' else 1}"]
    out += ["", "[workloads.blueprint]",
            f"image = {_q(profile.image)}",
            f"execution_role_arn = {_q(role_arn)}",
            f"instance_types = {_q(list(profile.instance_types))}",
            "provision_timeout_seconds = 900", "max_instances = 1"]
    if profile.ami:
        out.append(f"inference_ami_version = {_q(profile.ami)}")
    out.append("environment = { " + ", ".join(f"{k} = {_q(v)}" for k, v in profile.environment.items()) + " }")
    out += ["", "[workloads.saturation]", f"per_copy_capacity = {profile.per_copy_capacity:g}",
            "prewarm_at = 0.7", "spill_at = 0.9", "close_at = 0.6"]
    return "\n".join(out) + "\n"
