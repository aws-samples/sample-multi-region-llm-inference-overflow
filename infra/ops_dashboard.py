# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Optional hosted operations dashboard: CloudFront + Amazon Cognito sign-in, read-only API.

    cdk deploy -c dashboard=true [-c dashboard_domain_prefix=<unique prefix>]

Request path:

    browser --HTTPS--> CloudFront --/ (static page)---------> S3 bucket (private, origin access control)
                                  --/api/* + JWT-----------> API Gateway HTTP API (JWT authorizer:
                                                             Cognito issuer + this app client)
                                                             --> read-only Lambda (checks the
                                                                 operators group, then reads AWS)

- Sign-in: Cognito managed sign-in page, authorization code flow with PKCE, no client secret.
  No self sign-up: an administrator creates each user and adds them to the operators group.
  MFA (authenticator app) is required unless dashboard_mfa says otherwise.
- Authentication is checked by API Gateway (token signature, issuer, expiry, app client);
  authorization by the Lambda (group membership). The static page holds no data.
- The Lambda role can only read: the state item, the configured endpoints and components,
  scaling activities, metrics, and the controller's log group.
"""

from __future__ import annotations

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, Token
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_wafv2 as wafv2
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authorizers
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from constructs import Construct

from xr_overflow.config import Config

OPERATORS_GROUP = "xr-overflow-operators"
# required (default): every user enrolls an authenticator app at first sign-in.
# optional: users may add one (with the Cognito API); the sign-in page does not ask for it.
# off: password only.
MFA_MODES = {"required": cognito.Mfa.REQUIRED, "optional": cognito.Mfa.OPTIONAL, "off": cognito.Mfa.OFF}


class OpsDashboard(Construct):
    def __init__(self, scope: Construct, construct_id: str, *, config: Config, table: ddb.ITableV2,
                 controller_log_group: logs.ILogGroup, code: lambda_.Code, static_dir: str,
                 domain_prefix: str | None = None, mfa: str = "required",
                 router_metrics_region: str | None = None, waf: bool = False,
                 allowed_cidrs: tuple[str, ...] = (), cdn_logs: bool = False,
                 domain_name: str | None = None, certificate_arn: str | None = None) -> None:
        super().__init__(scope, construct_id)
        stack = Stack.of(self)
        prefix = domain_prefix or f"xr-overflow-ops-{stack.account}"
        if (domain_name is None) != (certificate_arn is None):
            raise ValueError("dashboard_domain_name and dashboard_certificate_arn go together")
        if allowed_cidrs:
            waf = True
        if waf and not Token.is_unresolved(stack.region) and stack.region != "us-east-1":
            raise ValueError("AWS WAF for CloudFront must be created in us-east-1: deploy the stack there, "
                             "or attach a web ACL you created in us-east-1 yourself")
        if mfa not in MFA_MODES:
            raise ValueError(f"dashboard_mfa must be one of {', '.join(MFA_MODES)}, not {mfa!r}")

        # --- Identity: admin-created users only, MFA required --------------------------------
        pool = cognito.UserPool(
            self, "Users",
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            mfa=MFA_MODES[mfa],
            mfa_second_factor=None if mfa == "off" else cognito.MfaSecondFactor(otp=True, sms=False),
            password_policy=cognito.PasswordPolicy(min_length=14, require_lowercase=True, require_uppercase=True,
                                                   require_digits=True, require_symbols=True,
                                                   temp_password_validity=Duration.days(3)),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            feature_plan=cognito.FeaturePlan.LITE,
            deletion_protection=False,
            removal_policy=RemovalPolicy.DESTROY,
        )
        cognito.CfnUserPoolGroup(self, "Operators", user_pool_id=pool.user_pool_id, group_name=OPERATORS_GROUP,
                                 description="May view the xr-overflow operations dashboard (read-only)")
        domain = pool.add_domain("SignIn", cognito_domain=cognito.CognitoDomainOptions(domain_prefix=prefix))
        cognito_url = f"https://{prefix}.auth.{stack.region}.amazoncognito.com"

        log_bucket = None
        if cdn_logs:
            # CloudFront standard logs need ACLs on the target bucket (BUCKET_OWNER_PREFERRED).
            log_bucket = s3.Bucket(
                self, "CdnLogs", block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
                encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
                object_ownership=s3.ObjectOwnership.BUCKET_OWNER_PREFERRED,
                versioned=True,
                lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(365),
                                                  noncurrent_version_expiration=Duration.days(30))],
                removal_policy=RemovalPolicy.RETAIN)
            why = "This bucket receives the distribution's access logs; logging it to itself or another bucket adds nothing."
            lb = log_bucket.node.default_child
            lb.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_18", "comment": why}]})
            lb.add_metadata("guard", {"SuppressedRules": ["S3_BUCKET_LOGGING_ENABLED"]})
            acl = ("CloudFront standard logging writes through the bucket ACL (log-delivery-write); the bucket blocks "
                   "public access and the ACL grants only the log delivery account.")
            lb.add_metadata("cdk_nag", {"rules_to_suppress": [{"id": "AwsSolutions-S1", "reason": why},
                                                              {"id": "W3045", "reason": acl}]})
            lb.add_metadata("cfn-lint", {"config": {"ignore_checks": ["W3045"]}})
            log_bucket.policy.node.default_child.add_metadata("guard", {"SuppressedRules": ["S3_BUCKET_SSL_REQUESTS_ONLY"]})

        # --- Static page: private bucket, served only through CloudFront ---------------------
        # With dashboard_access_logs the page bucket's own access logs go to the same log bucket.
        bucket = s3.Bucket(
            self, "Site",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            server_access_logs_bucket=log_bucket,
            server_access_logs_prefix="site-access-logs/" if log_bucket else None,
        )

        # --- Read-only API ---------------------------------------------------------------------
        role = iam.Role(self, "ApiRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                        description="xr-overflow dashboard: read-only")
        for st in dashboard_statements(config, stack.account, controller_log_group.log_group_arn):
            role.add_to_policy(st)
        table.grant(role, "dynamodb:GetItem")
        api_logs = logs.LogGroup(self, "ApiFunctionLogs", retention=logs.RetentionDays.ONE_MONTH,
                                 removal_policy=RemovalPolicy.DESTROY)
        api_logs.grant_write(role)
        fn = lambda_.Function(
            self, "Api",
            runtime=lambda_.Runtime.PYTHON_3_14,
            architecture=lambda_.Architecture.ARM_64,
            handler="xr_overflow.ui.lambda_handler",
            code=code,
            role=role,
            memory_size=512,
            timeout=Duration.seconds(29),
            reserved_concurrent_executions=2,
            log_group=api_logs,
            environment={"XR_CONFIG": "config.toml", "XR_TABLE": table.table_name,
                         "XR_LOG_GROUP": controller_log_group.log_group_name,
                         "XR_REQUIRED_GROUP": OPERATORS_GROUP,
                         **({"XR_ROUTER_METRICS_REGION": router_metrics_region} if router_metrics_region else {})},
        )

        api = apigw.HttpApi(self, "Http", create_default_stage=False,
                            description="xr-overflow dashboard: read-only snapshot")
        access_logs = logs.LogGroup(self, "ApiAccessLogs", retention=logs.RetentionDays.ONE_YEAR,
                                    removal_policy=RemovalPolicy.RETAIN)  # an audit trail outlives the stack
        stage = apigw.CfnStage(
            self, "Stage", api_id=api.api_id, stage_name="$default", auto_deploy=True,
            default_route_settings=apigw.CfnStage.RouteSettingsProperty(throttling_rate_limit=5,
                                                                         throttling_burst_limit=10),
            access_log_settings=apigw.CfnStage.AccessLogSettingsProperty(
                destination_arn=access_logs.log_group_arn,
                format='{"requestId":"$context.requestId","ip":"$context.identity.sourceIp",'
                       '"time":"$context.requestTime","route":"$context.routeKey","status":"$context.status",'
                       '"user":"$context.authorizer.claims.username","error":"$context.authorizer.error"}'))

        # --- CDN in front of both --------------------------------------------------------------
        headers = cloudfront.ResponseHeadersPolicy(
            self, "Headers",
            security_headers_behavior=cloudfront.ResponseSecurityHeadersBehavior(
                content_security_policy=cloudfront.ResponseHeadersContentSecurityPolicy(
                    content_security_policy=(
                        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                        f"connect-src 'self' {cognito_url}; frame-ancestors 'none'; base-uri 'none'; "
                        "form-action 'none'"), override=True),
                content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
                frame_options=cloudfront.ResponseHeadersFrameOptions(
                    frame_option=cloudfront.HeadersFrameOption.DENY, override=True),
                referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
                    referrer_policy=cloudfront.HeadersReferrerPolicy.NO_REFERRER, override=True),
                strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=Duration.days(365), include_subdomains=True, override=True)))
        # The token must reach API Gateway. CloudFront forwards Authorization only when it is part
        # of the cache key; a 1 s maximum keeps each user's responses effectively uncached.
        api_cache = cloudfront.CachePolicy(
            self, "ApiCache", min_ttl=Duration.seconds(0), default_ttl=Duration.seconds(0),
            max_ttl=Duration.seconds(1),
            header_behavior=cloudfront.CacheHeaderBehavior.allow_list("Authorization"),
            query_string_behavior=cloudfront.CacheQueryStringBehavior.allow_list("before", "hours"),
            cookie_behavior=cloudfront.CacheCookieBehavior.none())
        web_acl = _web_acl(self, allowed_cidrs) if waf else None
        extra: dict = {}
        if domain_name:
            extra.update(domain_names=[domain_name],
                         certificate=acm.Certificate.from_certificate_arn(self, "Cert", certificate_arn),
                         minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021)
        dist = cloudfront.Distribution(
            self, "Cdn",
            comment="xr-overflow operations dashboard",
            default_root_object="index.html",
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            web_acl_id=web_acl.attr_arn if web_acl else None,
            enable_logging=cdn_logs, log_bucket=log_bucket, log_file_prefix="cloudfront/" if cdn_logs else None,
            **extra,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=headers),
            additional_behaviors={"/api/*": cloudfront.BehaviorOptions(
                origin=origins.HttpOrigin(f"{api.api_id}.execute-api.{stack.region}.amazonaws.com",
                                          protocol_policy=cloudfront.OriginProtocolPolicy.HTTPS_ONLY),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                cache_policy=api_cache,
                response_headers_policy=headers)},
        )
        site_url = f"https://{domain_name or dist.distribution_domain_name}/"

        client = pool.add_client(
            "Dashboard",
            generate_secret=False,  # a browser app cannot keep a secret: PKCE instead
            # The hosted sign-in page uses the authorization-code flow with PKCE; no direct
            # InitiateAuth (SRP) flow, so sign-in only happens through the page the WAF protects.
            auth_flows=cognito.AuthFlow(user_srp=False, user_password=False),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL],
                callback_urls=[site_url], logout_urls=[site_url]),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            prevent_user_existence_errors=True,
            access_token_validity=Duration.minutes(60),
            id_token_validity=Duration.minutes(60),
            refresh_token_validity=Duration.hours(8),
            enable_token_revocation=True,
        )

        # API Gateway verifies the token: signature (pool's keys), issuer, expiry, and this app client.
        authorizer = authorizers.HttpUserPoolAuthorizer("Cognito", pool, user_pool_clients=[client])
        integration = integrations.HttpLambdaIntegration("Snapshot", fn)
        for path in ("/api/snapshot", "/api/decisions", "/api/metrics"):  # read-only, all behind the authorizer
            api.add_routes(path=path, methods=[apigw.HttpMethod.GET], authorizer=authorizer, integration=integration)

        s3deploy.BucketDeployment(
            self, "Deploy",
            destination_bucket=bucket,
            sources=[s3deploy.Source.asset(static_dir),
                     s3deploy.Source.json_data("ui-config.json", {"auth": {
                         "domain": cognito_url, "clientId": client.user_pool_client_id,
                         "redirectUri": site_url, "scopes": "openid email", "group": OPERATORS_GROUP}})],
            distribution=dist, distribution_paths=["/*"],
            prune=True,
        )

        _document_cdk_helpers(Stack.of(self))
        bucket.policy.node.default_child.add_metadata("guard", {"SuppressedRules": ["S3_BUCKET_SSL_REQUESTS_ONLY"]})
        CfnOutput(self, "DashboardUrl", value=site_url)
        CfnOutput(self, "DashboardUserPoolId", value=pool.user_pool_id)
        CfnOutput(self, "DashboardOperatorsGroup", value=OPERATORS_GROUP)
        CfnOutput(self, "DashboardApiRoleArn", value=role.role_arn,
                  description="Grant this role read-only cluster access for EKS endpoints (eks_access grant --readonly)")
        self.url, self.user_pool, self.client, self.api, self.function = site_url, pool, client, api, fn
        self.domain = domain
        _document(bucket, dist, fn, api_logs, access_logs, pool, role)


def _web_acl(scope: Construct, allowed_cidrs: tuple[str, ...]) -> wafv2.CfnWebACL:
    """CloudFront web ACL: AWS managed common and known-bad-inputs rules, a per-IP rate limit, and
    (optional) an IP allow list: requests from other addresses are blocked before the sign-in page."""
    def vis(name):
        return wafv2.CfnWebACL.VisibilityConfigProperty(cloud_watch_metrics_enabled=True, metric_name=name,
                                                        sampled_requests_enabled=True)

    def managed(name, priority):
        return wafv2.CfnWebACL.RuleProperty(
            name=name, priority=priority, override_action=wafv2.CfnWebACL.OverrideActionProperty(none={}),
            statement=wafv2.CfnWebACL.StatementProperty(managed_rule_group_statement=wafv2.CfnWebACL
                                                        .ManagedRuleGroupStatementProperty(vendor_name="AWS", name=name)),
            visibility_config=vis(name))
    rules = [managed("AWSManagedRulesCommonRuleSet", 10), managed("AWSManagedRulesKnownBadInputsRuleSet", 20),
             wafv2.CfnWebACL.RuleProperty(
                 name="RatePerIp", priority=30, action=wafv2.CfnWebACL.RuleActionProperty(block={}),
                 statement=wafv2.CfnWebACL.StatementProperty(rate_based_statement=wafv2.CfnWebACL
                                                             .RateBasedStatementProperty(limit=300, aggregate_key_type="IP")),
                 visibility_config=vis("RatePerIp"))]
    default = wafv2.CfnWebACL.DefaultActionProperty(allow={})
    if allowed_cidrs:  # an IP allow list in front of the sign-in page and the API
        v4 = [c for c in allowed_cidrs if ":" not in c]
        v6 = [c for c in allowed_cidrs if ":" in c]
        refs = []
        for version, cidrs in (("IPV4", v4), ("IPV6", v6)):
            if cidrs:
                ip_set = wafv2.CfnIPSet(scope, f"AllowedIps{version}", scope="CLOUDFRONT", ip_address_version=version,
                                        addresses=list(cidrs))
                refs.append(wafv2.CfnWebACL.StatementProperty(ip_set_reference_statement=wafv2.CfnWebACL
                                                              .IPSetReferenceStatementProperty(arn=ip_set.attr_arn)))
        allow = refs[0] if len(refs) == 1 else wafv2.CfnWebACL.StatementProperty(
            or_statement=wafv2.CfnWebACL.OrStatementProperty(statements=refs))
        # Block what is not on the list first; allowed addresses still go through the rules below.
        rules.insert(0, wafv2.CfnWebACL.RuleProperty(
            name="BlockOutsideAllowList", priority=0, action=wafv2.CfnWebACL.RuleActionProperty(block={}),
            statement=wafv2.CfnWebACL.StatementProperty(not_statement=wafv2.CfnWebACL.NotStatementProperty(
                statement=allow)), visibility_config=vis("BlockOutsideAllowList")))
    return wafv2.CfnWebACL(scope, "WebAcl", scope="CLOUDFRONT", default_action=default, rules=rules,
                           visibility_config=vis("xr-overflow-dashboard"))


def dashboard_statements(config: Config, account: str, controller_log_group_arn: str) -> list[iam.PolicyStatement]:
    """Read-only grants for the dashboard Lambda: what xr_overflow.ui reads, nothing else."""
    from xr_overflow_stack import _arns
    regions = sorted({r for w in config.workloads for r in w.endpoints})
    in_regions = {"StringEquals": {"aws:RequestedRegion": regions}}
    endpoints, components = set(), set()
    for w in config.workloads:
        for ep in w.endpoints.values():
            endpoints |= _arns(ep.region, account, "endpoint", ep.name)
            if ep.inference_component:
                components |= _arns(ep.region, account, "inference-component", ep.inference_component)
    statements = [
        iam.PolicyStatement(sid="ReadEndpoints", actions=["sagemaker:DescribeEndpoint", "sagemaker:ListTags"],
                            resources=sorted(endpoints)),
        iam.PolicyStatement(sid="ReadEndpointConfigInstanceTypes", actions=["sagemaker:DescribeEndpointConfig"],
                            resources=sorted({f"arn:aws:sagemaker:{r}:{account}:endpoint-config/*" for r in regions})),
        iam.PolicyStatement(sid="ReadScaling", actions=["application-autoscaling:DescribeScalingActivities",
                                                        "application-autoscaling:DescribeScalableTargets"],
                            resources=["*"], conditions=in_regions),
        iam.PolicyStatement(sid="ReadMetrics", actions=["cloudwatch:GetMetricData"], resources=["*"]),
        iam.PolicyStatement(sid="ReadControllerDecisions", actions=["logs:FilterLogEvents"],
                            resources=[controller_log_group_arn]),
    ]
    if components:
        statements.append(iam.PolicyStatement(
            sid="ReadInferenceComponents", actions=["sagemaker:DescribeInferenceComponent", "sagemaker:ListTags"],
            resources=sorted(components)))
    eks_clusters, eks_roles, hp_regions = set(), set(), set()
    for w in config.workloads:
        for ep in w.endpoints.values():
            if ep.kind != "eks":
                continue
            eks_clusters.add(f"arn:aws:eks:{ep.region}:{account}:cluster/{ep.eks.cluster}")
            if ep.eks.role_arn:
                eks_roles.add(ep.eks.role_arn)
            elif ep.eks.hyperpod_instance_group:
                hp_regions.add(ep.region)
    if eks_clusters:
        # The Kubernetes reads (Deployments, pods, events, NodeClaims) come from an access entry in the
        # `xr-overflow-readonly` group: `python -m xr_overflow.eks_access grant ... --readonly` with this role.
        statements.append(iam.PolicyStatement(
            sid="ReadEksClusters", actions=["eks:DescribeCluster"], resources=sorted(eks_clusters)))
    if any(ep.kind == "eks" and ep.eks.capacity_reservation for w in config.workloads for ep in w.endpoints.values()):
        statements.append(iam.PolicyStatement(
            sid="ReadCapacityReservations", actions=["ec2:DescribeCapacityReservations"], resources=["*"],
            conditions=in_regions))
    if eks_roles:
        statements.append(iam.PolicyStatement(
            sid="AssumeEksClusterRoles", actions=["sts:AssumeRole"], resources=sorted(eks_roles)))
    if hp_regions:
        statements.append(iam.PolicyStatement(
            sid="ReadHyperPodClusters",
            actions=["sagemaker:DescribeCluster", "sagemaker:ListClusterEvents", "sagemaker:DescribeClusterEvent"],
            resources=sorted(f"arn:aws:sagemaker:{r}:{account}:cluster/*" for r in hp_regions)))
    return statements


def _document_cdk_helpers(stack: Stack) -> None:
    """Findings on the Lambda helpers CDK adds for BucketDeployment and auto-delete, with the reason."""
    from aws_cdk import CfnResource
    why = ("CDK-provided custom-resource handler (BucketDeployment copies the static page into the bucket; "
           "S3AutoDeleteObjects empties it on stack delete). Runs only during deploy and delete, on CloudFormation's "
           "call; code, runtime and managed policy are set by aws-cdk-lib.")
    for node in stack.node.find_all():
        if not isinstance(node, CfnResource) or not any(k in node.node.path for k in (
                "Custom::CDKBucketDeployment", "Custom::S3AutoDeleteObjects")):
            continue
        kind = node.cfn_resource_type
        if kind == "AWS::Lambda::Function":
            node.add_metadata("checkov", {"skip": [{"id": i, "comment": why} for i in
                                                   ("CKV_AWS_115", "CKV_AWS_116", "CKV_AWS_117", "CKV_AWS_173")]})
            node.add_metadata("guard", {"SuppressedRules": ["LAMBDA_INSIDE_VPC"]})
            node.add_metadata("cdk_nag", {"rules_to_suppress": [{"id": "AwsSolutions-L1", "reason": why}]})
        elif kind in ("AWS::IAM::Role", "AWS::IAM::Policy"):
            node.add_metadata("checkov", {"skip": [{"id": "CKV_AWS_111", "comment": why}]})
            node.add_metadata("cdk_nag", {"rules_to_suppress": [{"id": "AwsSolutions-IAM4", "reason": why},
                                                                {"id": "AwsSolutions-IAM5", "reason": why}]})


def _document(bucket, dist, fn, api_logs, access_logs, pool, role) -> None:
    """Scanner findings that are deliberate here, with the reason (read by checkov, cfn-guard, cdk-nag)."""
    def meta(resource, checkov=(), guard=(), nag=()):
        node = resource.node.default_child
        if checkov:
            node.add_metadata("checkov", {"skip": [{"id": i, "comment": c} for i, c in checkov]})
        if guard:
            node.add_metadata("guard", {"SuppressedRules": [i for i, _ in guard]})
        if nag:
            node.add_metadata("cdk_nag", {"rules_to_suppress": [{"id": i, "reason": c} for i, c in nag]})
    static = "Holds only the dashboard's static HTML, CSS and JavaScript: no data, nothing secret."
    meta(bucket, checkov=[("CKV_AWS_18", static), ("CKV_AWS_21", static)],
         guard=[("S3_BUCKET_LOGGING_ENABLED", static), ("S3_BUCKET_VERSIONING_ENABLED", static)],
         nag=[("AwsSolutions-S1", static)])
    cdn = ("Add a custom domain with an ACM certificate and minimum TLS 1.2, AWS WAF and standard logging for "
           "production; the default *.cloudfront.net certificate (which allows older TLS) is used here. "
           "Data is behind the Cognito JWT check at API Gateway either way.")
    meta(dist, checkov=[("CKV_AWS_68", cdn), ("CKV_AWS_86", cdn), ("CKV_AWS_174", cdn), ("CKV_AWS_310", cdn),
                        ("CKV2_AWS_32", cdn), ("CKV2_AWS_47", cdn)],
         guard=[("CLOUDFRONT_ACCESSLOGS_ENABLED", cdn), ("CLOUDFRONT_ASSOCIATED_WITH_WAF", cdn),
                ("CLOUDFRONT_CUSTOM_SSL_CERTIFICATE", cdn), ("CLOUDFRONT_MINIMUM_PROTOCOL_VERSION_RULE", cdn)],
         nag=[("AwsSolutions-CFR1", cdn), ("AwsSolutions-CFR2", cdn), ("AwsSolutions-CFR3", cdn),
              ("AwsSolutions-CFR4", cdn)])
    no_vpc = "Calls only AWS APIs, has no inbound path except API Gateway behind the JWT check."
    meta(fn, checkov=[("CKV_AWS_117", no_vpc),
                      ("CKV_AWS_116", "Synchronous API backend: the caller sees the error; no DLQ."),
                      ("CKV_AWS_173", "Environment holds table, log group and group names only.")],
         guard=[("LAMBDA_INSIDE_VPC", no_vpc)],
         nag=[("AwsSolutions-L1", "Pinned to the runtime the code was tested on (python3.14).")])
    logs_reason = "Dashboard logs hold request metadata, no secrets; CloudWatch Logs encrypts at rest."
    for lg in (api_logs, access_logs):
        meta(lg, checkov=[("CKV_AWS_158", logs_reason)], guard=[("CLOUDWATCH_LOG_GROUP_ENCRYPTED", logs_reason)])
    plus = ("Threat protection needs the Plus feature plan; MFA is required by default and there is no self "
            "sign-up. Turn it on if your policy requires it.")
    meta(pool, nag=[("AwsSolutions-COG3", plus), ("AwsSolutions-COG8", plus)])
    policy = role.node.try_find_child("DefaultPolicy")
    if policy is not None:
        policy.node.default_child.add_metadata("cdk_nag", {"rules_to_suppress": [{
            "id": "AwsSolutions-IAM5", "reason": "Resource * only for read actions without resource-level "
            "permissions (DescribeScalingActivities, DescribeScalableTargets, GetMetricData); endpoint-config/* "
            "because existing endpoints' config names are not known in advance (DescribeEndpointConfig only)."}]})
