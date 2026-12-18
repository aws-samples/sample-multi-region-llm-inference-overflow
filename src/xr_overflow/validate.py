# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Check a config against the account before it is deployed. Read-only.

    python -m xr_overflow.validate config.toml [--only quota]

For every on-demand fallback (Region x instance type in its pool):
  quota     SageMaker "<type> for endpoint usage" quota >= blueprint max_instances (missing = 0)
  offering  the instance type is offered in the Region (EC2 offerings; a warning only, because
            SageMaker availability is not always the same as EC2's)
  image     the container image exists in that Region's registry, as a single manifest (not an index)
  model     the model_data prefix has objects, including a config.json
  role      the blueprint's execution role exists
  network   [[caller_networks]] mode = "private": each Region's Transit Gateway exists and is available
  eks       kind = "eks" endpoints: the cluster is ACTIVE with API authentication on, the Deployment
            exists (not on_demand), the eks_blueprint manifest renders as Kubernetes objects, and a
            HyperPod model tolerates the GPU-group taint with pod room left on the system nodes
  vpc       with blueprint.vpc: the subnets and security groups exist in that Region, in one VPC, the
            subnets in at least two Availability Zones; the VPC can reach S3 (an S3 endpoint, or a
            route to a NAT or internet gateway); the execution role may create network interfaces

Problems that block a create are errors. Checks that could not run (for example AccessDenied)
are warnings, so a validator without full read access never blocks a deploy by itself.

Limits: Service Quotas shows the limit, not current usage, and a quota is not capacity.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .config import Config, Workload, load_config

# CreateModel rejects an OCI image index for endpoints (seen with the DLC "-soci" tags, round 12).
_INDEX_MEDIA_TYPES = {"application/vnd.oci.image.index.v1+json"}
CHECKS = ("quota", "offering", "image", "model", "role", "vpc", "network", "eks")
# What SageMaker does with the execution role to attach a model's containers to a VPC.
_ENI_ACTIONS = ("ec2:CreateNetworkInterface", "ec2:CreateNetworkInterfacePermission", "ec2:DeleteNetworkInterface",
                "ec2:DeleteNetworkInterfacePermission", "ec2:DescribeNetworkInterfaces", "ec2:DescribeVpcs",
                "ec2:DescribeDhcpOptions", "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups")
_IMAGE_RE = re.compile(r"^(?P<registry>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(\.cn)?/"
                       r"(?P<repo>[^:@]+)(?::(?P<tag>[^@]+)|@(?P<digest>sha256:[0-9a-f]+))$")


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def text(self) -> str:
        lines = [f"ERROR   {e}" for e in self.errors] + [f"WARNING {w}" for w in self.warnings]
        return "\n".join(lines) or "OK: no problems found"


def _code(e: Exception) -> str:
    return (getattr(e, "response", None) or {}).get("Error", {}).get("Code", type(e).__name__)


class _Validator:
    def __init__(self, client: Callable[[str, str], Any], only: Iterable[str]):
        self.client, self.only, self.report = client, set(only), Report()
        self._quotas: dict[str, dict[str, float] | None] = {}

    def run(self, cfg: Config) -> Report:
        for w in cfg.workloads:
            if w.blueprint:
                self._workload(w)
            if "eks" in self.only and any(ep.kind == "eks" for ep in w.endpoints.values()):
                self._eks(w)
        if "network" in self.only:
            for net in cfg.caller_networks:
                for region, tgw in net.transit_gateways.items():
                    self._transit_gateway(net.id, region, tgw)
        return self.report

    def _transit_gateway(self, nid: str, region: str, tgw: str) -> None:
        where = f"caller network '{nid}' {region}"
        try:
            r = self.client("ec2", region).describe_transit_gateways(TransitGatewayIds=[tgw])
        except Exception as e:  # noqa: BLE001
            if _code(e) in {"InvalidTransitGatewayID.NotFound", "InvalidTransitGatewayID.Malformed"}:
                self.report.errors.append(f"{where}: Transit Gateway {tgw} not found in {region}")
            else:
                self.report.warnings.append(f"{where}: could not check Transit Gateway {tgw} ({_code(e)})")
            return
        state = (r.get("TransitGateways") or [{}])[0].get("State")
        if state != "available":
            self.report.errors.append(f"{where}: Transit Gateway {tgw} is {state or 'missing'}, not available")

    def _workload(self, w: Workload) -> None:
        b = w.blueprint
        if "role" in self.only:
            self._role(w)
        if "vpc" in self.only and b.vpc:
            self._eni_permissions(w)
        for region, ep in w.endpoints.items():
            if not ep.on_demand or ep.kind != "sagemaker":
                continue
            where = f"workload '{w.id}' {region}"
            for itype in ep.instance_types or b.instance_types:
                if "quota" in self.only:
                    self._quota(where, region, itype, b.max_instances)
                if "offering" in self.only:
                    self._offering(where, region, itype)
            if "image" in self.only:
                self._image(where, b.image.format(region=region))
            if "model" in self.only and b.model_data:
                self._model(where, region, b.model_data.format(region=region))
            if "model" in self.only and b.network_isolation and not b.model_data:
                self.report.warnings.append(
                    f"{where}: network_isolation without model_data: the container has no network, so the "
                    "model must be in the image (it cannot download it)")
            if "vpc" in self.only and region in b.vpc:
                self._vpc(where, region, b.vpc[region])

    def _eks(self, w: Workload) -> None:
        from . import eks, k8s
        for region, ep in w.endpoints.items():
            if ep.kind != "eks":
                continue
            e, where = ep.eks, f"workload '{w.id}' {region}"
            try:
                d = self.client("eks", region).describe_cluster(name=e.cluster)["cluster"]
            except Exception as err:  # noqa: BLE001
                if _code(err) == "ResourceNotFoundException":
                    self.report.errors.append(f"{where}: EKS cluster '{e.cluster}' not found")
                else:
                    self.report.warnings.append(f"{where}: could not describe EKS cluster '{e.cluster}' ({_code(err)})")
                continue
            if d.get("status") != "ACTIVE":
                self.report.errors.append(f"{where}: EKS cluster '{e.cluster}' is {d.get('status')}, not ACTIVE")
            mode = ((d.get("accessConfig") or {}).get("authenticationMode") or "")
            if mode and "API" not in mode:
                self.report.errors.append(f"{where}: EKS cluster '{e.cluster}' authentication mode is {mode}; the "
                                          "controller needs API or API_AND_CONFIG_MAP (access entries)")
            if not ep.on_demand:
                try:
                    dep = eks.cluster(ep).get("apps/v1", "Deployment", e.namespace, e.deployment)
                except Exception as err:  # noqa: BLE001
                    self.report.warnings.append(f"{where}: Kubernetes API not reachable or not authorised "
                                                f"({type(err).__name__}: {str(err)[:120]})")
                    continue
                if dep is None:
                    self.report.errors.append(f"{where}: Deployment {e.namespace}/{e.deployment} not found in '{e.cluster}'")
                elif w.model_version and (dep["metadata"].get("labels") or {}).get(eks.LABEL_VERSION) != w.model_version:
                    self.report.warnings.append(f"{where}: Deployment {e.namespace}/{e.deployment} lacks the label "
                                                f"{eks.LABEL_VERSION}={w.model_version}; it will not receive traffic")
                if e.hyperpod_instance_group:
                    try:
                        for msg in eks.hyperpod_readiness(ep, eks.cluster(ep)):
                            self.report.warnings.append(f"{where}: {msg}")
                    except Exception as err:  # noqa: BLE001
                        self.report.warnings.append(f"{where}: HyperPod readiness not checked ({type(err).__name__})")
                    try:
                        for msg in eks.hyperpod_group_advice(ep, sagemaker=self.client("sagemaker", region)):
                            self.report.warnings.append(f"{where}: {msg}")
                    except Exception as err:  # noqa: BLE001
                        self.report.warnings.append(f"{where}: HyperPod instance groups not checked ({_code(err)})")
            if ep.on_demand and w.eks_blueprint:
                try:
                    objs = eks.render_manifest(w, ep)
                    if not any(o.get("kind") == "Deployment" for o in objs):
                        self.report.errors.append(f"{where}: eks_blueprint manifest has no Deployment")
                except Exception as err:  # noqa: BLE001
                    self.report.errors.append(f"{where}: eks_blueprint manifest does not render: {err}")
                if w.eks_blueprint.model_s3:
                    self._model_prefix(where, region, w.eks_blueprint.s3_source(region))

    # -------------------------------------------------------------------- checks

    def _model_prefix(self, where: str, region: str, source: str) -> None:
        """model_s3: the prefix exists and holds objects (a model is a directory of files, one per Region)."""
        bucket, _, prefix = source[len("s3://"):].partition("/")
        try:
            r = self.client("s3", region).list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
        except Exception as err:  # noqa: BLE001
            self.report.errors.append(f"{where}: model_s3 {source} cannot be listed ({_code(err)})")
            return
        if not r.get("KeyCount"):
            self.report.errors.append(f"{where}: model_s3 {source} has no objects")

    def _quota(self, where: str, region: str, itype: str, needed: int) -> None:
        quotas = self._region_quotas(region)
        if quotas is None:
            return
        value = quotas.get(f"{itype} for endpoint usage")
        if value is None or value < 1:
            self.report.errors.append(
                f"{where}: no SageMaker endpoint quota for {itype} (quota "
                f"'{itype} for endpoint usage' is {'missing' if value is None else int(value)}); "
                "CreateEndpoint is accepted but fails only at the provisioning timeout")
        elif value < needed:
            self.report.warnings.append(
                f"{where}: endpoint quota for {itype} is {int(value)}, below max_instances={needed}; "
                "autoscaling on the overflow will stop there (the quota is shared with other endpoints)")

    def _region_quotas(self, region: str) -> dict[str, float] | None:
        if region not in self._quotas:
            try:
                sq = self.client("service-quotas", region)
                quotas, token = {}, None
                while True:
                    kw = {"ServiceCode": "sagemaker", "MaxResults": 100, **({"NextToken": token} if token else {})}
                    r = sq.list_service_quotas(**kw)
                    quotas.update({q["QuotaName"]: q["Value"] for q in r.get("Quotas", [])})
                    token = r.get("NextToken")
                    if not token:
                        break
                self._quotas[region] = quotas
            except Exception as e:  # noqa: BLE001
                self.report.warnings.append(f"{region}: could not read SageMaker quotas ({_code(e)})")
                self._quotas[region] = None
        return self._quotas[region]

    def _offering(self, where: str, region: str, itype: str) -> None:
        ec2_type = itype.removeprefix("ml.")
        try:
            r = self.client("ec2", region).describe_instance_type_offerings(
                LocationType="region", Filters=[{"Name": "instance-type", "Values": [ec2_type]}])
        except Exception as e:  # noqa: BLE001
            self.report.warnings.append(f"{where}: could not check offerings for {itype} ({_code(e)})")
            return
        if not r.get("InstanceTypeOfferings"):
            self.report.warnings.append(f"{where}: {ec2_type} is not offered in {region} (EC2 offerings)")

    def _image(self, where: str, image: str) -> None:
        m = _IMAGE_RE.match(image)
        if not m:
            self.report.warnings.append(f"{where}: image '{image}' is not an ECR URI; not checked")
            return
        image_id = {"imageTag": m["tag"]} if m["tag"] else {"imageDigest": m["digest"]}
        try:
            details = self.client("ecr", m["region"]).describe_images(
                registryId=m["registry"], repositoryName=m["repo"], imageIds=[image_id]).get("imageDetails") or [{}]
        except Exception as e:  # noqa: BLE001
            if _code(e) in {"ImageNotFoundException", "RepositoryNotFoundException"}:
                self.report.errors.append(f"{where}: image not found: {image}")
            else:
                self.report.warnings.append(f"{where}: could not check image {image} ({_code(e)})")
            return
        media = details[0].get("imageManifestMediaType", "")
        if media in _INDEX_MEDIA_TYPES:
            # Seen with the DLC "-soci" tags: CreateModel answers "Unsupported manifest media type".
            self.report.errors.append(
                f"{where}: image {image} is an image index ({media}); SageMaker endpoints accept only a single "
                "image manifest (for DLCs, use the tag without -soci)")

    def _model(self, where: str, region: str, uri: str) -> None:
        bucket, _, prefix = uri.removeprefix("s3://").partition("/")
        try:
            r = self.client("s3", region).list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1000)
        except Exception as e:  # noqa: BLE001
            if _code(e) == "NoSuchBucket":
                self.report.errors.append(f"{where}: model bucket does not exist: {bucket}")
            else:
                self.report.warnings.append(f"{where}: could not list {uri} ({_code(e)})")
            return
        keys = [o["Key"] for o in r.get("Contents", [])]
        if not keys:
            self.report.errors.append(f"{where}: no model files under {uri}")
        elif not any(k.endswith("config.json") for k in keys):
            self.report.warnings.append(f"{where}: no config.json under {uri}")

    def _role(self, w: Workload) -> None:
        name = w.blueprint.execution_role_arn.rsplit("/", 1)[-1]
        try:
            self.client("iam", "us-east-1").get_role(RoleName=name)
        except Exception as e:  # noqa: BLE001
            if _code(e) == "NoSuchEntity":
                self.report.errors.append(f"workload '{w.id}': execution role does not exist: {name}")
            else:
                self.report.warnings.append(f"workload '{w.id}': could not check role {name} ({_code(e)})")


    def _vpc(self, where: str, region: str, v) -> None:
        ec2 = self.client("ec2", region)
        try:
            subnets = ec2.describe_subnets(SubnetIds=list(v.subnets))["Subnets"]
            groups = ec2.describe_security_groups(GroupIds=list(v.security_group_ids))["SecurityGroups"]
        except Exception as e:  # noqa: BLE001
            if _code(e) in {"InvalidSubnetID.NotFound", "InvalidGroup.NotFound", "InvalidSubnetID.Malformed",
                            "InvalidGroupId.Malformed"}:
                self.report.errors.append(f"{where}: VPC: {_code(e)} ({str(e)[-160:]})")
            else:
                self.report.warnings.append(f"{where}: could not check the VPC ({_code(e)})")
            return
        vpcs = {x["VpcId"] for x in subnets} | {g["VpcId"] for g in groups}
        if len(vpcs) != 1:
            self.report.errors.append(f"{where}: subnets and security groups are in more than one VPC: {sorted(vpcs)}")
            return
        zones = {x["AvailabilityZone"] for x in subnets}
        if len(zones) < 2:
            self.report.errors.append(f"{where}: all subnets are in {sorted(zones)[0]}; SageMaker needs subnets "
                                      "in at least two Availability Zones")
        vpc_id = vpcs.pop()
        try:
            endpoints = ec2.describe_vpc_endpoints(Filters=[
                {"Name": "vpc-id", "Values": [vpc_id]},
                {"Name": "service-name", "Values": [f"com.amazonaws.{region}.s3"]}])["VpcEndpoints"]
            routes = ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["RouteTables"]
        except Exception as e:  # noqa: BLE001
            self.report.warnings.append(f"{where}: could not check how {vpc_id} reaches S3 ({_code(e)})")
            return
        out = any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and (r.get("NatGatewayId") or
                  str(r.get("GatewayId", "")).startswith("igw-")) for t in routes for r in t.get("Routes", []))
        if not endpoints and not out:
            self.report.errors.append(
                f"{where}: {vpc_id} has no S3 VPC endpoint and no route to a NAT or internet gateway, so the "
                "model containers cannot read from S3")

    def _eni_permissions(self, w: Workload) -> None:
        role = w.blueprint.execution_role_arn
        try:
            r = self.client("iam", "us-east-1").simulate_principal_policy(PolicySourceArn=role,
                                                                         ActionNames=list(_ENI_ACTIONS))
        except Exception as e:  # noqa: BLE001
            self.report.warnings.append(f"workload '{w.id}': could not check the execution role's VPC "
                                        f"permissions ({_code(e)})")
            return
        denied = sorted(x["EvalActionName"] for x in r.get("EvaluationResults", []) if x["EvalDecision"] != "allowed")
        if denied:
            self.report.errors.append(f"workload '{w.id}': with blueprint.vpc the execution role needs "
                                      f"{', '.join(denied)} (SageMaker attaches the containers to the VPC with it)")


def validate(cfg: Config, client: Callable[[str, str], Any] | None = None,
             only: Iterable[str] = CHECKS) -> Report:
    if client is None:
        import boto3
        from botocore.config import Config as BotoConfig
        boto = BotoConfig(retries={"mode": "standard", "max_attempts": 3}, connect_timeout=5, read_timeout=15)
        cache: dict[tuple[str, str], Any] = {}

        def client(service: str, region: str):
            if (service, region) not in cache:
                cache[(service, region)] = boto3.client(service, region_name=region, config=boto)
            return cache[(service, region)]
    return _Validator(client, only).run(cfg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("config")
    ap.add_argument("--only", default=",".join(CHECKS), help=f"comma-separated subset of {','.join(CHECKS)}")
    a = ap.parse_args(argv)
    only = [c.strip() for c in a.only.split(",") if c.strip()]
    unknown = set(only) - set(CHECKS)
    if unknown:
        ap.error(f"unknown checks: {sorted(unknown)}")
    report = validate(load_config(a.config, env={}), only=only)
    print(report.text())
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
