# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Demo workload, one stack per Region: home (capped at one instance), or a cold or warm fallback."""
from __future__ import annotations

import sys
from pathlib import Path

from aws_cdk import CfnOutput, Stack, Tags
from aws_cdk import aws_applicationautoscaling as aas
from aws_cdk import aws_iam as iam
from aws_cdk import aws_sagemaker as sm
from constructs import Construct

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parent)]
from constants import ROLE_NAME, TAG  # noqa: E402
from layout import names  # noqa: E402
from profiles import Profile  # noqa: E402


class DemoRegionStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, profile: Profile, kind: str,
                 role_name: str = ROLE_NAME, create_role: bool, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        Tags.of(self).add(*TAG)
        n = names(self.region)
        role_arn = f"arn:aws:iam::{self.account}:role/{role_name}"
        if create_role:
            role = iam.Role(self, "SageMakerRole", role_name=role_name,
                            assumed_by=iam.ServicePrincipal("sagemaker.amazonaws.com"),
                            description="xr-overflow demo: pull the DLC image, write logs and metrics")
            role.add_to_policy(iam.PolicyStatement(
                actions=["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
                resources=["arn:aws:ecr:*:763104351884:repository/*"]))
            role.add_to_policy(iam.PolicyStatement(actions=["ecr:GetAuthorizationToken"], resources=["*"]))
            role.add_to_policy(iam.PolicyStatement(
                actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
                resources=[f"arn:aws:logs:*:{self.account}:log-group:/aws/sagemaker/*"]))
            role.add_to_policy(iam.PolicyStatement(
                actions=["cloudwatch:PutMetricData"], resources=["*"],
                conditions={"StringLike": {"cloudwatch:namespace": ["/aws/sagemaker/*", "AWS/SageMaker*"]}}))
            role_arn = role.role_arn
            CfnOutput(self, "RoleArn", value=role_arn)

        model = sm.CfnModel(self, "Model", model_name=n["model"], execution_role_arn=role_arn,
                            primary_container=sm.CfnModel.ContainerDefinitionProperty(
                                image=profile.image.format(region=self.region), environment=profile.environment))
        if create_role:
            model.node.add_dependency(role)
        pools = [sm.CfnEndpointConfig.InstancePoolProperty(instance_type=t, priority=i + 1)
                 for i, t in enumerate(profile.instance_types)]
        variant = sm.CfnEndpointConfig.ProductionVariantProperty(
            variant_name="AllTraffic", initial_instance_count=1,
            instance_pools=pools if len(pools) > 1 else None,
            instance_type=profile.instance_types[0] if len(pools) == 1 else None,
            inference_ami_version=profile.ami,
            managed_instance_scaling=sm.CfnEndpointConfig.ManagedInstanceScalingProperty(
                status="ENABLED", min_instance_count=0 if kind == "cold" else 1, max_instance_count=1),
            routing_config=sm.CfnEndpointConfig.RoutingConfigProperty(routing_strategy="LEAST_OUTSTANDING_REQUESTS"),
            variant_instance_provision_timeout_in_seconds=900)
        cfg = sm.CfnEndpointConfig(self, "Config", endpoint_config_name=n["config"],
                                   execution_role_arn=role_arn, production_variants=[variant])
        cfg.add_resource_dependency(model)
        ep = sm.CfnEndpoint(self, "Endpoint", endpoint_name=n["endpoint"], endpoint_config_name=n["config"])
        ep.add_resource_dependency(cfg)
        ic = sm.CfnInferenceComponent(
            self, "Component", inference_component_name=n["ic"], endpoint_name=n["endpoint"],
            variant_name="AllTraffic",
            specification=sm.CfnInferenceComponent.InferenceComponentSpecificationProperty(
                model_name=n["model"],
                startup_parameters=sm.CfnInferenceComponent.InferenceComponentStartupParametersProperty(
                    model_data_download_timeout_in_seconds=1200,
                    container_startup_health_check_timeout_in_seconds=1200),
                compute_resource_requirements=sm.CfnInferenceComponent.InferenceComponentComputeResourceRequirementsProperty(
                    number_of_accelerator_devices_required=profile.compute.get("NumberOfAcceleratorDevicesRequired"),
                    number_of_cpu_cores_required=profile.compute.get("NumberOfCpuCoresRequired"),
                    min_memory_required_in_mb=profile.compute["MinMemoryRequiredInMb"])),
            runtime_config=sm.CfnInferenceComponent.InferenceComponentRuntimeConfigProperty(copy_count=1))
        ic.add_resource_dependency(ep)
        target = aas.CfnScalableTarget(
            self, "CopyScaling", service_namespace="sagemaker", resource_id=f"inference-component/{n['ic']}",
            scalable_dimension="sagemaker:inference-component:DesiredCopyCount",
            # one copy everywhere: a second cannot fit on the one instance, and a scale-out that never
            # completes makes the controller read home as stalled, so the spill would never close
            min_capacity=0 if kind == "cold" else 1, max_capacity=1)
        target.add_resource_dependency(ic)
        CfnOutput(self, "EndpointName", value=n["endpoint"])
        CfnOutput(self, "InferenceComponentName", value=n["ic"])
