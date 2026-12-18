# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""A small Kubernetes API client for EKS: urllib, the cluster's CA, and an IAM token.

The controller needs a handful of calls (get a Deployment, scale it, list its pods and events,
apply or delete a manifest). The official client would add megabytes to the Lambda bundle and
drag in dependencies the unit tests do not have, so this module speaks the REST API directly.

Authentication is the EKS IAM authenticator token: a presigned STS GetCallerIdentity URL with the
cluster name in the `x-k8s-aws-id` header, base64url-encoded behind `k8s-aws-v1.` (the same token
`aws eks get-token` produces). The caller's IAM identity must be mapped by an EKS access entry.
"""

from __future__ import annotations

import base64
import json
import logging
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping

log = logging.getLogger(__name__)

TOKEN_TTL = 60          # seconds the presigned URL stays valid (EKS accepts up to 15 min; 60 s is the CLI's)
TIMEOUT = 8             # per request; the controller polls every minute and must not hang on one cluster
_CORE_PLURALS = {"Pod": "pods", "Service": "services", "ConfigMap": "configmaps", "Secret": "secrets",  # pragma: allowlist secret (the Kubernetes kind)
                 "ServiceAccount": "serviceaccounts", "Namespace": "namespaces", "Event": "events", "Node": "nodes"}
_PLURALS = {"Deployment": "deployments", "StatefulSet": "statefulsets", "HorizontalPodAutoscaler": "horizontalpodautoscalers",
            "PodDisruptionBudget": "poddisruptionbudgets", "Ingress": "ingresses", "HTTPRoute": "httproutes",
            "Gateway": "gateways", "TargetGroupBinding": "targetgroupbindings", "ScaledObject": "scaledobjects",
            "NodePool": "nodepools", "NodeClaim": "nodeclaims", "ServiceExport": "serviceexports",
            "InferenceEndpointConfig": "inferenceendpointconfigs", "JumpStartModel": "jumpstartmodels"}
_CLUSTER_SCOPED = {"Namespace", "Node", "NodePool", "NodeClaim", "ClusterRole", "ClusterRoleBinding"}


class ApiError(Exception):
    def __init__(self, status: int, method: str, path: str, body: str):
        super().__init__(f"{method} {path} -> {status}: {body[:300]}")
        self.status, self.method, self.path, self.body = status, method, path, body

    @property
    def not_found(self) -> bool:
        return self.status == 404

    @property
    def conflict(self) -> bool:
        return self.status == 409


@dataclass(frozen=True)
class ClusterInfo:
    name: str
    region: str
    endpoint: str          # https://xxxx.gr7.eu-central-1.eks.amazonaws.com
    ca_pem: str
    arn: str


def resource_path(api_version: str, kind: str, namespace: str | None, name: str | None = None,
                  subresource: str | None = None) -> str:
    """The REST path of an object from its apiVersion and kind (no discovery call needed)."""
    plural = _CORE_PLURALS.get(kind) or _PLURALS.get(kind) or kind.lower() + "s"
    base = f"/api/{api_version}" if "/" not in api_version else f"/apis/{api_version}"
    if kind in _CLUSTER_SCOPED or namespace is None:
        path = f"{base}/{plural}"
    else:
        path = f"{base}/namespaces/{namespace}/{plural}"
    if name:
        path += f"/{name}"
    if subresource:
        path += f"/{subresource}"
    return path


class Cluster:
    """One EKS cluster's API server. `token_provider` returns a bearer token; the default builds the
    IAM token from a boto3 session (see `eks_token`)."""

    def __init__(self, info: ClusterInfo, token_provider: Callable[[], str],
                 opener: Callable[[urllib.request.Request, int], Any] | None = None):
        self.info = info
        self._token_provider = token_provider
        self._token: tuple[str, float] = ("", 0.0)
        self._ctx: ssl.SSLContext | None = None
        self._opener = opener  # tests inject one; None = urllib with the cluster CA

    # ------------------------------------------------------------------ transport

    def _context(self) -> ssl.SSLContext:
        if self._ctx is None:
            ctx = ssl.create_default_context()
            ctx.load_verify_locations(cadata=self.info.ca_pem)
            self._ctx = ctx
        return self._ctx

    def _bearer(self) -> str:
        token, until = self._token
        if time.time() >= until:
            token = self._token_provider()
            self._token = (token, time.time() + TOKEN_TTL - 10)
        return token

    def request(self, method: str, path: str, body: Any = None, content_type: str = "application/json",
                query: Mapping[str, str] | None = None) -> Any:
        url = self.info.endpoint + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        if body is not None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._bearer()}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", content_type)
        try:
            if self._opener:
                resp = self._opener(req, TIMEOUT)
            else:
                if not req.full_url.startswith("https://"):
                    raise ApiError(0, method, path, "cluster endpoint must be https")
                resp = self._build_opener().open(req, timeout=TIMEOUT)
            with resp:
                raw = resp.read()
                code = getattr(resp, "status", 200)
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, method, path, e.read().decode(errors="replace")) from None
        out = json.loads(raw) if raw else None
        if isinstance(out, dict) and out.get("kind") == "Status" and out.get("status") == "Failure":
            # Belt and braces: an injected opener may hand back the Status body with a 2xx-looking response.
            raise ApiError(int(out.get("code") or code or 500), method, path, raw.decode(errors="replace"))
        return out

    def _build_opener(self) -> urllib.request.OpenerDirector:
        """An opener with the HTTPS handler and the error handlers only: no file:, ftp: or redirect handling.
        Without HTTPErrorProcessor a 404 or 403 comes back as a normal response (the API's Status body), which
        is how a missing on-demand Deployment crashed observe (round 23)."""
        opener = urllib.request.OpenerDirector()
        opener.add_handler(urllib.request.HTTPSHandler(context=self._context()))
        opener.add_handler(urllib.request.HTTPErrorProcessor())
        opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
        return opener

    # ------------------------------------------------------------------ typed helpers

    def get(self, api_version: str, kind: str, namespace: str | None, name: str) -> dict[str, Any] | None:
        try:
            return self.request("GET", resource_path(api_version, kind, namespace, name))
        except ApiError as e:
            if e.not_found:
                return None
            raise

    def list(self, api_version: str, kind: str, namespace: str | None, **selectors: str) -> list[dict[str, Any]]:
        """`labelSelector=...`, `fieldSelector=...` as keyword arguments."""
        out = self.request("GET", resource_path(api_version, kind, namespace), query=selectors or None)
        return list((out or {}).get("items", []))

    def scale(self, namespace: str, deployment: str, replicas: int) -> None:
        self.request("PATCH", resource_path("apps/v1", "Deployment", namespace, deployment, "scale"),
                     {"spec": {"replicas": int(replicas)}}, content_type="application/merge-patch+json")

    def merge_patch(self, api_version: str, kind: str, namespace: str | None, name: str, patch: Mapping[str, Any]) -> None:
        self.request("PATCH", resource_path(api_version, kind, namespace, name), dict(patch),
                     content_type="application/merge-patch+json")

    def apply(self, obj: Mapping[str, Any], field_manager: str = "xr-overflow") -> dict[str, Any]:
        """Server-side apply of one object (create or update), forcing ownership of the fields it sets."""
        meta = obj["metadata"]
        path = resource_path(obj["apiVersion"], obj["kind"], meta.get("namespace"), meta["name"])
        return self.request("PATCH", path, json.dumps(obj), content_type="application/apply-patch+yaml",
                            query={"fieldManager": field_manager, "force": "true"})

    def delete(self, api_version: str, kind: str, namespace: str | None, name: str) -> bool:
        """True if deleted now, False if it was already gone."""
        try:
            self.request("DELETE", resource_path(api_version, kind, namespace, name),
                         {"propagationPolicy": "Foreground"})
            return True
        except ApiError as e:
            if e.not_found:
                return False
            raise


# ---------------------------------------------------------------------- EKS glue (boto3)

def describe_cluster(session: Any, name: str, region: str) -> ClusterInfo:
    """DescribeCluster → endpoint and CA. Cached by the caller (the Lambda keeps one per cluster)."""
    d = session.client("eks", region_name=region).describe_cluster(name=name)["cluster"]
    ca = base64.b64decode(d["certificateAuthority"]["data"]).decode()
    return ClusterInfo(name=name, region=region, endpoint=d["endpoint"], ca_pem=ca, arn=d["arn"])


def eks_token(session: Any, cluster_name: str, region: str) -> str:
    """The IAM authenticator token `aws eks get-token` would produce, from the session's credentials.

    STS must be the Regional endpoint of the cluster's Region: EKS validates the presigned URL's host.
    """
    sts = session.client("sts", region_name=region, endpoint_url=f"https://sts.{region}.amazonaws.com")

    def take_cluster_name(params, context, **_):
        if "ClusterName" in params:
            context["eks_cluster"] = params.pop("ClusterName")

    def inject_header(request, **_):
        if "eks_cluster" in request.context:
            request.headers["x-k8s-aws-id"] = request.context["eks_cluster"]

    sts.meta.events.register("provide-client-params.sts.GetCallerIdentity", take_cluster_name)
    sts.meta.events.register("before-sign.sts.GetCallerIdentity", inject_header)
    url = sts.generate_presigned_url("get_caller_identity", Params={"ClusterName": cluster_name},
                                     ExpiresIn=TOKEN_TTL, HttpMethod="GET")
    return "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def connect(session: Any, cluster_name: str, region: str, info: ClusterInfo | None = None) -> Cluster:
    info = info or describe_cluster(session, cluster_name, region)
    return Cluster(info, lambda: eks_token(session, cluster_name, region))


def write_kubeconfig(info: ClusterInfo, token: str) -> str:
    """A temporary kubeconfig for tooling that shells out to kubectl (drill, netcheck). Returns its path."""
    ca_b64 = base64.b64encode(info.ca_pem.encode()).decode()
    doc = {
        "apiVersion": "v1", "kind": "Config", "current-context": info.arn,
        "clusters": [{"name": info.arn, "cluster": {"server": info.endpoint, "certificate-authority-data": ca_b64}}],
        "contexts": [{"name": info.arn, "context": {"cluster": info.arn, "user": info.arn}}],
        "users": [{"name": info.arn, "user": {"token": token}}],
    }
    f = tempfile.NamedTemporaryFile("w", suffix=".kubeconfig", delete=False)
    json.dump(doc, f)
    f.close()
    return f.name
