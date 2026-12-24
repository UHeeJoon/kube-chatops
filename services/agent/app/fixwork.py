"""수정안 만들기 (설정 수정): 쓰기 → 파일 검사 → fix/ 커밋 → 렌더 비교·dry-run → 저장소 CI.

모델은 바꿀 부분(찾을 글 → 바꿀 글)만 내고, 적용은 코드가 한다 (주석·순서 보존). 모델에 보내는 파일·로그는 비밀 같은 값을 가린다.
어느 검사든 실패하면 이유를 모델에 돌려 다시 쓴다 (시도는 진행기의 attempts 로 센다).
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import yaml

from . import fixcheck
from .argocd import ArgoCD
from .dryrun import DryRun
from .gateway import Denied, Gateway, Unavailable
from .handoff import _SECRETISH
from .progress import readable_diff

MASK = "••••"
CI_OK = frozenset({"success", "skipped", "neutral"})
LOG_FEEDBACK = 3000

WRITE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["edits", "title", "reason", "not_fixable"],
    "properties": {
        "edits": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["find", "replace"],
                                             "properties": {"find": {"type": "string"}, "replace": {"type": "string"}}}},
        "title": {"type": "string"},
        "reason": {"type": "string"},
        "not_fixable": {"type": ["string", "null"]},
    },
}

WRITE_SYSTEM = """너는 쿠버네티스 설정 파일 하나를 고치는 수정안을 쓴다. 조사 결과(인계서)의 원인을 없애는 가장 작은 변경만 넣는다.

바꿀 수 있는 칸 (밖은 검사에서 거절된다):
- 컨테이너 resources 의 limits·requests (cpu, memory, ephemeral-storage): 지금 값의 0.5~4배
- 프로브 시간 칸과 httpGet path·port
- replicas: kube-chatops.io/max-replicas 어노테이션 이하 (없으면 바꿀 수 없음)
- Deployment strategy, minReadySeconds, progressDeadlineSeconds
- 컨테이너 env 의 value (비밀 같은 이름이나 valueFrom 은 안 됨)
- ConfigMap data, 파드 템플릿 checksum/* 어노테이션, HPA minReplicas·maxReplicas
- Helm values 파일이면 위 값들에 닿는 칸 (차트가 렌더한 결과로 판정한다)
리소스를 만들거나 없애지 않는다. 이미지·권한·네트워크 정책·Secret·차트 버전은 사람 몫이다.

출력:
- edits: 파일에서 찾을 글(find)과 바꿀 글(replace). find 는 파일에 정확히 한 번 나오는 글이어야 한다 (앞뒤 줄을 넣어 고유하게).
  들여쓰기·주석을 그대로 두고, 바뀌는 줄 끝에 이유 주석을 붙이지 않는다. 가려진 값(••••)은 find 에 넣지 않는다.
- title: PR 제목. 40자 안팎 한 줄, 앱 이름과 바뀌는 값 (예: "demo-app 메모리 한도 24Mi → 96Mi"). 접두어(fix: 등)·마침표 없이.
- reason: 왜 이 값으로 바꾸는지 한두 문장 (한국어). 사람이 읽는 말로 쓰고, 이 검사의 규칙(허용 범위, 몇 배까지 등)은 쓰지 않는다.
- not_fixable: 이 파일로는 원인을 고칠 수 없으면 그 이유 (edits 는 비움). 고칠 수 있으면 null.
지난 시도의 실패 이유가 있으면 그것을 고친 새 수정안을 낸다 (원본 파일 기준).
previous_attempts 가 있으면 이 사건에 이미 반영했지만 나아지지 않은 수정안들과 그 원인 분석이다. 파일에는 그 변경이 들어 있다.
같은 가설·같은 값을 되풀이하지 않고, 분석이 undo 를 권했으면 지난 변경을 이 수정안에서 함께 물린다."""


class EditError(ValueError):
    pass


@dataclass
class Draft:
    content: str
    reason: str
    diff: str
    changes: list[str] = field(default_factory=list)
    impact: list[str] = field(default_factory=list)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()


def mask(text: str) -> str:
    return _SECRETISH.sub(MASK, text)


def apply_edits(text: str, edits: list[dict[str, str]]) -> str:
    if not edits:
        raise EditError("바꿀 부분이 없습니다.")
    for i, e in enumerate(edits, 1):
        find, repl = e.get("find") or "", e.get("replace") or ""
        if MASK in find:
            raise EditError(f"{i}번째 찾을 글에 가려진 값(••••)이 있습니다. 가려진 줄은 바꿀 수 없습니다.")
        n = text.count(find) if find else 0
        if n != 1:
            raise EditError(f"{i}번째 찾을 글이 파일에 {n}번 나옵니다 (정확히 한 번이어야 함): {find[:120]!r}")
        text = text.replace(find, repl, 1)
    return text


def check_file(source_kind: str, original: str, proposed: str) -> fixcheck.Result:
    """검사 1 (파일). 매니페스트는 칸 단위 허용 검사, values 는 형식만 (칸 판정은 렌더 비교에서)."""
    if source_kind == "dir":
        return fixcheck.check(original, proposed)
    r = fixcheck.Result(ok=False)
    if len(proposed.encode()) > fixcheck.MAX_BYTES:
        r.errors.append(f"파일이 {fixcheck.MAX_BYTES // 1024}KB 를 넘습니다.")
        return r
    try:
        list(yaml.safe_load_all(proposed))
    except yaml.YAMLError as e:
        r.errors.append(f"YAML 을 읽을 수 없습니다: {str(e).splitlines()[0]}")
        return r
    if proposed == original:
        r.errors.append("원본과 달라진 곳이 없습니다.")
        return r
    import difflib
    r.diff = "".join(difflib.unified_diff(original.splitlines(keepends=True), proposed.splitlines(keepends=True), "before", "after", n=2))
    r.ok = True
    return r


def prompt(handoff: dict[str, Any], path: str, source_kind: str, app: str, text: str, feedback: str | None) -> str:
    h = {k: handoff.get(k) for k in ("category", "targets", "hypothesis", "evidence", "done_when")}
    kind = "쿠버네티스 매니페스트" if source_kind == "dir" else f"Argo CD 앱 {app} 의 Helm values"
    parts = [f"<handoff>\n{json.dumps(h, ensure_ascii=False)}\n</handoff>",
             f"<file path=\"{path}\" kind=\"{kind}\">\n{mask(text)}\n</file>"]
    if handoff.get("previous"):
        parts.append(f"<previous_attempts>\n{mask(json.dumps(handoff['previous'], ensure_ascii=False))[:4000]}\n</previous_attempts>")
    if feedback:
        parts.append(f"<last_attempt_failed>\n{mask(feedback)[:LOG_FEEDBACK + 1000]}\n</last_attempt_failed>")
    return "\n".join(parts)


# ── 저장소 (gateway, fix/ 브랜치) ─────────────────────────────────────

async def head(gw: Gateway, conn: str, branch: str) -> str | None:
    try:
        ref = await gw.github("GET", conn, f"git/ref/heads/{branch}")
    except Denied:
        return None
    return ((ref or {}).get("object") or {}).get("sha")


async def commit(gw: Gateway, conn: str, base_branch: str, branch: str, path: str, content: str, message: str) -> tuple[str, str]:
    """fix 브랜치(없으면 기본 브랜치 끝에서 만든다)에 파일 하나를 커밋한다. (브랜치를 만든 기준 커밋, 새 커밋)."""
    base = await head(gw, conn, base_branch)
    if not base:
        raise Denied(f"기본 브랜치 {base_branch} 를 읽지 못했습니다")
    if not await head(gw, conn, branch):
        await gw.github("POST", conn, "git/refs", body={"ref": f"refs/heads/{branch}", "sha": base})
    cur = await gw.read(conn, path, branch)
    body = {"message": message, "content": base64.b64encode(content.encode()).decode(), "branch": branch}
    if cur:
        body["sha"] = cur[1]
    data = await gw.github("PUT", conn, f"contents/{quote(path)}", body=body)
    return base, ((data or {}).get("commit") or {}).get("sha") or ""


async def discard_branch(gw: Gateway, conn: str, branch: str) -> None:
    """fix/ 브랜치를 지운다. 이미 없으면 끝난 것으로 본다: GitHub 의 "병합하면 브랜치 지우기" 로 먼저 지워지면
    DELETE 가 422(게이트웨이를 거치면 400)로 오는데, 이것을 장애로 보고 미루면 병합 뒤 진행이 끝없이 멈춘다 (12-14 운영 시험)."""
    try:
        await gw.github("DELETE", conn, f"git/refs/heads/{branch}")
    except Denied:
        pass
    except Unavailable:
        try:
            await gw.github("GET", conn, f"git/ref/heads/{branch}")
        except Denied:
            return  # 없음 = 이미 지워짐
        raise


async def ci_result(gw: Gateway, conn: str, sha: str, checks: list[str]) -> tuple[str, str]:
    """("pending" | "success" | "failure", 실패면 모델에 돌려줄 이유와 로그 끝부분)."""
    data = await gw.github("GET", conn, f"commits/{sha}/check-runs", {"filter": "latest", "per_page": "100"})
    runs = {r.get("name"): r for r in (data or {}).get("check_runs") or []}
    want = checks or sorted(runs)
    if not want or any(n not in runs or runs[n].get("status") != "completed" for n in want):
        return "pending", ""
    bad = [runs[n] for n in want if runs[n].get("conclusion") not in CI_OK]
    if not bad:
        return "success", ""
    lines = [f"저장소 CI 의 판정 검사가 실패했습니다: {', '.join(r.get('name', '?') + '=' + str(r.get('conclusion')) for r in bad)}"]
    try:
        log = await gw.github("GET", conn, f"actions/jobs/{bad[0].get('id')}/logs")
        tail = mask(str((log or {}).get("tail") or ""))[-LOG_FEEDBACK:]
        if tail:
            lines.append(f"{bad[0].get('name')} 로그 끝부분:\n{tail}")
    except Denied:
        pass
    return "failure", "\n".join(lines)


# ── 렌더 비교·dry-run ───────────────────────────────────────────────

async def render_check(argo: ArgoCD, dry: DryRun, app: str, source: Any, base_commit: str, new_commit: str) -> fixcheck.Result:
    """검사 2·4: 기준 커밋과 수정 커밋의 렌더 결과 비교, 바뀌는 리소스의 서버 dry-run."""
    before = await argo.manifests(app, revision=base_commit, source=source)
    after = await argo.manifests(app, revision=new_commit, source=source)
    r = fixcheck.check_rendered(before, after)
    if not r.ok:
        return r
    index = {fixcheck._rid(d): d for d in after}
    for t in r.targets:
        rid = f"{t['kind']} {t['namespace']}/{t['name']}" if t["namespace"] else f"{t['kind']} {t['name']}"
        obj = index.get(rid)
        if obj is None or obj.get("kind") == "Application":
            continue
        ok, why = await dry.apply(obj)
        if not ok:
            r.errors.append(f"{rid} 서버 dry-run 거절: {why}")
    r.ok = not r.errors
    return r


# ── PR ─────────────────────────────────────────────────────────────

def pr_title(run: dict[str, Any]) -> str:
    """사람이 읽는 짧은 제목: 모델이 쓴 title, 없으면 앱과 파일. 자를 때는 낱말 중간에서 자르지 않는다."""
    w = run.get("work") or {}
    t = " ".join(str(w.get("title") or "").split()) or f"{w.get('app') or run.get('connection')} {run.get('path')} 고침"
    if len(t) > 72:
        t = t[:72].rsplit(" ", 1)[0] + "…"
    return t


def pr_body(run: dict[str, Any], user: str) -> str:
    """원인 → 바꾼 내용과 바뀌는 줄 → 영향 → 반영 뒤 확인 → 검사·승인 (설계의 Diff 형식 · PR).
    칸 경로 목록은 diff 와 겹치고 읽기 어려워 넣지 않는다."""
    w, h = run.get("work") or {}, run.get("handoff") or {}
    dw = h.get("done_when") or {}
    diff = readable_diff(run.get("patch") or "", run.get("path"))
    if diff.count("\n") > 200:
        diff = "\n".join(diff.splitlines()[:200]) + "\n… (브랜치에서 전체 보기)"
    lines = [
        "## 원인",
        mask(str(h.get("hypothesis") or "")),
        "",
        "## 바꾼 내용",
        mask(str(w.get("reason") or "")),
        "",
        "```diff",
        mask(diff).rstrip("\n"),
        "```",
        "",
        "## 영향",
        *[f"- {i}" for i in w.get("impact") or ["(없음)"]],
        "",
        "## 반영 뒤 확인",
        (f"병합하면 kube-chatops 가 {dw.get('window', '')} 동안 새 리소스가 클러스터에 보이는지 봅니다. 되돌리려면 이 PR 을 revert 하세요."
         if w.get("create") else
         f"병합하면 kube-chatops 가 반영을 기다렸다가 {dw.get('window', '')} 동안 아래 값이 {dw.get('op', '')} {dw.get('threshold', '')} 인지 봅니다. "
         "나아지지 않으면 Slack 에 [되돌리기] 가 붙습니다."),
        "",
        f"`{dw.get('query', '')}`",
        "",
        "## 검사",
        f"파일 검사, Argo CD 렌더 비교, 서버 dry-run, 저장소 CI 통과 (시도 {run.get('attempts', 0)}번).",
        "",
        "---",
        f"kube-chatops 수정안 `{run['id']}`" + (f" · 사건 #{run['incident_id']}" if run.get("incident_id") else "")
        + f" · {'KubeScope' if user.startswith('kubescope:') else 'Slack'} 에서 `{user}` 가 올림. 병합은 사람이 합니다. 되돌리려면 이 PR 을 revert 하세요.",
    ]
    return "\n".join(lines)[:60000]
