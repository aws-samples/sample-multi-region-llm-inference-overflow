# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Give the controller access to the EKS clusters of a config: access entries plus RBAC.

    python -m xr_overflow.eks_access grant config.toml --role-arn <controller role ARN> [--readonly]
    python -m xr_overflow.eks_access revoke config.toml --role-arn <controller role ARN>
    python -m xr_overflow.eks_access render config.toml            # print the RBAC manifests, no changes
    python -m xr_overflow.eks_access prepare-hyperpod config.toml  # taint the HyperPod GPU groups the controller scales

`grant` does, for every cluster a `kind = "eks"` endpoint names:
  1. creates (or leaves) an EKS access entry of type STANDARD for the role, in Kubernetes group
     xr-overflow-controller (or xr-overflow-readonly with --readonly, for a dry-run controller);
  2. applies k8s/rbac.yaml: two ClusterRoles (read nodes, events, NodeClaims; patch NodePools) and, in
     every namespace the config uses on that cluster, a read Role and a write Role bound to the groups.

`prepare-hyperpod` puts the sample's taint (nvidia.com/gpu=model:NoSchedule) on every HyperPod instance group
the config names (`hyperpod_instance_group`, `hyperpod_spot_instance_group`), through UpdateCluster, so a
node the controller adds is not filled by the cluster's helper pods before the model pod arrives (HyperPod
nodes hold 14 pods). The model's InferenceEndpointConfig must tolerate it: spec.kubernetes.tolerations.

Run it with credentials that can call eks:CreateAccessEntry and already have cluster-admin in the
cluster (the cluster creator, or an access entry with AmazonEKSClusterAdminPolicy). Clusters in another
account: run it there, with --role-arn set to the controller role (the one named in the endpoint's
role_arn trust policy is the controller's). The CloudFormation stack cannot do this: access entries are
Regional resources and the clusters sit in other Regions.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import eks, k8s
from .config import Config, Endpoint, load_config

GROUP_WRITE, GROUP_READ = "xr-overflow-controller", "xr-overflow-readonly"
RBAC = Path(__file__).resolve().parents[2] / "k8s" / "rbac.yaml"


def clusters_of(cfg: Config) -> dict[tuple[str, str], list[Endpoint]]:
    out: dict[tuple[str, str], list[Endpoint]] = {}
    for w in cfg.workloads:
        for ep in w.endpoints.values():
            if ep.kind == "eks":
                out.setdefault((ep.region, ep.eks.cluster), []).append(ep)
    return out


def rbac_objects(namespaces: list[str], path: Path = RBAC) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    objs: list[dict] = []
    seen = set()
    for ns in namespaces:
        for o in eks._load_documents(text.replace("{namespace}", ns)):
            key = (o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"])
            if key in seen:
                continue  # cluster-scoped objects appear once
            seen.add(key)
            objs.append(o)
    return objs


def grant(cfg: Config, role_arn: str, readonly: bool, session=None, dry_run: bool = False) -> None:
    import boto3
    session = session or boto3.Session()
    group = GROUP_READ if readonly else GROUP_WRITE
    for (region, name), eps in clusters_of(cfg).items():
        eksc = session.client("eks", region_name=region)
        print(f"{region}/{name}: access entry for {role_arn} in group {group}", end="")
        if dry_run:
            print(" (dry run)")
        else:
            try:
                eksc.create_access_entry(clusterName=name, principalArn=role_arn, type="STANDARD", kubernetesGroups=[group])
                print(" created")
            except eksc.exceptions.ResourceInUseException:
                eksc.update_access_entry(clusterName=name, principalArn=role_arn, kubernetesGroups=[group])
                print(" updated")
        namespaces = sorted({ep.eks.namespace for ep in eps})
        objs = rbac_objects(namespaces)
        print(f"{region}/{name}: RBAC for namespaces {', '.join(namespaces)}: {len(objs)} objects", end="")
        if dry_run:
            print(" (dry run)")
            continue
        c = k8s.connect(session, name, region)
        for o in objs:
            c.apply(o)
        print(" applied")


def revoke(cfg: Config, role_arn: str, session=None) -> None:
    import boto3
    session = session or boto3.Session()
    for (region, name), _ in clusters_of(cfg).items():
        eksc = session.client("eks", region_name=region)
        try:
            eksc.delete_access_entry(clusterName=name, principalArn=role_arn)
            print(f"{region}/{name}: access entry deleted")
        except eksc.exceptions.ResourceNotFoundException:
            print(f"{region}/{name}: no access entry")
    print("RBAC objects were left in place (label xr.aws/managed-by=xr-overflow); delete them with kubectl if wanted.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["grant", "revoke", "render", "prepare-hyperpod"])
    ap.add_argument("config")
    ap.add_argument("--role-arn", help="the controller's IAM role (required for grant and revoke)")
    ap.add_argument("--readonly", action="store_true", help="map the role to the read-only group (dry-run controller)")
    ap.add_argument("--dry-run", action="store_true", help="print what would change")
    a = ap.parse_args(argv)
    cfg = load_config(a.config, env={})
    if a.action == "render":
        namespaces = sorted({ep.eks.namespace for eps in clusters_of(cfg).values() for ep in eps})
        for o in rbac_objects(namespaces):
            print("---")
            print(json.dumps(o, indent=1))
        return 0
    if a.action == "prepare-hyperpod":
        seen = set()
        for w in cfg.workloads:
            for ep in w.endpoints.values():
                if ep.kind == "eks" and ep.eks.hyperpod_cluster and (ep.region, ep.eks.hyperpod_cluster) not in seen:
                    seen.add((ep.region, ep.eks.hyperpod_cluster))
                    for line in eks.prepare_hyperpod(ep, dry_run=a.dry_run):
                        print(line + (" (dry run)" if a.dry_run else ""))
        if not seen:
            print("no endpoint names a hyperpod_cluster; nothing to do")
        return 0
    if not a.role_arn:
        sys.exit("--role-arn is required")
    if a.action == "grant":
        grant(cfg, a.role_arn, a.readonly, dry_run=a.dry_run)
    else:
        revoke(cfg, a.role_arn)
    return 0


if __name__ == "__main__":
    sys.exit(main())
