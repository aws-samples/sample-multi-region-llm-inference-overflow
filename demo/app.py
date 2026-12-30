# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CDK app for the demo workload stacks. Driven by the demo quickstart; no config.toml needed.

  cd demo && cdk synth --app "python3 app.py" -c demo_layout='[["us-east-1","home"]]' -c demo_profile=cpu
"""
import json
import os
import sys
from pathlib import Path

import aws_cdk as cdk

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parent)]
from constants import ROLE_NAME, workload_stack  # noqa: E402
from stack import DemoRegionStack  # noqa: E402
from profiles import PROFILES  # noqa: E402

app = cdk.App()
layout = json.loads(app.node.try_get_context("demo_layout") or '[["us-east-1", "home"]]')
profile = PROFILES[app.node.try_get_context("demo_profile") or "cpu"]
account = os.environ.get("CDK_DEFAULT_ACCOUNT")
if any(k not in ("home", "on-demand") for _, k in layout) and not any(k == "home" for _, k in layout):
    sys.exit("demo_layout needs a home entry: fallback Regions use the IAM role created in the home Region stack")
home = None
for region, kind in layout:
    if kind == "on-demand":
        continue
    s = DemoRegionStack(app, workload_stack(region), profile=profile, kind=kind, role_name=ROLE_NAME,
                        create_role=kind == "home", env=cdk.Environment(account=account, region=region))
    if kind == "home":
        home = s
    elif home is not None:
        s.add_stack_dependency(home)  # the role is created in the home stack
app.synth()
