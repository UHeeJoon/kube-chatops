"""서버 dry-run (수정안 루프 검사 4).

계정 aiops/fix-dryrun 의 projected 토큰으로 server-side apply dryRun=All. 저장은 하지 않고 스키마와 admission 정책(Kyverno 등)을 거친다.
이 계정의 쓰기는 VAP kube-chatops-fix-dryrun-only 가 dry-run 일 때만 받는다. 뜰 때 dry-run 이 아닌 빈 patch 가 거절되는지 확인하고
(self_check), 통과되면 수정 모드를 쓰지 않는다.
"""
from __future__ import annotations

import os
from typing import Any

import httpx2

TOKEN = "/var/run/secrets/fix-dryrun/token"
CA = "/var/run/secrets/fix-dryrun/ca.crt"
API = "https://kubernetes.default.svc"
FIELD_MANAGER = "kube-chatops-fix"
# 수정안이 바꿀 수 있는 종류만 (fixcheck 의 렌더 비교 규칙과 같다). Application 은 Argo CD 가 판정한다
PLURALS = {
    ("apps", "Deployment"): "deployments",
    ("apps", "StatefulSet"): "statefulsets",
    ("apps", "DaemonSet"): "daemonsets",
    ("", "ConfigMap"): "configmaps",
    ("autoscaling", "HorizontalPodAutoscaler"): "horizontalpodautoscalers",
    # 새 리소스 수정안(newfile)이 만드는 종류
    ("batch", "Job"): "jobs",
    ("batch", "CronJob"): "cronjobs",
    ("", "Service"): "services",
    ("", "PersistentVolumeClaim"): "persistentvolumeclaims",
    ("", "ServiceAccount"): "serviceaccounts",
    ("networking.k8s.io", "Ingress"): "ingresses",
    ("networking.k8s.io", "NetworkPolicy"): "networkpolicies",
    ("policy", "PodDisruptionBudget"): "poddisruptionbudgets",
}


class Unavailable(Exception):
    """API 서버에 닿지 못함 (검사 못 함)."""


def resource_path(obj: dict[str, Any]) -> str | None:
    api = obj.get("apiVersion") or ""
    group, _, version = api.rpartition("/")
    plural = PLURALS.get((group, obj.get("kind") or ""))
    meta = obj.get("metadata") or {}
    if not plural or not version or not meta.get("name") or not meta.get("namespace"):
        return None
    base = f"/apis/{group}/{version}" if group else f"/api/{version}"
    return f"{base}/namespaces/{meta['namespace']}/{plural}/{meta['name']}"


def _strip(obj: dict[str, Any]) -> dict[str, Any]:
    """렌더 결과에서 apply 에 넣지 않을 칸."""
    meta = {k: v for k, v in (obj.get("metadata") or {}).items() if k in ("name", "namespace", "labels", "annotations")}
    return {**{k: v for k, v in obj.items() if k not in ("status", "metadata")}, "metadata": meta}


class DryRun:
    def __init__(self, api: str = API, token_path: str = TOKEN, ca_path: str = CA, timeout: float = 20.0):
        self._api, self._token_path, self._ca, self._timeout = api.rstrip("/"), token_path, ca_path, timeout

    def available(self) -> bool:
        return os.path.exists(self._token_path)

    async def _patch(self, path: str, body: dict[str, Any], params: dict[str, str], content_type: str) -> tuple[int, dict[str, Any]]:
        with open(self._token_path) as f:  # projected 토큰은 바뀌므로 부를 때마다 읽는다
            token = f.read().strip()
        try:
            async with httpx2.AsyncClient(timeout=self._timeout, verify=self._ca) as c:
                r = await c.patch(self._api + path, params=params, json=body,
                                  headers={"Authorization": f"Bearer {token}", "Content-Type": content_type})
        except Exception as e:  # noqa: BLE001
            raise Unavailable(f"API 서버에 닿지 못했습니다: {type(e).__name__}") from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data if isinstance(data, dict) else {}

    async def apply(self, obj: dict[str, Any]) -> tuple[bool, str]:
        """(통과, 거절 이유). 바꿀 수 없는 종류는 거절로."""
        path = resource_path(obj)
        if not path:
            return False, f"dry-run 할 수 없는 리소스: {obj.get('kind')}"
        code, data = await self._patch(path, _strip(obj), {"dryRun": "All", "fieldManager": FIELD_MANAGER, "force": "true"},
                                       "application/apply-patch+yaml")
        if code >= 500:
            raise Unavailable(f"API 서버 응답 {code}")
        if code < 300:
            return True, ""
        return False, str(data.get("message") or code)[:500]

    async def self_check(self, namespace: str) -> str | None:
        """dry-run 이 아닌 빈 patch 가 거절되면 None, 아니면 문제. kube-root-ca.crt 는 어느 네임스페이스에나 있고 빈 patch 는 바꾸는 것이 없다."""
        if not self.available():
            return "dry-run 계정 토큰이 마운트되지 않았습니다"
        code, data = await self._patch(f"/api/v1/namespaces/{namespace}/configmaps/kube-root-ca.crt", {}, {}, "application/merge-patch+json")
        msg = str(data.get("message") or "")
        if code < 300:
            return "dry-run 이 아닌 쓰기가 통과했습니다 (VAP kube-chatops-fix-dryrun-only 없음)"
        if "kube-chatops-fix-dryrun-only" in msg:
            return None
        if code >= 500:
            raise Unavailable(f"API 서버 응답 {code}")
        return f"예상과 다른 거절 {code}: {msg[:200]}"
