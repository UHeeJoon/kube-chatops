"""Argo CD 읽기 (수정안 루프의 대상 찾기·렌더 비교).

계정 kube-chatops-fix (API 키, applications get). 앱 목록의 관리 리소스(status.resources)로 리소스의 소유 앱을 찾는다.
파드는 관리 리소스에 없어 이름으로 워크로드까지 올라간다 (Deployment: <이름>-<rs 해시>-<5자>, StatefulSet: <이름>-<번호>,
DaemonSet: <이름>-<5자>). 렌더 결과에서 Secret 은 받는 즉시 버린다 (값이 들어 있다).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import httpx2

WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet")
_POD_SUFFIX = {
    "Deployment": re.compile(r"^[a-z0-9]{5,10}-[a-z0-9]{5}$"),
    "StatefulSet": re.compile(r"^[0-9]{1,4}$"),
    "DaemonSet": re.compile(r"^[a-z0-9]{5}$"),
}
_GITHUB = re.compile(r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$")


class Unavailable(Exception):
    """Argo CD 에 닿지 못함 (검사 못 함: 시도로 세지 않고 다시)."""


@dataclass(frozen=True)
class Owner:
    app: str
    kind: str
    namespace: str
    name: str


def repo_slug(url: str) -> str | None:
    """GitHub 저장소 주소 → owner/name. GitHub 이 아니면 None."""
    m = _GITHUB.match((url or "").strip())
    return m.group(1) if m else None


def workload_of_pod(pod: str, namespace: str, resources: list[dict[str, Any]]) -> dict[str, Any] | None:
    """파드 이름이 어느 워크로드의 것인지 (가장 긴 이름이 맞는 것)."""
    best = None
    for r in resources:
        kind, name = r.get("kind"), r.get("name") or ""
        if kind not in WORKLOADS or (r.get("namespace") or "") != namespace or not pod.startswith(name + "-"):
            continue
        if _POD_SUFFIX[kind].match(pod[len(name) + 1:]) and (best is None or len(name) > len(best["name"])):
            best = r
    return best


def find_owner(apps: list[dict[str, Any]], kind: str, namespace: str, name: str) -> Owner | None:
    """리소스(파드면 워크로드)를 관리하는 앱. 앱을 관리하는 루트 앱(Application 리소스)은 건너뛴다."""
    for app in apps:
        res = (app.get("status") or {}).get("resources") or []
        hit = None
        if kind == "Pod":
            hit = workload_of_pod(name, namespace, res)
        else:
            hit = next((r for r in res if r.get("kind") == kind and r.get("name") == name and (r.get("namespace") or "") == namespace), None)
        if hit:
            return Owner(app["metadata"]["name"], hit["kind"], hit.get("namespace") or "", hit["name"])
    return None


@dataclass(frozen=True)
class Source:
    """고칠 수 있는 소스 하나. kind: dir (폴더의 매니페스트) | values (Helm values 파일)."""
    kind: str
    repo: str  # owner/name
    path: str
    revision: str
    position: int  # spec.sources 의 1부터 (단일 소스면 0)


def sources(app: dict[str, Any]) -> list[Source]:
    """앱의 소스에서 고칠 수 있는 파일 위치. Helm 의 $values 참조는 ref 소스의 저장소로 바꾼다."""
    spec = app.get("spec") or {}
    if spec.get("source"):
        srcs, multi = [spec["source"]], False
    else:
        srcs, multi = spec.get("sources") or [], True
    refs = {s["ref"]: (i, s) for i, s in enumerate(srcs, 1) if s.get("ref")}
    out: list[Source] = []
    for i, s in enumerate(srcs, 1):
        pos = i if multi else 0
        repo = repo_slug(s.get("repoURL", ""))
        helm = s.get("helm") or {}
        for vf in helm.get("valueFiles") or []:
            if vf.startswith("$"):
                ref, _, rest = vf[1:].partition("/")
                if ref in refs:
                    j, rs = refs[ref]
                    r = repo_slug(rs.get("repoURL", ""))
                    if r:
                        out.append(Source("values", r, rest, rs.get("targetRevision") or "HEAD", j if multi else 0))
            elif repo and s.get("path"):
                out.append(Source("values", repo, f"{s['path'].rstrip('/')}/{vf}", s.get("targetRevision") or "HEAD", pos))
        if repo and s.get("path") and not s.get("chart") and not helm and not s.get("ref"):
            out.append(Source("dir", repo, s["path"].strip("/"), s.get("targetRevision") or "HEAD", pos))
    return out


def drop_secrets(manifests: list[str]) -> list[dict[str, Any]]:
    """렌더 결과(JSON 문자열 목록) → 객체 목록. Secret 은 버린다."""
    out = []
    for m in manifests:
        try:
            obj = json.loads(m)
        except (TypeError, ValueError):
            continue
        if isinstance(obj, dict) and obj.get("kind") != "Secret":
            out.append(obj)
    return out


class ArgoCD:
    def __init__(self, url: str, token: str, timeout: float = 20.0):
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout

    async def _get(self, path: str, params: Any = None) -> Any:
        try:
            async with httpx2.AsyncClient(timeout=self._timeout) as c:
                r = await c.get(self._url + path, params=params, headers=self._headers)
        except Exception as e:  # noqa: BLE001 — 닿지 못함은 모두 같은 처리
            raise Unavailable(f"Argo CD 에 닿지 못했습니다: {type(e).__name__}") from e
        if r.status_code >= 500 or r.status_code in (401, 403):
            raise Unavailable(f"Argo CD 응답 {r.status_code}")
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise Unavailable(f"Argo CD 응답 {r.status_code}")
        return r.json()

    async def apps(self) -> list[dict[str, Any]]:
        data = await self._get("/api/v1/applications",
                               {"fields": "items.metadata.name,items.spec.source,items.spec.sources,items.spec.destination,items.status.resources"})
        return (data or {}).get("items") or []

    async def app(self, name: str) -> dict[str, Any] | None:
        return await self._get(f"/api/v1/applications/{name}")

    async def manifests(self, name: str, *, revision: str | None = None, source: Source | None = None) -> list[dict[str, Any]]:
        """앱의 렌더 결과 (Secret 버림). source 가 여러 소스 앱의 한 소스면 그 소스만 revision 으로."""
        params: list[tuple[str, str]] = []
        if revision and source and source.position:
            params += [("revisions", revision), ("sourcePositions", str(source.position))]
        elif revision:
            params.append(("revision", revision))
        data = await self._get(f"/api/v1/applications/{name}/manifests", params or None)
        return drop_secrets((data or {}).get("manifests") or [])
