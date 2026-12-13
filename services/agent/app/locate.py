"""대상 찾기 (수정안 루프, 설정 수정): 인계서의 대상 → Argo CD 소유 앱 → 소스 → 고칠 파일 → 저장소 연결.

허용은 리소스 어노테이션이 아니라 연결이다. 찾은 저장소·파일을 맡는 연결(role manifests, agent 가 쓸 수 있음)이 없으면 "대상 아님".
연결이 파일을 다루는지는 gateway 가 판정한다 (읽기가 거절되면 그 연결의 것이 아님).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import yaml

from . import argocd
from .argocd import ArgoCD, Owner, Source
from .gateway import Denied, Gateway

MAX_DIR_FILES = 40


@dataclass(frozen=True)
class Found:
    connection: str
    repo: str
    path: str
    branch: str
    base_sha: str
    owner: Owner
    source: Source


class NotTarget(Exception):
    """고칠 대상이 아님 (시도로 세지 않음). 이유는 사람에게 보인다."""


def defines(text: str, kind: str, name: str, namespace: str) -> bool:
    """YAML 파일(여러 문서)이 그 리소스를 정의하는가. 네임스페이스가 적혀 있지 않으면 앱의 대상 네임스페이스로 본다."""
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        return False
    for d in docs:
        if not isinstance(d, dict) or d.get("kind") != kind:
            continue
        meta = d.get("metadata") or {}
        if meta.get("name") == name and (meta.get("namespace") or namespace) == namespace:
            return True
    return False


def manifest_connections(conns: dict[str, dict[str, Any]], repo: str) -> list[tuple[str, dict[str, Any]]]:
    return sorted(((k, v) for k, v in conns.items() if v.get("role") == "manifests" and (v.get("repo") or "").lower() == repo.lower()),
                  key=lambda kv: kv[0])


async def _in_dir(gw: Gateway, conn: str, branch: str, src: Source, owner: Owner) -> tuple[str, str] | None:
    files = [f for f in await gw.listdir(conn, src.path, branch) if (f.get("name") or "").endswith((".yaml", ".yml"))]
    for f in files[:MAX_DIR_FILES]:
        got = await gw.read(conn, f["path"], branch)
        if got and defines(got[0], owner.kind, owner.name, owner.namespace):
            return f["path"], got[1]
    return None


async def locate(handoff: dict[str, Any], argo: ArgoCD, gw: Gateway) -> Found:
    targets = handoff.get("targets") or []
    if not targets:
        raise NotTarget("인계서에 대상이 없습니다")
    apps = await argo.apps()
    conns = await gw.connections()
    seen: list[str] = []
    for t in targets:
        owner = argocd.find_owner(apps, t.get("kind") or "", t.get("namespace") or "", t.get("name") or "")
        if owner is None:
            seen.append(f"{t.get('kind')} {t.get('namespace')}/{t.get('name')}: Argo CD 가 관리하지 않음")
            continue
        app = await argo.app(owner.app)
        srcs = argocd.sources(app or {})
        if not srcs:
            seen.append(f"{owner.app}: 고칠 수 있는 소스가 없음 (차트만)")
            continue
        for src in srcs:
            cands = manifest_connections(conns, src.repo)
            if not cands:
                seen.append(f"{owner.app}: {src.repo} 를 맡는 연결이 없음")
                continue
            for name, c in cands:
                branch = c.get("branch") or "main"
                try:
                    if src.kind == "values":
                        got = await gw.read(name, src.path, branch)
                        hit = (src.path, got[1]) if got else None
                    else:
                        hit = await _in_dir(gw, name, branch, src, owner)
                except Denied:
                    hit = None
                if hit:
                    return Found(name, c["repo"], hit[0], branch, hit[1], owner, src)
            seen.append(f"{owner.app}: {src.repo}/{src.path} 를 연결이 다루지 않음")
    raise NotTarget("; ".join(seen)[:500] or "고칠 파일을 찾지 못했습니다")
