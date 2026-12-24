"""새 리소스 수정안: KubeScope 만들기 화면의 "수정안으로 만들기" (설계: langGraph docs/fix-proposal-loop-design.md "새 리소스").

고칠 파일이 없으므로 둘 곳을 규칙으로 고르고, 내용은 모델이 쓰지 않는다. 사람이 화면에서 쓴 YAML 을 새 파일로 넣고,
디렉터리에 kustomization.yaml 이 있으면 resources 끝에 더한다. 렌더 비교는 그 리소스 하나만 생기고 나머지는 그대로여야 통과.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any

import yaml

from . import argocd, fixcheck
from .argocd import ArgoCD, Owner
from .gateway import Denied, Gateway
from .locate import Found, NotTarget, manifest_connections

# kube-state-metrics 로 생김을 확인할 수 있는 종류 (KubeScope 의 목록과 같다). Secret 은 값이 저장소에 들어가 받지 않는다.
KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Service", "Ingress", "ConfigMap", "NetworkPolicy",
                   "HorizontalPodAutoscaler", "PodDisruptionBudget", "PersistentVolumeClaim", "ServiceAccount"})
MAX_MANIFEST = 6000
KUSTOMIZATION = ("kustomization.yaml", "kustomization.yml", "Kustomization")
_RESOURCES = re.compile(r"^resources:\s*(#.*)?$")


@dataclass(frozen=True)
class Place:
    found: Found
    kustomization: str | None  # 더할 kustomization 파일 경로


def parse(text: str, target: dict[str, str]) -> tuple[dict[str, Any] | None, str]:
    """화면에서 쓴 YAML: 리소스 하나, 종류·이름이 대상과 같고 네임스페이스는 비었거나 같아야 한다. (문서, 틀린 까닭)."""
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_MANIFEST:
        return None, f"YAML 이 비었거나 {MAX_MANIFEST // 1000}KB 를 넘습니다"
    try:
        docs = fixcheck.parse(text)
    except (yaml.YAMLError, TypeError):
        return None, "YAML 을 읽을 수 없습니다"
    if len(docs) != 1:
        return None, "리소스 하나만 넣을 수 있습니다"
    d = docs[0]
    kind, ns, name = fixcheck.ident(d)
    if kind not in KINDS or not d.get("apiVersion"):
        return None, f"{kind or '종류 없음'} 은 수정안으로 만들 수 없습니다"
    if kind != target.get("kind") or name != target.get("name") or (ns and ns != target.get("namespace")):
        return None, "YAML 의 종류·이름·네임스페이스가 요청과 다릅니다"
    return d, ""


def from_handoff(raw: Any, targets: list[dict[str, str]]) -> dict[str, str] | None:
    """인계서의 create 칸. 대상이 하나이고 YAML 이 맞을 때만."""
    if not isinstance(raw, dict) or len(targets) != 1:
        return None
    text = raw.get("manifest")
    doc, _ = parse(text, targets[0]) if isinstance(text, str) else (None, "")
    return {"manifest": text if text.endswith("\n") else text + "\n"} if doc is not None else None


def file_name(kind: str, name: str) -> str:
    return f"{kind.lower()}-{name}.yaml"


def add_to_kustomization(text: str, fname: str) -> str:
    """resources 목록 끝에 한 줄을 더한다. 다른 줄은 그대로 두고, 다시 읽어 resources 만 한 줄 늘었는지 본다."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        raise ValueError("kustomization.yaml 을 읽을 수 없습니다") from None
    res = data.get("resources") if isinstance(data, dict) else None
    if not isinstance(res, list):
        raise ValueError("kustomization.yaml 에 resources 목록이 없습니다")
    if fname in res:
        return text
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _RESOURCES.match(line.rstrip("\r\n"))), None)
    if start is None:
        raise ValueError("kustomization.yaml 의 resources 가 한 줄 목록이라 더하지 않았습니다")
    last, item = start, "- "
    for k in range(start + 1, len(lines)):
        line = lines[k]
        body = line.lstrip()
        if not body.strip() or body.startswith("#"):
            continue
        if line[0] not in " -":
            break
        if body.startswith("- "):
            item = line[: len(line) - len(body)] + "- "
        last = k
    if not lines[last].endswith("\n"):
        lines[last] += "\n"
    lines.insert(last + 1, f"{item}{fname}\n")
    out = "".join(lines)
    after = yaml.safe_load(out)
    if not isinstance(after, dict) or after.get("resources") != [*res, fname] or {k: v for k, v in after.items() if k != "resources"} != {
            k: v for k, v in data.items() if k != "resources"}:
        raise ValueError("kustomization.yaml 에 새 파일을 더하지 못했습니다")
    return out


def _candidates(apps: list[dict[str, Any]], ns: str) -> list[dict[str, Any]]:
    """그 네임스페이스를 맡는 앱: 대상 네임스페이스가 같은 앱 먼저, 그다음 그 네임스페이스 리소스를 많이 관리하는 앱."""
    scored = []
    for app in apps:
        dest = ((app.get("spec") or {}).get("destination") or {}).get("namespace") or ""
        n = sum(1 for r in (app.get("status") or {}).get("resources") or [] if (r.get("namespace") or "") == ns and r.get("kind") != "Application")
        if dest == ns or n:
            scored.append((dest != ns, -n, app["metadata"]["name"], app))
    return [a for *_, a in sorted(scored, key=lambda s: s[:3])]


async def locate_new(handoff: dict[str, Any], argo: ArgoCD, gw: Gateway) -> Place:
    t = (handoff.get("targets") or [{}])[0]
    kind, ns, name = t.get("kind") or "", t.get("namespace") or "", t.get("name") or ""
    doc, why = parse((handoff.get("create") or {}).get("manifest"), t)
    if doc is None:
        raise NotTarget(why)
    apps = await argo.apps()
    if argocd.find_owner(apps, kind, ns, name):
        raise NotTarget(f"{kind} {ns}/{name} 는 이미 Argo CD 가 관리합니다. 있는 파일을 고치세요")
    cands = _candidates(apps, ns)
    if not cands:
        raise NotTarget(f"네임스페이스 {ns} 를 맡는 Argo CD 앱이 없습니다")
    conns = await gw.connections()
    seen: list[str] = []
    fname = file_name(kind, name)
    for brief in cands:
        app = await argo.app(brief["metadata"]["name"]) or brief
        dest = ((app.get("spec") or {}).get("destination") or {}).get("namespace") or ""
        if dest != ns and not (doc.get("metadata") or {}).get("namespace"):
            seen.append(f"{brief['metadata']['name']}: 대상 네임스페이스가 {dest or '없음'} (YAML 에 namespace 를 적으면 이 앱에 둡니다)")
            continue
        dirs = [s for s in argocd.sources(app) if s.kind == "dir"]
        if not dirs:
            seen.append(f"{brief['metadata']['name']}: 매니페스트 디렉터리 소스가 없음 (차트만)")
            continue
        for src in dirs:
            path = f"{src.path}/{fname}" if src.path else fname
            for cname, c in manifest_connections(conns, src.repo):
                branch = c.get("branch") or "main"
                try:
                    if await gw.read(cname, path, branch):
                        raise NotTarget(f"{src.repo}/{path} 가 이미 있습니다")
                    names = {f.get("name"): f.get("path") for f in await gw.listdir(cname, src.path, branch)}
                except Denied:
                    continue
                kust = next((names[k] for k in KUSTOMIZATION if names.get(k)), None)
                owner = Owner(brief["metadata"]["name"], kind, ns, name)
                return Place(Found(cname, c["repo"], path, branch, "", owner, src), kust)
            seen.append(f"{brief['metadata']['name']}: {src.repo}/{src.path} 를 다루는 연결이 없음")
    raise NotTarget("; ".join(seen)[:500])


def file_diff(path: str, before: str, after: str) -> str:
    return "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}", n=2))


def check_rendered(before: list[dict[str, Any]], after: list[dict[str, Any]], target: dict[str, str]) -> fixcheck.Result:
    """렌더 결과에 그 리소스 하나만 새로 생기고 다른 리소스는 그대로인지."""
    r = fixcheck.Result(ok=False)
    bm = {fixcheck._rid(d): d for d in before}
    am = {fixcheck._rid(d): d for d in after}
    want = f"{target['kind']} {target['namespace']}/{target['name']}"
    added, removed = sorted(set(am) - set(bm)), sorted(set(bm) - set(am))
    changed = sorted(k for k in bm if k in am and bm[k] != am[k])
    # 네임스페이스를 적지 않은 매니페스트는 렌더 결과에도 없다 (앱의 대상 네임스페이스로 들어간다)
    if added == [f"{target['kind']} {target['name']}"]:
        added = [want]
    if added != [want]:
        r.errors.append(f"렌더 결과에 {want} 하나만 새로 생겨야 합니다 (생긴 것: {', '.join(added) or '없음'}).")
    if removed or changed:
        r.errors.append("다른 리소스가 바뀝니다 (" + ", ".join([f"-{x}" for x in removed] + [f"~{x}" for x in changed]) + ").")
    if not r.errors:
        r.changes = [fixcheck.Change(want, None, "새로 만듦")]
        r.targets = [dict(target)]
        r.impact = [f"{want} 를 새로 만듭니다"]
        if target["kind"] in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"):
            r.impact.append("적은 이미지로 Pod 를 띄웁니다")
    r.ok = not r.errors
    return r


async def render_check(argo: ArgoCD, dry: Any, app: str, source: Any, base_commit: str, new_commit: str, target: dict[str, str]) -> fixcheck.Result:
    """기준 커밋과 새 커밋의 렌더 비교 (그 리소스 하나만 생김), 생긴 리소스의 서버 dry-run."""
    before = await argo.manifests(app, revision=base_commit, source=source)
    after = await argo.manifests(app, revision=new_commit, source=source)
    r = check_rendered(before, after, target)
    if not r.ok:
        return r
    want = f"{target['kind']} {target['namespace']}/{target['name']}"
    obj = next((d for d in after if fixcheck.ident(d)[0::2] == (target["kind"], target["name"]) and fixcheck.ident(d)[1] in ("", target["namespace"])), None)
    if obj is not None:
        obj = {**obj, "metadata": {**(obj.get("metadata") or {}), "namespace": target["namespace"]}}
        ok, why = await dry.apply(obj)
        if not ok:
            r.errors.append(f"{want} 서버 dry-run 거절: {why}")
    r.ok = not r.errors
    return r
