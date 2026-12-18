# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CDK app: one EKS Auto Mode cluster per Region for the EKS side of the sample (see serving_stack.py).

    cdk deploy -c cluster_name=ai-euc1 -c allow_cidrs=203.0.113.4/32 [-c kubernetes_version=1.37] [-c model_buckets=bucket1,bucket2]
"""
import os

import aws_cdk as cdk

from serving_stack import ServingStack

app = cdk.App()
name = app.node.try_get_context("cluster_name") or "xr-serving"
cidrs = [c.strip() for c in str(app.node.try_get_context("allow_cidrs") or "").split(",") if c.strip()]
buckets = [b.strip() for b in str(app.node.try_get_context("model_buckets") or "").split(",") if b.strip()]
if not cidrs:
    raise SystemExit("-c allow_cidrs=<cidr>[,<cidr>] is required: who may reach the cluster's public API endpoint")
ServingStack(app, f"XrServing-{name}", cluster_name=name, allow_cidrs=cidrs,
             kubernetes_version=(str(app.node.try_get_context("kubernetes_version")) if app.node.try_get_context("kubernetes_version") else None),
             model_buckets=buckets, model_namespace=str(app.node.try_get_context("model_namespace") or "llm"),
             model_service_account=str(app.node.try_get_context("model_service_account") or "model-reader"),
             env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=os.environ.get("CDK_DEFAULT_REGION")))
app.synth()
