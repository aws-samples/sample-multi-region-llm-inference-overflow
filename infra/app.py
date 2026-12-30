#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CDK app for the multi-Region overflow controller.

Context values (pass with -c key=value):
    config            controller config file, relative to the repository root (default: config.toml)
    dry_run           "true" (default) logs capacity changes instead of applying them
    replica_regions   comma-separated Regions where routers run; the state table is replicated there
    stack_id          controller stack id (default XrOverflow); the demo uses XrOverflow-demo-controller
    table_removal     "destroy" deletes the table with the stack (demo); default "retain"
    table_name        DynamoDB table name (default: xr-overflow-state)
    schedule_enabled  "false" deploys the controller with its EventBridge rule disabled (a standby
                      controller in a second Region; enable the rule to take over). Default "true"
    existing_table    "true" references the table instead of creating it: for the standby controller,
                      whose Region already holds a replica of the primary's global table
    skip_validation   "true" skips the account checks (quotas, images, model files, role)
    dashboard         "true" also deploys the read-only dashboard behind CloudFront and Cognito
                      sign-in (see docs/ui.md); default "false"
    dashboard_domain_prefix   Cognito sign-in domain prefix, globally unique per Region
                      (default: xr-overflow-ops-<account>)
    scoped_scaling    "true": Application Auto Scaling grants only on targets tagged
                      xr:managed-by=xr-overflow (tag cold fallback targets first; see
                      docs/path-to-production.md). Default "false"
    dashboard_mfa     "required" (default), "optional" or "off": MFA for dashboard users
    dashboard_waf     "true": AWS WAF on the distribution (managed rules, per-IP rate limit); needs
                      the stack in us-east-1
    dashboard_allowed_cidrs   comma-separated CIDRs: only these may reach the dashboard (implies WAF)
    dashboard_access_logs     "true": CloudFront standard logs to a new bucket (kept 365 days)
    dashboard_domain_name, dashboard_certificate_arn   custom domain and its ACM certificate
                      (in us-east-1); sets minimum TLS 1.2. Point a DNS alias at the distribution.
    dashboard_router_metrics_region   Region where routers publish XrOverflow/Router metrics
                      (default: the stack Region)
    caller_network    "true": also define the [[caller_networks]] stacks (XrOverflowNet-<id>-<region>
                      for mode = "private", XrOverflowEgress-<id> for mode = "nat"); deploy them by name.
                      See README "Callers in a VPC without internet access"
    private_controller  "true": put the controller Lambda in its own VPC with no internet path
                      ([controller_network]); deploy the XrOverflowCtlNet-<region> stacks first and pass
                      their ServiceUrls outputs as controller_service_urls (JSON, Region -> object).
                      controller_endpoints_only=true defines only those stacks (the first step)
                      See docs/security.md "A controller with no internet path"
    caller_eks        <caller network id>: also define XrOverflowCallerEks-<id>, a private EKS cluster in
                      that network's Region that runs a router check (a test caller; see
                      README "Callers in a VPC without internet access"). Needs Docker at deploy time

The stack deploys to CDK_DEFAULT_ACCOUNT / CDK_DEFAULT_REGION (your AWS profile).
"""

import os
import sys
from pathlib import Path

import aws_cdk as cdk

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xr_overflow.config import load_config  # noqa: E402
from xr_overflow.validate import validate  # noqa: E402
from xr_overflow_stack import XrOverflowStack  # noqa: E402
from caller_network import caller_network_stacks  # noqa: E402
from caller_eks import caller_eks_stack  # noqa: E402

app = cdk.App()
ctx = app.node.try_get_context

config_path = ROOT / (ctx("config") or "config.toml")
if not config_path.is_file():
    sys.exit(f"config file not found: {config_path} (copy config.example.toml to config.toml, "
             "or pass -c config=config.example.toml to try the example)")
config = load_config(str(config_path), env={})  # validate at synth time: fail before deploying

if str(ctx("skip_validation") or "false").lower() != "true":
    # Read-only checks with your credentials. Errors stop the deploy; unreadable checks only warn.
    report = validate(config)
    if report.errors or report.warnings:
        print(report.text(), file=sys.stderr)
    if not report.ok:
        sys.exit("config validation failed (fix the errors above, or pass -c skip_validation=true)")

private_urls = None
endpoints_only = str(ctx("controller_endpoints_only") or "false").lower() == "true"
if str(ctx("private_controller") or "false").lower() == "true":
    from controller_network import check_service_urls, controller_endpoint_stacks
    if config.controller_network is None:
        sys.exit("-c private_controller=true but the config has no [controller_network]")
    controller_endpoint_stacks(app, config.controller_network, os.environ.get("CDK_DEFAULT_ACCOUNT"))
    if not endpoints_only:
        private_urls = check_service_urls(config.controller_network, ctx("controller_service_urls"))

def _cidrs(raw: str) -> tuple[str, ...]:
    """The dashboard allow list. A CIDR that admits everything would silently turn it off."""
    import ipaddress
    out = []
    for c in (x.strip() for x in raw.split(",") if x.strip()):
        try:
            net = ipaddress.ip_network(c, strict=False)
        except ValueError:
            sys.exit(f"-c dashboard_allowed_cidrs: '{c}' is not a CIDR")
        if net.prefixlen == 0:
            sys.exit(f"-c dashboard_allowed_cidrs: '{c}' allows every address; remove it or narrow it")
        out.append(str(net))
    return tuple(out)


def _table_removal(raw: str) -> str:
    value = raw.strip().lower()
    if value not in ("retain", "destroy"):
        sys.exit(f"-c table_removal: '{raw}' is not retain or destroy")
    return value


# controller_endpoints_only=true (first step of a private controller): define only XrOverflowCtlNet-*,
# so the controller stack can never be deployed without its VPC by mistake.
None if endpoints_only else XrOverflowStack(
    app, ctx("stack_id") or "XrOverflow",
    config=config,
    config_path=config_path,
    dry_run=str(ctx("dry_run") or "true").lower() != "false",
    replica_regions=tuple(r.strip() for r in str(ctx("replica_regions") or "").split(",") if r.strip()),
    table_name=ctx("table_name") or "xr-overflow-state",
    schedule_enabled=str(ctx("schedule_enabled") or "true").lower() != "false",
    existing_table=str(ctx("existing_table") or "false").lower() == "true",
    table_removal=_table_removal(str(ctx("table_removal") or "retain")),
    dashboard=str(ctx("dashboard") or "false").lower() == "true",
    dashboard_domain_prefix=ctx("dashboard_domain_prefix"),
    dashboard_mfa=str(ctx("dashboard_mfa") or "required").lower(),
    scoped_scaling=str(ctx("scoped_scaling") or "false").lower() == "true",
    dashboard_router_metrics_region=ctx("dashboard_router_metrics_region"),
    dashboard_options={
        "waf": str(ctx("dashboard_waf") or "false").lower() == "true",
        "allowed_cidrs": _cidrs(str(ctx("dashboard_allowed_cidrs") or "")),
        "cdn_logs": str(ctx("dashboard_access_logs") or "false").lower() == "true",
        "domain_name": ctx("dashboard_domain_name"),
        "certificate_arn": ctx("dashboard_certificate_arn"),
    },
    private_controller_urls=private_urls,
    env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
                        region=os.environ.get("CDK_DEFAULT_REGION")),
)

if str(ctx("caller_network") or "false").lower() == "true":
    if not config.caller_networks:
        sys.exit("-c caller_network=true but the config has no [[caller_networks]]")
    caller_network_stacks(app, config, os.environ.get("CDK_DEFAULT_ACCOUNT"))
if ctx("caller_eks"):
    caller_eks_stack(app, config, os.environ.get("CDK_DEFAULT_ACCOUNT"), ctx)

app.synth()
