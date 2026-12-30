# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CDK stack: state table, controller Lambda, one-minute schedule, least-privilege IAM.

IAM is generated from the controller config, so the role can only touch the endpoints and
inference components that the config names, in the Regions the config uses.
"""

from __future__ import annotations

import atexit
import shutil
import subprocess  # nosec B404 - fixed pip command at synth time, no shell, no user input
import sys
import tempfile
from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from xr_overflow.config import load_config, MANAGED_TAG, Config

VERSION_TAG = "xr:model-version"  # as in xr_overflow.aws; the stack must not import boto3-dependent modules

SRC = Path(__file__).resolve().parents[1] / "src" / "xr_overflow"


class XrOverflowStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: Config, config_path: Path,
                 dry_run: bool = True, replica_regions: tuple[str, ...] = (),
                 table_name: str = "xr-overflow-state", dashboard: bool = False,
                 dashboard_domain_prefix: str | None = None, dashboard_mfa: str = "required",
                 dashboard_router_metrics_region: str | None = None, scoped_scaling: bool = False,
                 dashboard_options: dict | None = None, private_controller_urls: dict | None = None,
                 schedule_enabled: bool = True, existing_table: bool = False,
                 table_removal: str = "retain",
                 **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        if existing_table:
            # A standby controller in another Region: the global table already has a replica here
            # (created by the primary stack's replica_regions), so reference it instead of creating it.
            table = ddb.TableV2.from_table_name(self, "State", table_name)
        else:
            # Routers read this table in their own Region, so replicate it wherever routers run.
            table = ddb.TableV2(
                self, "State",
                table_name=table_name,
                partition_key=ddb.Attribute(name="workload_id", type=ddb.AttributeType.STRING),
                replicas=[ddb.ReplicaTableProps(region=r) for r in replica_regions if r != self.region],
                point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True),
                deletion_protection=table_removal != "destroy",
                removal_policy=RemovalPolicy.DESTROY if table_removal == "destroy" else RemovalPolicy.RETAIN,
            )
            for net in config.caller_networks:
                # Routers in a caller network read the table in their own Region: CDK cannot express
                # this cross-stack dependency, so check it at synth time.
                if net.region != self.region and net.region not in replica_regions:
                    raise ValueError(f"caller network '{net.id}' runs in {net.region}, which is not in "
                                     f"replica_regions: routers there would find no table replica")

        role = iam.Role(
            self, "ControllerRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="xr-overflow controller: observe endpoints, adjust cold fallback min capacity",
        )
        for statement in controller_statements(config, self.account, dry_run, scoped_scaling):
            role.add_to_policy(statement)
        table.grant(role, "dynamodb:GetItem", "dynamodb:PutItem")

        log_group = logs.LogGroup(self, "ControllerLogs", retention=logs.RetentionDays.ONE_MONTH,
                                  removal_policy=RemovalPolicy.DESTROY)
        log_group.grant_write(role)  # only this log group; metrics go out as EMF log lines
        fn = lambda_.Function(
            self, "Controller",
            runtime=lambda_.Runtime.PYTHON_3_14,
            architecture=lambda_.Architecture.ARM_64,
            handler="xr_overflow.handler.handler",
            code=lambda_.Code.from_asset(_stage_bundle(config_path)),
            role=role,
            memory_size=256,
            timeout=Duration.seconds(55),       # finish before the next poll starts
            reserved_concurrent_executions=1,   # one controller at a time: state is read-modify-write
            retry_attempts=0,                   # the next poll is a minute away; never replay old observations
            log_group=log_group,
            environment={"XR_TABLE": table.table_name, "XR_CONFIG": "config.toml",
                         "XR_DRY_RUN": "true" if dry_run else "false"},
        )

        if private_controller_urls is not None:
            # [controller_network]: the Lambda in a VPC with no internet path (infra/controller_network.py).
            from controller_network import controller_vpc, put_in_vpc
            net = config.controller_network
            if net is None or net.region != self.region:
                raise ValueError("-c private_controller=true needs [controller_network] with region = the stack's "
                                 f"Region ({self.region})")
            subnets, sg = controller_vpc(self, net)
            put_in_vpc(fn, role, subnets, sg, private_controller_urls)

        events.Rule(
            self, "Every minute",
            schedule=events.Schedule.rate(Duration.minutes(1)),
            enabled=schedule_enabled,  # a standby controller in another Region deploys with it off
            targets=[targets.LambdaFunction(fn, retry_attempts=0, max_event_age=Duration.minutes(1))],
        )

        if config.max_total_instances is not None:
            # The controller stops adding capacity at the cap; this tells someone it happened.
            cap_alarm = cloudwatch.Alarm(
                self, "AtInstanceCap",
                alarm_description=f"xr-overflow: the controller runs {config.max_total_instances} instances or more "
                                  "([limits] max_total_instances) and adds no more capacity. Add an alarm action.",
                metric=cloudwatch.Metric(namespace="XrOverflow", metric_name="managed_units",
                                         dimensions_map={"Workload": "_controller"}, statistic="Maximum",
                                         period=Duration.minutes(1)),
                threshold=config.max_total_instances, evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
            CfnOutput(self, "InstanceCapAlarm", value=cap_alarm.alarm_name)

        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "FunctionName", value=fn.function_name)
        CfnOutput(self, "DryRun", value=str(dry_run).lower())

        _document_exceptions(fn, log_group, role)

        if dashboard:
            from ops_dashboard import OpsDashboard
            OpsDashboard(self, "Dashboard", config=config, table=table, controller_log_group=log_group,
                         code=lambda_.Code.from_asset(_stage_bundle(config_path, include_tools=True)),
                         static_dir=str(SRC / "ui_static"), domain_prefix=dashboard_domain_prefix,
                         mfa=dashboard_mfa, router_metrics_region=dashboard_router_metrics_region,
                         **(dashboard_options or {}))


# Security-scanner findings that are deliberate design choices, with the reason. Written as
# resource metadata that checkov, cfn-guard and cdk-nag read, so the reasons travel with the template.
_LAMBDA_EXCEPTIONS = {
    "CKV_AWS_117": ("LAMBDA_INSIDE_VPC", "The controller only calls AWS APIs in several Regions; a VPC would add "
                    "NAT or per-Region endpoints and no protection. It has no inbound path."),
    "CKV_AWS_116": (None, "No DLQ on purpose: invoked once a minute with 0 retries; a missed poll is harmless "
                    "because the next one reads the stored state and re-observes SageMaker."),
    "CKV_AWS_173": (None, "Environment variables hold only the table name, config file name and dry-run flag; "
                    "no secrets. Lambda encrypts them at rest with an AWS managed key."),
}
_LOG_EXCEPTIONS = {
    "CKV_AWS_158": ("CLOUDWATCH_LOG_GROUP_ENCRYPTED", "Logs hold controller decisions and endpoint names, no "
                    "customer data or secrets; CloudWatch Logs encrypts them at rest by default. Add a "
                    "customer managed key if your policy requires one."),
}
_ROLE_EXCEPTION = ("Resource * is used only for actions without resource-level permissions "
                   "(DescribeScalingActivities, GetMetricData, ListServiceQuotas, RegisterScalableTarget and its "
                   "permission checks, which Application Auto Scaling validates without a resource ARN), each "
                   "limited to the configured Regions with aws:RequestedRegion. Name wildcards cover only "
                   "'<on-demand endpoint name>-<digest>' models and endpoint configs the controller creates.")


def _document_exceptions(fn: lambda_.Function, log_group: logs.LogGroup, role: iam.Role) -> None:
    def add(resource, exceptions):
        resource.add_metadata("checkov", {"skip": [{"id": k, "comment": v[1]} for k, v in exceptions.items()]})
        guard = [{"id": v[0], "reason": v[1]} for v in exceptions.values() if v[0]]
        if guard:
            resource.add_metadata("guard", {"SuppressedRules": [g["id"] for g in guard]})
    add(fn.node.default_child, _LAMBDA_EXCEPTIONS)
    fn.node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{
        "id": "AwsSolutions-L1", "reason": "Pinned to the newest runtime the controller was tested on "
        "(python3.14, Nov 2026). Move up after running the tests on the newer runtime."}]})
    add(log_group.node.default_child, _LOG_EXCEPTIONS)
    policy = role.node.try_find_child("DefaultPolicy")
    if policy is not None:
        policy.node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [
            {"id": "AwsSolutions-IAM5", "reason": _ROLE_EXCEPTION}]})


TAG_KEY, TAG_VALUE = "xr:managed-by", "xr-overflow"


def _scaling_statements(sid: str, actions: list[str], in_regions: dict, scoped: bool) -> list[iam.PolicyStatement]:
    """Application Auto Scaling grants. Unscoped: any target in the configured Regions. Scoped: only
    targets already tagged xr:managed-by=xr-overflow (by their owner); the role can never create a
    tagged target or tag one (see _scoped_guards)."""
    if not scoped:
        return [iam.PolicyStatement(sid=sid, actions=actions, resources=["*"], conditions=in_regions)]
    return [iam.PolicyStatement(
        sid=f"{sid}Tagged", actions=actions, resources=["*"],
        conditions={"StringEquals": {**in_regions["StringEquals"], f"aws:ResourceTag/{TAG_KEY}": TAG_VALUE}})]


def _tag_targets_statement(in_regions: dict) -> iam.PolicyStatement:
    """TagResource limited to the controller's own tag key: what RegisterScalableTarget with Tags
    also needs (unscoped role only; the scoped role never tags, see _scoped_guards)."""
    return iam.PolicyStatement(
        sid="TagScalableTargets", actions=["application-autoscaling:TagResource"], resources=["*"],
        conditions={**in_regions, "ForAllValues:StringEquals": {"aws:TagKeys": [MANAGED_TAG[0]]}})


def _scoped_guards() -> list[iam.PolicyStatement]:
    """Explicit denies against tag takeover.

    Sandbox findings on SageMaker targets: RegisterScalableTarget with Tags is also authorized as
    TagResource, and both checks see the requested tag as the resource's tag. A tag condition can
    therefore not tell "create my own tagged target" from "re-tag someone else's", whatever tag the
    target has. So the scoped role never tags: no TagResource, no RegisterScalableTarget with Tags.
    It only updates targets their owners tagged xr:managed-by=xr-overflow.
    """
    return [iam.PolicyStatement(
        sid="NeverTagScalableTargets", effect=iam.Effect.DENY,
        actions=["application-autoscaling:TagResource", "application-autoscaling:UntagResource"],
        resources=["*"])]


def _alarm_statements(regions: list[str], account: str) -> list[iam.PolicyStatement]:
    """CloudWatch permissions Application Auto Scaling checks on the caller of RegisterScalableTarget.

    Sandbox: the check passes with alarm writes on "alarm:TargetTracking-*" (the prefix of every
    target-tracking alarm the service creates) and fails with them on any other alarm, or on the
    target's own "TargetTracking-<resource id>-*" names. So the role can write target-tracking
    alarms, not the account's other alarms. DescribeAlarms is read-only and fails the check unless
    it is on "*", so it stays there, limited to the Regions.
    """
    return [
        iam.PolicyStatement(
            sid="ScalingPermissionValidationAlarms", actions=["cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms"],
            resources=sorted(f"arn:aws:cloudwatch:{r}:{account}:alarm:TargetTracking-*" for r in regions)),
        iam.PolicyStatement(
            sid="ScalingPermissionValidationDescribeAlarms", actions=["cloudwatch:DescribeAlarms"], resources=["*"],
            conditions={"StringEquals": {"aws:RequestedRegion": regions}}),
    ]


def _vpc_model_statements(config: Config, account: str) -> dict:
    """CreateModel for workloads with a blueprint VPC or network isolation: one statement per workload
    and on-demand Region. With a VPC, only exactly that Region's subnets and security groups; with
    isolation, only isolated models. So the role cannot create a model outside the VPC, in another one,
    or with network access the config does not allow."""
    statements, arns = [], set()
    for w in config.workloads:
        b = w.blueprint
        if b is None or not (b.vpc or b.network_isolation):
            continue
        for region, ep in sorted(w.endpoints.items()):
            if not ep.on_demand:
                continue
            models = _arns(region, account, "model", ep.name) | _arns(region, account, "model", f"{ep.name}-*")
            arns |= models
            cond: dict = {}
            v = b.vpc.get(region)
            if v is not None:
                cond["ForAllValues:StringEquals"] = {"sagemaker:VpcSubnets": sorted(v.subnets),
                                                     "sagemaker:VpcSecurityGroupIds": sorted(v.security_group_ids)}
                cond["Null"] = {"sagemaker:VpcSubnets": "false", "sagemaker:VpcSecurityGroupIds": "false"}
            if b.network_isolation:
                cond["Bool"] = {"sagemaker:NetworkIsolation": "true"}
            prefix = "CreateModelInVpc" if v is not None else "CreateIsolatedModel"
            sid = prefix + "".join(ch for ch in f"{w.id}{region}".title() if ch.isalnum())
            statements.append(iam.PolicyStatement(sid=sid, actions=["sagemaker:CreateModel"],
                                                  resources=sorted(models), conditions=cond))
    return {"statements": statements, "arns": arns}


def controller_statements(config: Config, account: str, dry_run: bool, scoped: bool = False) -> list[iam.PolicyStatement]:
    regions = sorted({r for w in config.workloads for r in w.endpoints})
    in_regions = {"StringEquals": {"aws:RequestedRegion": regions}}
    endpoint_arns, ic_arns, cold_ic_arns = set(), set(), set()
    od_arns, od_variant_arns, roles, trigger_regions = set(), set(), set(), set()
    eks_clusters, eks_roles, hp_clusters = set(), set(), set()
    for w in config.workloads:
        if w.trigger:
            trigger_regions.add(w.trigger.region or w.home)
        if w.health:
            trigger_regions.add(w.health.region or w.home)
        if w.saturation:
            trigger_regions.update(w.endpoints)  # concurrency is read in every Region of the workload
        if w.blueprint:
            roles.add(w.blueprint.execution_role_arn)
        for ep in w.endpoints.values():
            if ep.kind == "eks":
                # Kubernetes permissions come from the cluster's access entry (see k8s/rbac.yaml and
                # `python -m xr_overflow.eks_access`); IAM only needs the cluster endpoint and CA.
                eks_clusters.add(f"arn:aws:eks:{ep.region}:{account}:cluster/{ep.eks.cluster}")
                if ep.eks.role_arn:
                    eks_roles.add(ep.eks.role_arn)
                if ep.eks.hyperpod_instance_group and not ep.eks.role_arn:
                    # HyperPod cluster ARNs carry a generated id, not the name: scope by Region and name
                    # through the request tag is not possible either; the cluster-name condition key is.
                    hp_clusters.add((ep.region, ep.eks.hyperpod_cluster))
                continue
            endpoint_arns |= _arns(ep.region, account, "endpoint", ep.name)
            if ep.on_demand:
                # The endpoint is named exactly <name>; model and endpoint config names are
                # "<name>-<digest>", so only those two kinds get the wildcard.
                od_arns |= _arns(ep.region, account, "endpoint", ep.name)
                for kind in ("endpoint-config", "model"):
                    od_arns |= _arns(ep.region, account, kind, f"{ep.name}-*")
                od_variant_arns |= _arns(ep.region, account, "endpoint", ep.name)
            if ep.inference_component:
                arns = _arns(ep.region, account, "inference-component", ep.inference_component)
                ic_arns |= arns
                if not ep.warm:
                    cold_ic_arns |= arns

    statements = []
    if endpoint_arns:
        statements += [
            iam.PolicyStatement(
                sid="ObserveConfiguredEndpoints",
                actions=["sagemaker:DescribeEndpoint", "sagemaker:ListTags"],
                resources=sorted(endpoint_arns)),
            iam.PolicyStatement(
                sid="ReadScalingActivities",
                actions=["application-autoscaling:DescribeScalingActivities",
                         "application-autoscaling:DescribeScalableTargets"],
                resources=["*"], conditions=in_regions),
        ]
    if eks_clusters:
        statements.append(iam.PolicyStatement(
            sid="DescribeEksClusters", actions=["eks:DescribeCluster"], resources=sorted(eks_clusters)))
    if any(ep.kind == "eks" and ep.eks.capacity_reservation for w in config.workloads for ep in w.endpoints.values()):
        # How much of the EKS Regions' capacity reservations is in use (dashboard, metrics). The API takes
        # no resource ARN: Describe* on EC2 is "*" by design, read-only.
        statements.append(iam.PolicyStatement(
            sid="ReadCapacityReservations", actions=["ec2:DescribeCapacityReservations"], resources=["*"],
            conditions=in_regions))
    if hp_clusters:
        # Scaling a HyperPod instance group: DescribeCluster + UpdateCluster on those clusters (the ARN is
        # arn:...:cluster/<generated id>, so the Region's clusters are allowed and the name is checked by
        # the controller), and PassRole for the groups' execution roles, which UpdateCluster re-sends and
        # which only SageMaker may receive. An UpdateCluster that changes an instance count is also
        # authorized as BatchAddClusterNodes (up) or BatchDeleteClusterNodes (down); without them the call
        # is denied while an unchanged update passes (round 22). ListClusterEvents/DescribeClusterEvent
        # read the group's provisioning failures (capacity) as ICE.
        statements.append(iam.PolicyStatement(
            sid="ScaleHyperPodInstanceGroups",
            actions=["sagemaker:DescribeCluster", "sagemaker:UpdateCluster", "sagemaker:BatchAddClusterNodes",
                     "sagemaker:BatchDeleteClusterNodes", "sagemaker:ListClusterEvents", "sagemaker:DescribeClusterEvent",
                     # The Spot clock (last fallback, retry in flight) is tags on the cluster.
                     "sagemaker:AddTags", "sagemaker:DeleteTags", "sagemaker:ListTags"],
            resources=sorted({f"arn:aws:sagemaker:{r}:{account}:cluster/*" for r, _ in hp_clusters})))
        statements.append(iam.PolicyStatement(
            sid="PassHyperPodExecutionRoles", actions=["iam:PassRole"], resources=[f"arn:aws:iam::{account}:role/*"],
            conditions={"StringEquals": {"iam:PassedToService": "sagemaker.amazonaws.com"}}))
    if eks_roles:
        # Clusters in another account: the controller assumes the role the cluster owner created
        # (its trust policy names this controller role; its access entry maps it in the cluster).
        statements.append(iam.PolicyStatement(
            sid="AssumeEksClusterRoles", actions=["sts:AssumeRole"], resources=sorted(eks_roles)))
    typed = [w for w in config.workloads if w.saturation is not None and w.saturation.by_type]
    if typed:
        # Per-instance-type capacity: a single-type variant's type is only in its endpoint config.
        # Read-only; the config names of existing endpoints are not known in advance.
        statements.append(iam.PolicyStatement(
            sid="ReadEndpointConfigInstanceTypes", actions=["sagemaker:DescribeEndpointConfig"],
            resources=sorted({f"arn:aws:sagemaker:{r}:{account}:endpoint-config/*"
                              for w in typed for r in w.endpoints})))
    if ic_arns:
        statements.append(iam.PolicyStatement(
            sid="ObserveConfiguredInferenceComponents",
            actions=["sagemaker:DescribeInferenceComponent", "sagemaker:ListTags"],
            resources=sorted(ic_arns)))
    if trigger_regions:
        statements.append(iam.PolicyStatement(
            sid="ReadTriggerMetrics", actions=["cloudwatch:GetMetricData"], resources=["*"],
            conditions={"StringEquals": {"aws:RequestedRegion": sorted(trigger_regions)}}))
    if od_arns:
        # First-poll quota check (warnings only). ListServiceQuotas has no resource-level permissions.
        statements.append(iam.PolicyStatement(
            sid="ReadSageMakerQuotas", actions=["servicequotas:ListServiceQuotas"], resources=["*"],
            conditions=in_regions))
    if not dry_run and od_arns:
        vpc_models = _vpc_model_statements(config, account)
        plain = sorted(a for a in od_arns if ":model/" not in a or a not in vpc_models["arns"])
        od_endpoints = sorted(a for a in od_arns if ":endpoint/" in a)
        statements.append(iam.PolicyStatement(
            sid="CreateOnDemandEndpoints",
            actions=["sagemaker:CreateEndpointConfig", "sagemaker:CreateEndpoint"],
            resources=sorted(od_arns)))
        # Tags are written only while creating, and only the controller's own keys.
        statements.append(iam.PolicyStatement(
            sid="TagOnDemandEndpoints", actions=["sagemaker:AddTags"], resources=sorted(od_arns),
            conditions={"ForAllValues:StringEquals": {"aws:TagKeys": [MANAGED_TAG[0], "xr:workload", VERSION_TAG]}}))
        # Delete and resize only endpoints that carry the controller's tag: the IAM counterpart of the
        # tag check in the code, so a controller can never remove an endpoint it did not create.
        statements.append(iam.PolicyStatement(
            sid="DeleteAndResizeOwnOnDemandEndpoints",
            actions=["sagemaker:DeleteEndpoint", "sagemaker:UpdateEndpointWeightsAndCapacities"],
            resources=od_endpoints,
            conditions={"StringEquals": {f"aws:ResourceTag/{MANAGED_TAG[0]}": MANAGED_TAG[1]}}))
        if [a for a in plain if ":model/" in a]:
            statements.append(iam.PolicyStatement(
                sid="CreateOnDemandModels", actions=["sagemaker:CreateModel"],
                resources=[a for a in plain if ":model/" in a]))
        statements += vpc_models["statements"]
        statements.append(iam.PolicyStatement(
            sid="PassEndpointExecutionRole", actions=["iam:PassRole"], resources=sorted(roles),
            conditions={"StringEquals": {"iam:PassedToService": "sagemaker.amazonaws.com"}}))
        statements += _scaling_statements("ScaleOnDemandEndpoints",
                                          ["application-autoscaling:RegisterScalableTarget",
                                           "application-autoscaling:DeregisterScalableTarget",
                                           "application-autoscaling:PutScalingPolicy"], in_regions, scoped)
        # Application Auto Scaling checks that the caller of RegisterScalableTarget on a variant holds
        # DescribeEndpointConfig and UpdateEndpointWeightsAndCapacities; the check reads the resource
        # (sandbox: allowed scoped to the endpoint and its config, refused for another endpoint).
        statements.append(iam.PolicyStatement(
            sid="ScalingPermissionValidationVariants", actions=["sagemaker:DescribeEndpointConfig"],
            resources=sorted(a for a in od_arns if ":endpoint-config/" in a)))
        statements += _alarm_statements(regions, account)
        if not scoped and any(w.blueprint and w.blueprint.scaling_metric for w in config.workloads):
            # configure_scaling registers the on-demand endpoint's target with Tags, which is also
            # authorized as TagResource (sandbox, round 16 L6: denied without this).
            statements.append(_tag_targets_statement(in_regions))
    if not dry_run and cold_ic_arns:
        # The controller only changes min capacity on cold (min = 0) inference components.
        if not scoped:
            statements.append(iam.PolicyStatement(
                sid="AdjustColdFallbackMinCapacity",
                actions=["application-autoscaling:RegisterScalableTarget"],
                resources=["*"], conditions=in_regions))
            # RegisterScalableTarget with Tags is also authorized as TagResource (sandbox, fix 20).
            if not any(s.sid == "TagScalableTargets" for s in statements):
                statements.append(_tag_targets_statement(in_regions))
        else:  # cold targets are created by their owner, who tags them xr:managed-by=xr-overflow
            statements.append(iam.PolicyStatement(
                sid="AdjustColdFallbackMinCapacityTagged", actions=["application-autoscaling:RegisterScalableTarget"],
                resources=["*"], conditions={"StringEquals": {**in_regions["StringEquals"],
                                                              f"aws:ResourceTag/{TAG_KEY}": TAG_VALUE}}))
        # Application Auto Scaling checks that the caller of RegisterScalableTarget on an inference
        # component holds UpdateInferenceComponentRuntimeConfig. That check has no resource: grants
        # scoped to the component's ARN or conditioned on its tag both fail it (sandbox, tagged and
        # untagged); only the Region condition is evaluated. So this one stays "*" in the Regions.
        statements.append(iam.PolicyStatement(
            sid="ScalingPermissionValidationSageMaker",
            actions=["sagemaker:UpdateInferenceComponentRuntimeConfig"],
            resources=["*"], conditions=in_regions))
        if not any(s.sid == "ScalingPermissionValidationAlarms" for s in statements):
            statements += _alarm_statements(regions, account)
    if scoped and not dry_run:
        autoscaled = [w.id for w in config.workloads if w.blueprint and w.blueprint.scaling_metric]
        if autoscaled:
            raise ValueError(f"scoped_scaling: workloads {autoscaled} set blueprint.scaling_metric, which needs the "
                             "controller to create and tag scalable targets. Remove scaling_metric (the controller "
                             "then sizes on-demand endpoints itself), or deploy without scoped_scaling.")
        statements += _scoped_guards()
    return statements


def _arns(region: str, account: str, kind: str, name: str) -> set[str]:
    # SageMaker writes resource names in lower case in ARNs; keep the configured case too.
    return {f"arn:aws:sagemaker:{region}:{account}:{kind}/{n}" for n in (name, name.lower())}


def _strip_environment(toml_text: str) -> str:
    """Blank the values of every [workloads.blueprint.environment] table, keeping the keys."""
    out, in_env = [], False
    for line in toml_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_env = stripped.endswith(".blueprint.environment]")
        elif in_env and "=" in stripped and not stripped.startswith("#"):
            line = line.split("=", 1)[0] + '= ""'
        out.append(line)
    return "\n".join(out) + "\n"


def _stage_bundle(config_path: Path, include_tools: bool = False) -> str:
    """Lambda code = the xr_overflow package, the config (renamed config.toml), and a current boto3.

    The boto3 in the Lambda Python runtime can lag the SageMaker API: in November 2026 it did not
    know ProductionVariant.InstancePools, so client-side validation rejected multi-type creates.
    """
    staging = Path(tempfile.mkdtemp(prefix="xr-overflow-bundle-"))
    # CDK copies the asset into cdk.out at synth; the staging copy (~100 MB) goes when the app exits.
    atexit.register(shutil.rmtree, staging, ignore_errors=True)
    # Operator tools stay out of the controller bundle; the dashboard bundle needs ui.py only.
    tools = ("capacity.py", "onboard.py", "ui_static") + (() if include_tools else ("ui.py",))
    shutil.copytree(SRC, staging / "xr_overflow", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", *tools))
    if include_tools:
        # The dashboard never needs the on-demand container environment values (they can hold
        # tokens): copy the config without them. The controller bundle keeps the full file.
        (staging / "config.toml").write_text(_strip_environment(config_path.read_text()))
    else:
        shutil.copyfile(config_path, staging / "config.toml")
    # EKS blueprint manifests are read by path at run time: bundle them under the same relative path.
    for w in load_config(str(config_path), env={}).workloads:
        if w.eks_blueprint:
            src = (config_path.parent / w.eks_blueprint.manifest).resolve()
            dst = staging / w.eks_blueprint.manifest
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    # Fixed argument list, no shell, nothing from the config or the environment: the only inputs are
    # this file's directory and a mkdtemp path. Resolved for the Lambda runtime (python3.14, arm64), not
    # for the host, from the pinned requirements file so the asset hash only changes on purpose.
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
           "--only-binary=:all:", "--platform", "manylinux2014_aarch64", "--python-version", "3.14",
           "--target", str(staging), "-r", str(Path(__file__).parent / "requirements-lambda.txt")]
    subprocess.check_call([*pip])  # nosec B603 - constant argument list, no shell
    return str(staging)
