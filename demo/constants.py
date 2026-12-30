# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Demo quickstart: deploy a demo workload and the controller, provoke a shortage, watch it spill."""

WORKLOAD_ID = "xr-demo"
STACK_ID = "XrOverflow-demo-controller"       # the controller stack (Lambda, routing-state table, alarms)
TABLE = "xr-overflow-demo-routing-state"      # the controller's state: phase and the weights routers read
WORKLOAD_STACK_PREFIX = "XrOverflow-demo-workload-"  # + Region: the demo endpoint stacks


def workload_stack(region: str) -> str:
    return WORKLOAD_STACK_PREFIX + region

TAG = ("xr:demo", "true")
ROLE_NAME = "xr-demo-sagemaker"  # the SageMaker execution role the demo stack creates
