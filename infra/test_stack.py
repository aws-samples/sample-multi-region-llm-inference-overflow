# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Synth checks for the CDK stack. Needs aws-cdk-lib (infra/requirements.txt), no AWS access.

Run from infra/:  python -m unittest test_stack -v
"""

import atexit
import json
import os
import re
import shutil
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from xr_overflow.config import load_config  # noqa: E402
from xr_overflow_stack import XrOverflowStack  # noqa: E402

EXAMPLE = ROOT / "config.example.toml"
ENV = cdk.Environment(account="111122223333", region="eu-central-1")


_OUT = tempfile.mkdtemp(prefix="xr-cdk-test-")
atexit.register(shutil.rmtree, _OUT, ignore_errors=True)  # each App would otherwise leave ~150 MB in /tmp


def synth(config=EXAMPLE, env=ENV, **kw) -> Template:
    app = cdk.App(outdir=tempfile.mkdtemp(dir=_OUT))
    stack = XrOverflowStack(app, "Test", config=load_config(str(config), env={}),
                            config_path=config, env=env, **kw)
    return Template.from_stack(stack)


ON_DEMAND = """
[[workloads]]
id = "llm"
home = "us-east-1"
allowed_regions = ["us-east-1", "us-west-2"]

[workloads.blueprint]
image = "img"
execution_role_arn = "arn:aws:iam::111122223333:role/endpoint"
instance_types = ["ml.g7.2xlarge"]

[workloads.endpoints.us-east-1]
name = "home"
min = 1

[workloads.endpoints.us-west-2]
name = "od-usw2"
on_demand = true
"""


def policy_actions(t: Template) -> set[str]:
    actions = set()
    for policy in t.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            a = st["Action"]
            actions |= set(a if isinstance(a, list) else [a])
    return actions


EKS = """
[[workloads]]
id = "llm"
home = "us-east-1"
allowed_regions = ["us-east-1", "us-west-2"]

[workloads.saturation]
per_copy_capacity = 8

[workloads.eks_blueprint]
manifest = "k8s/vllm.yaml"

[workloads.endpoints.us-east-1]
kind = "eks"
cluster = "ai-use1"
namespace = "llm"
deployment = "gemma"
url = "https://gemma.use1.example/v1/chat/completions"
auth = "sigv4:vpc-lattice-svcs"

[workloads.endpoints.us-west-2]
kind = "eks"
cluster = "ai-usw2"
namespace = "llm"
deployment = "gemma"
url = "https://gemma.usw2.example/v1/chat/completions"
auth = "sigv4:vpc-lattice-svcs"
on_demand = true
role_arn = "arn:aws:iam::444455556666:role/xr-cluster-access"
"""


def statement(t: Template, sid: str) -> dict:
    for policy in t.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            if st.get("Sid") == sid:
                return st
    raise AssertionError(f"no statement {sid}")


class StackTests(unittest.TestCase):
    def test_controller_function(self):
        t = synth()
        t.has_resource_properties("AWS::Lambda::Function", {
            "Handler": "xr_overflow.handler.handler",
            "Runtime": "python3.14",
            "ReservedConcurrentExecutions": 1,
            "Environment": {"Variables": {"XR_DRY_RUN": "true", "XR_CONFIG": "config.toml",
                                          "XR_TABLE": Match.any_value()}},
        })
        t.has_resource_properties("AWS::Lambda::EventInvokeConfig", {"MaximumRetryAttempts": 0})
        t.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(1 minute)"})

    def test_table_is_global_and_retained(self):
        t = synth(replica_regions=("eu-central-1", "us-east-1"))
        t.has_resource("AWS::DynamoDB::GlobalTable", {
            "DeletionPolicy": "Retain",
            "Properties": Match.object_like({
                "KeySchema": [{"AttributeName": "workload_id", "KeyType": "HASH"}],
                "Replicas": Match.array_with([Match.object_like({"Region": "us-east-1"}),
                                              Match.object_like({"Region": "eu-central-1"})]),
            }),
        })

    def test_dry_run_cannot_change_capacity(self):
        actions = policy_actions(synth())
        self.assertNotIn("application-autoscaling:RegisterScalableTarget", actions)
        self.assertNotIn("sagemaker:UpdateInferenceComponentRuntimeConfig", actions)
        self.assertIn("application-autoscaling:DescribeScalingActivities", actions)
        self.assertIn("logs:PutLogEvents", actions)  # custom role: logging must be granted explicitly

    def test_live_mode_scopes_writes_to_configured_regions(self):
        t = synth(dry_run=False)
        t.has_resource_properties("AWS::Lambda::Function", {
            "Environment": {"Variables": Match.object_like({"XR_DRY_RUN": "false"})}})
        # Application Auto Scaling validates the SageMaker permission without a resource ARN
        # (sandbox finding), so the grant is "*" limited to the configured Regions.
        st = statement(t, "ScalingPermissionValidationSageMaker")
        self.assertEqual(st["Resource"], "*")
        regions = st["Condition"]["StringEquals"]["aws:RequestedRegion"]
        self.assertEqual(sorted(regions), ["eu-central-1", "eu-north-1", "eu-south-2",
                                           "us-east-1", "us-east-2", "us-west-2"])
        regions = statement(t, "AdjustColdFallbackMinCapacity")["Condition"]["StringEquals"]["aws:RequestedRegion"]
        self.assertEqual(sorted(regions), ["eu-central-1", "eu-north-1", "eu-south-2",
                                           "us-east-1", "us-east-2", "us-west-2"])
        # Alarm writes: only Application Auto Scaling's target-tracking alarms (sandbox: enough for
        # its check, and a write to any other alarm is refused).
        st = statement(t, "ScalingPermissionValidationAlarms")
        self.assertEqual(sorted(st["Action"]), ["cloudwatch:DeleteAlarms", "cloudwatch:PutMetricAlarm"])
        self.assertEqual(len(st["Resource"]), 6)
        for r in st["Resource"]:
            self.assertRegex(json.dumps(r), r"alarm:TargetTracking-\*")
        self.assertEqual(statement(t, "ScalingPermissionValidationDescribeAlarms")["Action"], "cloudwatch:DescribeAlarms")

    def test_vpc_blueprint_allows_create_model_only_in_that_vpc(self):
        import tempfile
        vpc = ON_DEMAND.replace('instance_types = ["ml.g7.2xlarge"]\n', 'instance_types = ["ml.g7.2xlarge"]\n'
                                'network_isolation = true\n\n[workloads.blueprint.vpc.us-west-2]\n'
                                'subnets = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]\n'
                                'security_group_ids = ["sg-0123456789abcdef0"]\n', 1)
        self.assertIn("network_isolation", vpc)
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(vpc)
            t = synth(cfg, dry_run=False)
        sts = [s for p in t.find_resources("AWS::IAM::Policy").values()
               for s in p["Properties"]["PolicyDocument"]["Statement"]]
        creates = [s for s in sts if "sagemaker:CreateModel" in (s["Action"] if isinstance(s["Action"], list)
                                                                 else [s["Action"]])]
        self.assertEqual(len(creates), 1, creates)  # no unconditioned CreateModel next to the scoped one
        cond = creates[0]["Condition"]
        self.assertEqual(cond["ForAllValues:StringEquals"]["sagemaker:VpcSubnets"],
                         ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"])
        self.assertEqual(cond["ForAllValues:StringEquals"]["sagemaker:VpcSecurityGroupIds"], ["sg-0123456789abcdef0"])
        self.assertEqual(cond["Null"], {"sagemaker:VpcSubnets": "false", "sagemaker:VpcSecurityGroupIds": "false"})
        self.assertEqual(cond["Bool"], {"sagemaker:NetworkIsolation": "true"})
        for r in creates[0]["Resource"]:
            self.assertIn(":model/od-usw2", json.dumps(r))

    def test_isolation_without_vpc_allows_only_isolated_models(self):
        import tempfile
        iso = ON_DEMAND.replace('instance_types = ["ml.g7.2xlarge"]\n', 'instance_types = ["ml.g7.2xlarge"]\n'
                                'network_isolation = true\n', 1)
        self.assertIn("network_isolation", iso)
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(iso)
            t = synth(cfg, dry_run=False)
        sts = [s for p in t.find_resources("AWS::IAM::Policy").values()
               for s in p["Properties"]["PolicyDocument"]["Statement"]]
        creates = [s for s in sts if "sagemaker:CreateModel" in (s["Action"] if isinstance(s["Action"], list)
                                                                 else [s["Action"]])]
        self.assertEqual(len(creates), 1, creates)
        self.assertEqual(creates[0]["Condition"], {"Bool": {"sagemaker:NetworkIsolation": "true"}})

    def test_no_write_on_star_except_the_checks_without_a_resource(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            od = Path(d) / "config.toml"
            od.write_text(ON_DEMAND)
            for cfg, scoped in ((EXAMPLE, False), (EXAMPLE, True), (od, False), (od, True)):
                t = synth(cfg, dry_run=False, scoped_scaling=scoped)
                star = {}
                for p in t.find_resources("AWS::IAM::Policy").values():
                    for s in p["Properties"]["PolicyDocument"]["Statement"]:
                        if s["Effect"] == "Allow" and s["Resource"] == "*":
                            acts = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
                            star[s["Sid"]] = acts
                writes = {a for acts in star.values() for a in acts
                          if not a.split(":")[1].startswith(("Describe", "List", "Get"))}
                # Application Auto Scaling target ARNs hold a generated ID, and the SageMaker
                # component check has no resource: those are the only writes left on "*".
                # TagResource (unscoped only) is what RegisterScalableTarget with Tags also needs; it is
                # limited to the controller's own tag key.
                self.assertLessEqual(writes, {"application-autoscaling:RegisterScalableTarget",
                                              "application-autoscaling:DeregisterScalableTarget",
                                              "application-autoscaling:PutScalingPolicy",
                                              "application-autoscaling:TagResource",
                                              "sagemaker:UpdateInferenceComponentRuntimeConfig"}, (scoped, star))
                if "TagScalableTargets" in star:
                    self.assertFalse(scoped, "TagResource is only needed by the unscoped role")
                self.assertNotIn("sagemaker:UpdateEndpointWeightsAndCapacities", writes)
                self.assertNotIn("cloudwatch:PutMetricAlarm", writes)

    def test_live_mode_can_size_its_own_on_demand_endpoints(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(ON_DEMAND)
            tpl = synth(cfg, dry_run=False)
            create = statement(tpl, "CreateOnDemandEndpoints")
            delete = statement(tpl, "DeleteAndResizeOwnOnDemandEndpoints")
            tag = statement(tpl, "TagOnDemandEndpoints")
        self.assertIn("sagemaker:UpdateEndpointWeightsAndCapacities", delete["Action"])
        self.assertIn("sagemaker:DeleteEndpoint", delete["Action"])
        # Delete and resize only endpoints that carry the controller's tag.
        self.assertEqual(delete["Condition"]["StringEquals"]["aws:ResourceTag/xr:managed-by"], "xr-overflow")
        # AddTags is limited to the controller's own tag keys.
        self.assertIn("xr:managed-by", tag["Condition"]["ForAllValues:StringEquals"]["aws:TagKeys"])
        for st in (create, delete, tag):
            resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
            self.assertTrue(resources)
            for r in resources:  # only the configured on-demand endpoint names, never "*"
                self.assertIn("od-usw2", json.dumps(r))
        # The endpoint ARN is exact; only model and endpoint-config carry the digest wildcard.
        arns = json.dumps(delete["Resource"])
        self.assertNotIn("endpoint/od-usw2-*", arns)
        self.assertIn("endpoint/od-usw2", arns)

    def test_per_type_capacity_can_read_endpoint_configs_only_when_set(self):
        import tempfile
        typed = ON_DEMAND + "\n[workloads.saturation]\nper_copy_capacity = 32\n" \
                            "per_copy_capacity_by_type = { \"ml.g7e.2xlarge\" = 56 }\n"
        with tempfile.TemporaryDirectory() as d:
            for text, expect in ((ON_DEMAND, False), (typed, True)):
                cfg = Path(d) / "config.toml"
                cfg.write_text(text)
                t = synth(cfg)  # dry run: a read-only grant
                sids = {st.get("Sid") for p in t.find_resources("AWS::IAM::Policy").values()
                        for st in p["Properties"]["PolicyDocument"]["Statement"]}
                self.assertEqual("ReadEndpointConfigInstanceTypes" in sids, expect)
                if expect:
                    st = statement(t, "ReadEndpointConfigInstanceTypes")
                    self.assertEqual(st["Action"], "sagemaker:DescribeEndpointConfig")
                    self.assertTrue(all(":endpoint-config/*" in json.dumps(r) for r in st["Resource"]))

    def test_eks_endpoints_get_describe_cluster_and_assume_role_only(self):
        """EKS Regions need eks:DescribeCluster (and sts:AssumeRole for another account's cluster); the
        Kubernetes side is the access entry. A workload that is all EKS has no SageMaker statements."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(EKS)
            (Path(d) / "k8s").mkdir()
            shutil.copyfile(ROOT / "k8s" / "vllm.yaml", Path(d) / "k8s" / "vllm.yaml")  # bundled next to the config
            t = synth(cfg, dry_run=False)
            sts = {st.get("Sid"): st for p in t.find_resources("AWS::IAM::Policy").values()
                   for st in p["Properties"]["PolicyDocument"]["Statement"]}
            self.assertEqual(sorted(sts["DescribeEksClusters"]["Resource"]),
                             ["arn:aws:eks:us-east-1:111122223333:cluster/ai-use1",
                              "arn:aws:eks:us-west-2:111122223333:cluster/ai-usw2"])
            self.assertEqual(sts["DescribeEksClusters"]["Action"], "eks:DescribeCluster")
            self.assertEqual(sts["AssumeEksClusterRoles"]["Resource"], "arn:aws:iam::444455556666:role/xr-cluster-access")
            self.assertNotIn("ObserveConfiguredEndpoints", sts)
            self.assertNotIn("CreateOnDemandEndpoints", sts)
            # Saturation reads vLLM metrics in both Regions.
            self.assertEqual(sorted(sts["ReadTriggerMetrics"]["Condition"]["StringEquals"]["aws:RequestedRegion"]),
                             ["us-east-1", "us-west-2"])
            actions = {a for st in sts.values() for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])}
            self.assertFalse(any(a.startswith("sagemaker:") for a in actions), actions)

    def test_autoscaled_on_demand_endpoints_can_tag_their_target(self):
        """configure_scaling registers the on-demand target with Tags, authorized as TagResource too."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(ON_DEMAND)
            t = synth(cfg, dry_run=False)
            self.assertNotIn("TagScalableTargets", {st.get("Sid") for p in t.find_resources("AWS::IAM::Policy").values()
                                                   for st in p["Properties"]["PolicyDocument"]["Statement"]})
            cfg.write_text(ON_DEMAND.replace('instance_types = ["ml.g7.2xlarge"]', 'instance_types = ["ml.g7.2xlarge"]\n'
                                             'scaling_metric = "SageMakerVariantInvocationsPerInstance"\nscaling_target = 5.0'))
            t = synth(cfg, dry_run=False)
            sts = [st for p in t.find_resources("AWS::IAM::Policy").values()
                   for st in p["Properties"]["PolicyDocument"]["Statement"] if st.get("Sid") == "TagScalableTargets"]
            self.assertEqual(len(sts), 1)
            self.assertEqual(sts[0]["Action"], "application-autoscaling:TagResource")
            self.assertEqual(sts[0]["Condition"]["ForAllValues:StringEquals"]["aws:TagKeys"], ["xr:managed-by"])

    def test_scoped_scaling_uses_tags_and_never_tags(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(ON_DEMAND)
            t = synth(cfg, dry_run=False, scoped_scaling=True)
            sts = {st.get("Sid"): st for p in t.find_resources("AWS::IAM::Policy").values()
                   for st in p["Properties"]["PolicyDocument"]["Statement"]}
            self.assertNotIn("ScaleOnDemandEndpoints", sts)  # no unconditioned grant left
            tagged = sts["ScaleOnDemandEndpointsTagged"]["Condition"]["StringEquals"]
            self.assertEqual(tagged["aws:ResourceTag/xr:managed-by"], "xr-overflow")
            self.assertEqual(sts["NeverTagScalableTargets"]["Effect"], "Deny")
            self.assertEqual(sorted(sts["NeverTagScalableTargets"]["Action"]),
                             ["application-autoscaling:TagResource", "application-autoscaling:UntagResource"])
            cfg.write_text(ON_DEMAND.replace('instance_types = ["ml.g7.2xlarge"]', 'instance_types = ["ml.g7.2xlarge"]\n'
                                             'scaling_metric = "SageMakerVariantInvocationsPerInstance"\nscaling_target = 5.0'))
            with self.assertRaises(ValueError):
                synth(cfg, dry_run=False, scoped_scaling=True)

    def test_instance_cap_alarm_only_with_a_cap(self):
        import tempfile
        self.assertEqual(synth().find_resources("AWS::CloudWatch::Alarm"), {})
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text("[limits]\nmax_total_instances = 6\n" + ON_DEMAND)
            synth(cfg).has_resource_properties("AWS::CloudWatch::Alarm", {
                "MetricName": "managed_units", "Namespace": "XrOverflow", "Threshold": 6,
                "ComparisonOperator": "GreaterThanOrEqualToThreshold"})

    def test_dashboard_is_optional(self):
        t = synth()
        for kind in ("AWS::Cognito::UserPool", "AWS::CloudFront::Distribution", "AWS::ApiGatewayV2::Api"):
            self.assertEqual(t.find_resources(kind), {}, kind)

    def test_dashboard_is_gated_and_read_only(self):
        t = synth(dashboard=True, dashboard_domain_prefix="xr-test-ops")
        # Sign-in: administrators create users, MFA required, a public client using PKCE.
        t.has_resource_properties("AWS::Cognito::UserPool", {
            "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True}, "MfaConfiguration": "ON",
            "EnabledMfas": ["SOFTWARE_TOKEN_MFA"]})
        t.has_resource_properties("AWS::Cognito::UserPoolClient", {
            "GenerateSecret": False, "AllowedOAuthFlows": ["code"], "AllowedOAuthFlowsUserPoolClient": True})
        t.has_resource_properties("AWS::Cognito::UserPoolGroup", {"GroupName": "xr-overflow-operators"})
        # Every API route needs a verified Cognito token.
        routes = t.find_resources("AWS::ApiGatewayV2::Route")
        self.assertEqual(sorted(r["Properties"]["RouteKey"] for r in routes.values()),
                         ["GET /api/decisions", "GET /api/metrics", "GET /api/snapshot"])
        for r in routes.values():
            self.assertEqual(r["Properties"]["AuthorizationType"], "JWT")
        t.has_resource_properties("AWS::ApiGatewayV2::Authorizer", {"AuthorizerType": "JWT"})
        # Static files: private bucket, read by CloudFront only (origin access control).
        t.has_resource_properties("AWS::S3::Bucket", {"PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True,
            "RestrictPublicBuckets": True}})
        t.has_resource_properties("AWS::CloudFront::OriginAccessControl", Match.any_value())
        dist = next(iter(t.find_resources("AWS::CloudFront::Distribution").values()))["Properties"]
        self.assertEqual(dist["DistributionConfig"]["CacheBehaviors"][0]["PathPattern"], "/api/*")
        self.assertEqual(dist["DistributionConfig"]["CacheBehaviors"][0]["AllowedMethods"], ["GET", "HEAD"])
        # The dashboard Lambda can only read.
        fn = next(k for k, v in t.find_resources("AWS::Lambda::Function").items()
                  if v["Properties"].get("Handler") == "xr_overflow.ui.lambda_handler")
        role = t.find_resources("AWS::Lambda::Function")[fn]["Properties"]["Role"]["Fn::GetAtt"][0]
        actions = set()
        for p in t.find_resources("AWS::IAM::Policy").values():
            if {"Ref": role} in p["Properties"]["Roles"]:
                for st in p["Properties"]["PolicyDocument"]["Statement"]:
                    a = st["Action"]
                    actions |= set(a if isinstance(a, list) else [a])
        self.assertTrue(actions)
        allowed = re.compile(r"^(sagemaker:(Describe\w+|List\w+)|application-autoscaling:Describe\w+|eks:DescribeCluster|"
                             r"ec2:DescribeCapacityReservations|"
                             r"cloudwatch:GetMetricData|logs:(FilterLogEvents|CreateLogStream|PutLogEvents)|"
                             r"dynamodb:GetItem)$")
        self.assertEqual({a for a in actions if not allowed.match(a)}, set())

    def test_dashboard_production_options(self):
        us_east_1 = cdk.Environment(account="111122223333", region="us-east-1")
        with self.assertRaises(ValueError):  # a CloudFront web ACL exists only in us-east-1
            synth(dashboard=True, dashboard_domain_prefix="x", dashboard_options={"waf": True})
        t = synth(env=us_east_1, dashboard=True, dashboard_domain_prefix="xr-test-ops", dashboard_options={
            "allowed_cidrs": ("203.0.113.0/24", "2001:db8::/32"), "cdn_logs": True,
            "domain_name": "ops.example.com",
            "certificate_arn": "arn:aws:acm:us-east-1:111122223333:certificate/abc"})
        acl = next(iter(t.find_resources("AWS::WAFv2::WebACL").values()))["Properties"]
        self.assertEqual(acl["Scope"], "CLOUDFRONT")
        self.assertEqual(acl["DefaultAction"], {"Allow": {}})
        names = [r["Name"] for r in sorted(acl["Rules"], key=lambda r: r["Priority"])]
        self.assertEqual(names, ["BlockOutsideAllowList", "AWSManagedRulesCommonRuleSet",
                                 "AWSManagedRulesKnownBadInputsRuleSet", "RatePerIp"])
        self.assertEqual(len(t.find_resources("AWS::WAFv2::IPSet")), 2)  # IPv4 and IPv6
        d = next(iter(t.find_resources("AWS::CloudFront::Distribution").values()))["Properties"]["DistributionConfig"]
        self.assertEqual(d["Aliases"], ["ops.example.com"])
        self.assertEqual(d["ViewerCertificate"]["MinimumProtocolVersion"], "TLSv1.2_2021")
        self.assertIn("Logging", d)
        self.assertIn("WebACLId", d)
        client = next(iter(t.find_resources("AWS::Cognito::UserPoolClient").values()))["Properties"]
        self.assertEqual(client["CallbackURLs"], ["https://ops.example.com/"])
        with self.assertRaises(ValueError):
            synth(dashboard=True, dashboard_domain_prefix="x", dashboard_options={"domain_name": "a.example.com"})

    def test_dashboard_mfa_setting(self):
        t = synth(dashboard=True, dashboard_domain_prefix="xr-test-ops", dashboard_mfa="optional")
        t.has_resource_properties("AWS::Cognito::UserPool", {"MfaConfiguration": "OPTIONAL",
                                                             "EnabledMfas": ["SOFTWARE_TOKEN_MFA"]})
        t = synth(dashboard=True, dashboard_domain_prefix="xr-test-ops", dashboard_mfa="off")
        t.has_resource_properties("AWS::Cognito::UserPool", {"MfaConfiguration": "OFF"})
        with self.assertRaises(ValueError):
            synth(dashboard=True, dashboard_domain_prefix="xr-test-ops", dashboard_mfa="maybe")

    def test_bundle_contains_package_and_config(self):
        from xr_overflow_stack import _stage_bundle
        staged = Path(_stage_bundle(EXAMPLE))
        self.assertTrue((staged / "config.toml").is_file())
        self.assertTrue((staged / "xr_overflow" / "handler.py").is_file())
        self.assertTrue((staged / "botocore").is_dir())  # runtime boto3 lacks InstancePools
        self.assertFalse(list((staged / "xr_overflow").rglob("*.pyc")))
        for tool in ("ui.py", "ui_static", "capacity.py", "onboard.py"):  # operator tools, not the controller
            self.assertFalse((staged / "xr_overflow" / tool).exists(), tool)


class TableRemoval(unittest.TestCase):
    def test_default_retains_the_table(self):
        tables = synth().find_resources("AWS::DynamoDB::GlobalTable")
        self.assertEqual(len(tables), 1)
        for r in tables.values():
            self.assertEqual(r["DeletionPolicy"], "Retain")
            for replica in r["Properties"]["Replicas"]:
                self.assertTrue(replica["DeletionProtectionEnabled"])

    def test_destroy_for_demo(self):
        tables = synth(table_removal="destroy").find_resources("AWS::DynamoDB::GlobalTable")
        self.assertEqual(len(tables), 1)
        for r in tables.values():
            self.assertEqual(r["DeletionPolicy"], "Delete")
            # main (0d3fcae) turned deletion protection on; a demo table must be deletable with the stack
            for replica in r["Properties"]["Replicas"]:
                self.assertFalse(replica.get("DeletionProtectionEnabled", False))

    def test_app_rejects_an_unknown_value(self):
        env = dict(os.environ, CDK_OUTDIR=tempfile.mkdtemp(), CDK_CONTEXT_JSON=json.dumps(
            {"table_removal": "bogus", "config": "config.example.toml", "skip_validation": "true"}))
        r = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "app.py")], env=env,
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("table_removal", r.stderr)


if __name__ == "__main__":
    unittest.main()


class HyperPodInstanceGroupPolicy(unittest.TestCase):
    def test_instance_group_adds_cluster_update_and_pass_role(self):
        """A HyperPod standby whose GPU group the controller scales needs DescribeCluster/UpdateCluster, the
        BatchAdd/BatchDeleteClusterNodes that a count change is also authorized as, and the cluster events,
        on the Region's HyperPod clusters, plus PassRole for the groups' execution roles, to SageMaker only."""
        import tempfile
        cfg_text = """
[[workloads]]
id = "llm"
home = "us-east-1"
allowed_regions = ["us-east-1", "us-west-2"]
[workloads.endpoints.us-east-1]
kind = "eks"
cluster = "hp-use1"
namespace = "llm"
deployment = "gemma"
url = "https://runtime.sagemaker.us-east-1.amazonaws.com/endpoints/g/invocations"
auth = "sigv4:sagemaker"
hyperpod = true
[workloads.endpoints.us-west-2]
kind = "eks"
cluster = "hp-usw2"
namespace = "llm"
deployment = "gemma"
url = "https://runtime.sagemaker.us-west-2.amazonaws.com/endpoints/g/invocations"
auth = "sigv4:sagemaker"
hyperpod = true
hyperpod_cluster = "xr-hp"
hyperpod_instance_group = "gpu"
min = 0
"""
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(cfg_text)
            t = synth(cfg, dry_run=False)
            sts = {st.get("Sid"): st for p in t.find_resources("AWS::IAM::Policy").values()
                   for st in p["Properties"]["PolicyDocument"]["Statement"]}
            self.assertEqual(sorted(sts["ScaleHyperPodInstanceGroups"]["Action"]),
                             ["sagemaker:AddTags", "sagemaker:BatchAddClusterNodes", "sagemaker:BatchDeleteClusterNodes",
                              "sagemaker:DeleteTags", "sagemaker:DescribeCluster", "sagemaker:DescribeClusterEvent", "sagemaker:ListClusterEvents",
                              "sagemaker:ListTags", "sagemaker:UpdateCluster"])
            self.assertEqual(sts["ScaleHyperPodInstanceGroups"]["Resource"], "arn:aws:sagemaker:us-west-2:111122223333:cluster/*")
            self.assertEqual(sts["PassHyperPodExecutionRoles"]["Condition"], {"StringEquals": {"iam:PassedToService": "sagemaker.amazonaws.com"}})
        t2 = synth(EXAMPLE, dry_run=False)
        sids = {st.get("Sid") for p in t2.find_resources("AWS::IAM::Policy").values() for st in p["Properties"]["PolicyDocument"]["Statement"]}
        self.assertNotIn("ScaleHyperPodInstanceGroups", sids)

    def test_dashboard_reads_eks_and_hyperpod_clusters(self):
        """The dashboard observes EKS Regions as the controller does: DescribeCluster on the configured clusters
        and the HyperPod cluster reads (never UpdateCluster); the Kubernetes side is the --readonly access entry."""
        import tempfile
        cfg_text = """
[[workloads]]
id = "llm"
home = "us-east-1"
allowed_regions = ["us-east-1", "us-west-2"]
[workloads.endpoints.us-east-1]
kind = "eks"
cluster = "home-use1"
namespace = "llm"
deployment = "vllm"
url = "https://llm.example.com/v1/chat/completions"
auth = "none"
[workloads.endpoints.us-west-2]
kind = "eks"
cluster = "hp-usw2"
namespace = "llm"
deployment = "gemma"
url = "https://runtime.sagemaker.us-west-2.amazonaws.com/endpoints/g/invocations"
auth = "sigv4:sagemaker"
hyperpod = true
hyperpod_cluster = "xr-hp"
hyperpod_instance_group = "gpu"
min = 0
"""
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.toml"
            cfg.write_text(cfg_text)
            t = synth(cfg, dry_run=False, dashboard=True)
            fn = next(k for k, v in t.find_resources("AWS::Lambda::Function").items()
                      if v["Properties"].get("Handler") == "xr_overflow.ui.lambda_handler")
            role = t.find_resources("AWS::Lambda::Function")[fn]["Properties"]["Role"]["Fn::GetAtt"][0]
            sts = {st.get("Sid"): st for p in t.find_resources("AWS::IAM::Policy").values()
                   if {"Ref": role} in p["Properties"]["Roles"] for st in p["Properties"]["PolicyDocument"]["Statement"]}
            self.assertEqual(sorted(sts["ReadEksClusters"]["Resource"]),
                             ["arn:aws:eks:us-east-1:111122223333:cluster/home-use1", "arn:aws:eks:us-west-2:111122223333:cluster/hp-usw2"])
            self.assertEqual(sorted(sts["ReadHyperPodClusters"]["Action"]),
                             ["sagemaker:DescribeCluster", "sagemaker:DescribeClusterEvent", "sagemaker:ListClusterEvents"])
            self.assertEqual(sts["ReadHyperPodClusters"]["Resource"], "arn:aws:sagemaker:us-west-2:111122223333:cluster/*")
            self.assertNotIn("AssumeEksClusterRoles", sts)
            self.assertTrue(any(k.startswith("DashboardDashboardApiRoleArn") for k in t.find_outputs("*")))
