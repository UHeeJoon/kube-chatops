"""수정안 검사: 모델이 고친 매니페스트를 결정적으로 검사한다 (설계: langGraph docs/fix-proposal-loop-design.md).

모델은 파일을 쓰기만 하고, 통과·실패는 여기서 정한다. 실패 이유는 그대로 모델에 돌려 다시 쓰게 하므로
사람이 읽어도, 모델이 읽어도 고칠 곳을 알 수 있게 칸 경로와 함께 쓴다.

- parse: YAML 문서들. 원본과 같은 수·같은 kind·이름·네임스페이스여야 한다.
- field_diff: 칸 단위 바뀜 (경로, 전, 후). 리스트는 name 이 있으면 name 으로 맞춘다 (containers[app]).
- safety: 바꿀 수 없는 칸 (보안·권한·정체성·조치 허용 표시), 상한.
- impact: 파드가 다시 뜨는지, 몇 개, 무엇이 영향을 받는지 (클러스터 없이 파일로 알 수 있는 것).
- check_rendered: 고친 파일이 무엇이든(매니페스트, Helm values, Application) Argo CD 가 렌더한 전·후 리소스를 비교해
  같은 허용 규칙을 적용한다. values 칸 이름은 차트마다 달라 파일만 보고는 무엇이 바뀌는지 모른다.
클러스터가 필요한 검사(렌더, 서버 dry-run, 이 ConfigMap 을 쓰는 워크로드)는 fix 그래프가 따로 한다.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

MAX_BYTES = 64 * 1024
MAX_RESOURCE_FACTOR = 4.0
MIN_RESOURCE_FACTOR = 0.5  # 한도를 절반 밑으로 줄이는 것은 사람이 사용량을 보고 정할 일
_WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet"}

# 바꿀 수 있는 칸 (허용 목록). 여기 없는 칸은 모두 실패다: 금지 목록은 빠뜨린 칸(envFrom, Secret 볼륨, args …)이 그대로 열린다.
# 수정안의 근거(로그·이벤트)에는 공격자가 쓴 글이 섞일 수 있어, 모델이 쓸 수 있는 칸 자체를 운영 값으로 좁힌다.
_C = r"spec\.template\.spec\.containers\[[^\]]+\]"
_PROBE = r"(readinessProbe|livenessProbe|startupProbe)"
_ALLOWED: list[re.Pattern[str]] = [re.compile(x) for x in (
    r"^spec\.replicas$",
    r"^spec\.(strategy|minReadySeconds|progressDeadlineSeconds)(\.|$)",
    _C + r"\.resources\.(limits|requests)\.(cpu|memory|ephemeral-storage)$",
    _C + r"\." + _PROBE + r"\.(initialDelaySeconds|periodSeconds|timeoutSeconds|failureThreshold|successThreshold)$",
    _C + r"\." + _PROBE + r"\.httpGet\.(path|port)$",
    _C + r"\.image$",
    _C + r"\.env\[[^\]]+\](\.value)?$",
    r"^data\.[^.]+$",  # ConfigMap 값
    r"^spec\.template\.metadata\.annotations\.checksum/[^.]+$",  # Helm 이 설정 해시로 붙이는 재시작 표시
    r"^spec\.(minReplicas|maxReplicas)$",  # HPA
    r"^spec\.syncPolicy\.(syncOptions|retry)(\.|\[|$)",  # Application: 동기화 방식만
    r"^spec\.ignoreDifferences(\.|\[|$)",
)]
# 렌더 결과에서 바뀌어도 되는 리소스 종류. 그 밖(권한, 네트워크 정책, 클러스터 범위, Secret …)이 바뀌면 사람 몫.
RENDER_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "ConfigMap", "HorizontalPodAutoscaler", "Application"})
MAX_CHANGED_RESOURCES = 5
_SECRETY = re.compile(r"TOKEN|PASSWORD|PASSWD|SECRET|KEY|CREDENTIAL", re.IGNORECASE)

# 바꿀 수 없는 칸 중 이유를 따로 알려 줄 것: (경로 정규식, 이유). 경로는 field_diff 의 표기.
_LOCKED: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(kind|apiVersion|metadata\.(name|namespace))$"), "리소스 정체성(kind·이름·네임스페이스)"),
    (re.compile(r"^spec\.selector(\.|$)"), "selector (다른 파드를 고르게 된다)"),
    (re.compile(r"(^|\.)securityContext(\.|$)"), "securityContext (격리 약화)"),
    (re.compile(r"\.(hostNetwork|hostPID|hostIPC)$"), "호스트 네임스페이스 공유"),
    (re.compile(r"\.volumes\[[^\]]+\]\.hostPath(\.|$)"), "hostPath 볼륨"),
    (re.compile(r"\.(serviceAccountName|serviceAccount|automountServiceAccountToken)$"), "서비스 계정 (권한 변경)"),
    (re.compile(r"(^|\.)metadata\.(labels|annotations)\.(kube-chatops\.io/[^.]+|kube-chatops/purpose)$"), "kube-chatops 조치 허용·보호 표시"),
    (re.compile(r"\.template\.metadata\.labels(\.|$)"), "파드 라벨 (Service·NetworkPolicy 가 고르는 기준)"),
    (re.compile(r"\.containers\[[^\]]+\]\.env\[[^\]]+\]\.valueFrom\.secretKeyRef(\.|$)"), "Secret 참조 추가·변경"),
    (re.compile(r"\.(command)$|\.containers\[[^\]]+\]\.command(\[|$)"), "실행 명령 (command)"),
]


@dataclass
class Change:
    path: str
    before: Any
    after: Any

    def text(self) -> str:
        return f"{self.path}: {_short(self.before)} → {_short(self.after)}"


@dataclass
class Result:
    ok: bool
    errors: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    diff: str = ""
    impact: list[str] = field(default_factory=list)
    targets: list[dict[str, str]] = field(default_factory=list)

    def feedback(self) -> str:
        """모델에 돌려줄 글: 무엇이 왜 안 되는지."""
        return "검사 실패:\n" + "\n".join(f"- {e}" for e in self.errors)


def _short(v: Any) -> str:
    if v is None:
        return "(없음)"
    s = v if isinstance(v, str) else yaml.safe_dump(v, default_flow_style=True, allow_unicode=True).strip()
    return s if len(s) <= 80 else s[:79] + "…"


def parse(text: str) -> list[dict[str, Any]]:
    docs = [d for d in yaml.safe_load_all(text) if d is not None]
    for d in docs:
        if not isinstance(d, dict):
            raise TypeError("매니페스트 문서가 객체가 아닙니다")
    return docs


def ident(doc: dict[str, Any]) -> tuple[str, str, str]:
    md = doc.get("metadata") or {}
    return str(doc.get("kind", "")), str(md.get("namespace", "")), str(md.get("name", ""))


def _key(item: Any, i: int) -> str:
    if isinstance(item, dict) and isinstance(item.get("name"), str):
        return item["name"]
    return str(i)


def field_diff(a: Any, b: Any, path: str = "") -> list[Change]:
    """두 값의 칸 단위 차이. 리스트는 name 이 있으면 name 으로, 없으면 순서로 맞춘다."""
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[Change] = []
        for k in sorted(set(a) | set(b), key=str):
            p = f"{path}.{k}" if path else str(k)
            if k not in a:  # 새로 생긴 목록도 항목 단위로 (env[NAME] 마다 검사하도록)
                out += field_diff([], b[k], p) if isinstance(b[k], list) and b[k] else [Change(p, None, b[k])]
            elif k not in b:
                out += field_diff(a[k], [], p) if isinstance(a[k], list) and a[k] else [Change(p, a[k], None)]
            else:
                out += field_diff(a[k], b[k], p)
        return out
    if isinstance(a, list) and isinstance(b, list):
        named = all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in a + b) and (a or b)
        if named:
            am = {_key(x, i): x for i, x in enumerate(a)}
            bm = {_key(x, i): x for i, x in enumerate(b)}
            out = []
            for k in list(am) + [k for k in bm if k not in am]:
                p = f"{path}[{k}]"
                out += [Change(p, None, bm[k])] if k not in am else [Change(p, am[k], None)] if k not in bm else field_diff(am[k], bm[k], p)
            return out
        if a == b:
            return []
        if all(not isinstance(x, (dict, list)) for x in a + b):
            return [Change(path, a, b)]
        out = []
        for i in range(max(len(a), len(b))):
            p = f"{path}[{i}]"
            out += field_diff(a[i] if i < len(a) else None, b[i] if i < len(b) else None, p)
        return out
    return [] if a == b else [Change(path, a, b)]


_QTY = re.compile(r"^([0-9.]+)([a-zA-Z]*)$")
_UNIT = {"": 1, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}


def quantity(v: Any) -> float | None:
    m = _QTY.match(str(v)) if v is not None else None
    if not m or m.group(2) not in _UNIT:
        return None
    try:
        return float(m.group(1)) * _UNIT[m.group(2)]
    except ValueError:
        return None


def safety(before: dict[str, Any], after: dict[str, Any], changes: list[Change], own_image: str = "") -> list[str]:
    errs: list[str] = []
    if before.get("kind") == "Secret":
        return ["Secret 은 수정안으로 바꿀 수 없습니다."]
    for c in changes:
        why = next((w for rx, w in _LOCKED if rx.search(c.path)), None)
        if why:
            errs.append(f"{c.path} 는 수정안으로 바꿀 수 없습니다: {why}. 이 칸은 그대로 두세요.")
            continue
        if not any(rx.search(c.path) for rx in _ALLOWED):
            errs.append(f"{c.path} 는 수정안이 바꿀 수 있는 칸이 아닙니다 (자원, 프로브 시간, replicas, 이미지 태그, 일반 환경 변수, ConfigMap 값만). 그대로 두세요.")
            continue
        m = re.search(r"\.env\[([^\]]+)\]", c.path)
        if m and (_SECRETY.search(m.group(1)) or (isinstance(c.after, dict) and "valueFrom" in c.after)):
            errs.append(f"{c.path}: 비밀처럼 보이는 환경 변수나 valueFrom 은 수정안으로 바꿀 수 없습니다.")
        if re.search(r"\.containers\[[^\]]+\]\.image$", c.path) and isinstance(c.before, str) and isinstance(c.after, str):
            if c.before.split("@")[0].rsplit(":", 1)[0] != c.after.split("@")[0].rsplit(":", 1)[0]:
                errs.append(f"{c.path}: 이미지 저장소를 바꿀 수 없습니다 ({c.before.split('@')[0]} → {c.after.split('@')[0]}). 태그·digest 만 바꾸세요.")
            elif own_image and c.after.startswith(own_image) and "@sha256:" not in c.after:
                errs.append(f"{c.path}: 자체 이미지는 digest(@sha256:…)로 고정해야 합니다.")
        if re.search(r"\.resources\.(limits|requests)\.(cpu|memory)$", c.path):
            b, a = quantity(c.before), quantity(c.after)
            if c.after is not None and a is None:
                errs.append(f"{c.path}: '{c.after}' 는 쿠버네티스 수량 형식이 아닙니다 (예: 512Mi, 250m).")
            elif b and a and a > b * MAX_RESOURCE_FACTOR:
                errs.append(f"{c.path}: {c.before} → {c.after} 는 {MAX_RESOURCE_FACTOR:g}배를 넘습니다. 더 작게 올리세요.")
            elif b and a and a < b * MIN_RESOURCE_FACTOR:
                errs.append(f"{c.path}: {c.before} → {c.after} 는 절반 밑으로 줄입니다. 줄이는 폭을 작게 하세요.")
    reps = (after.get("spec") or {}).get("replicas")
    cap = ((before.get("metadata") or {}).get("annotations") or {}).get("kube-chatops.io/max-replicas")
    if any(c.path == "spec.replicas" for c in changes) and before.get("kind") in _WORKLOADS:
        if not (cap and str(cap).isdigit()):
            errs.append("spec.replicas 는 상한 어노테이션(kube-chatops.io/max-replicas)이 있는 워크로드만 바꿀 수 있습니다. 그대로 두세요.")
        elif isinstance(reps, int) and reps > int(cap):
            errs.append(f"spec.replicas {reps} 는 이 워크로드의 상한(kube-chatops.io/max-replicas={cap})보다 큽니다.")
    return errs


def _template(doc: dict[str, Any]) -> dict[str, Any] | None:
    return ((doc.get("spec") or {}).get("template")) if doc.get("kind") in _WORKLOADS else None


def impact(before: dict[str, Any], after: dict[str, Any], changes: list[Change]) -> list[str]:
    kind, ns, name = ident(after)
    out: list[str] = []
    if kind in _WORKLOADS:
        tmpl_changed = any(c.path.startswith("spec.template") for c in changes)
        reps_a = (after.get("spec") or {}).get("replicas", 1)
        reps_b = (before.get("spec") or {}).get("replicas", 1)
        if tmpl_changed:
            strat = ((after.get("spec") or {}).get("strategy") or {}).get("type", "RollingUpdate")
            if strat == "Recreate":
                how = "모두 내렸다가 다시 띄움 (그동안 서비스 중단)"
            elif reps_a == 1:
                how = "복제가 1개라 다시 뜨는 동안 멈출 수 있음"
            else:
                how = "하나씩 바꿔 띄움 (서비스 유지)"
            out.append(f"{kind} {ns}/{name} 의 파드 {reps_a}개가 다시 뜸 · {how}")
        if reps_a != reps_b:
            out.append(f"파드 수 {reps_b} → {reps_a} (재시작 없음)" if not tmpl_changed else f"파드 수 {reps_b} → {reps_a}")
        for c in changes:
            m = re.search(r"\.resources\.(limits|requests)\.memory$", c.path)
            if m and m.group(1) == "requests":
                out.append(f"노드 메모리 예약이 바뀜 ({_short(c.before)} → {_short(c.after)} × {reps_a}) · 노드 여유가 모자라면 파드가 뜨지 못함")
        if not out:
            out.append(f"{kind} {ns}/{name} 의 설정만 바뀜 (파드 재시작 없음)")
    elif kind in ("ConfigMap", "Secret"):
        out.append(f"{kind} {ns}/{name} 를 쓰는 파드는 다시 떠야 반영됨 (환경 변수로 쓰면 재시작 필요)")
    elif kind == "Service":
        out.append(f"Service {ns}/{name} 로 들어오는 연결이 바뀜")
    else:
        out.append(f"{kind} {ns}/{name} 가 바뀜")
    return out


def check(original: str, proposed: str, *, own_image: str = "") -> Result:
    """원본 파일과 고친 파일을 비교해 검사한다. 통과하면 ok, 아니면 errors 에 고칠 곳."""
    r = Result(ok=False)
    if len(proposed.encode()) > MAX_BYTES:
        r.errors.append(f"파일이 {MAX_BYTES // 1024}KB 를 넘습니다.")
        return r
    try:
        a_docs, b_docs = parse(original), parse(proposed)
    except (yaml.YAMLError, TypeError) as e:
        r.errors.append(f"YAML 을 읽을 수 없습니다: {str(e).splitlines()[0]}")
        return r
    if [ident(d) for d in a_docs] != [ident(d) for d in b_docs]:
        r.errors.append("문서의 수·순서·kind·이름·네임스페이스는 원본과 같아야 합니다 "
                        f"(원본 {[ '/'.join(i) for i in map(ident, a_docs)]}, 수정안 {['/'.join(i) for i in map(ident, b_docs)]}).")
        return r
    for a, b in zip(a_docs, b_docs, strict=True):
        ch = field_diff(a, b)
        if not ch:
            continue
        r.changes += ch
        r.errors += safety(a, b, ch, own_image)
        r.impact += impact(a, b, ch)
        k, ns, name = ident(b)
        r.targets.append({"kind": k, "namespace": ns, "name": name})
    if not r.changes:
        r.errors.append("원본과 달라진 곳이 없습니다. 원인을 고치는 변경을 넣으세요.")
    r.diff = "".join(difflib.unified_diff(original.splitlines(keepends=True), proposed.splitlines(keepends=True), "before", "after", n=2))
    r.ok = not r.errors
    return r


def _rid(doc: dict[str, Any]) -> str:
    k, ns, n = ident(doc)
    return f"{k} {ns}/{n}" if ns else f"{k} {n}"


def check_rendered(before: list[dict[str, Any]], after: list[dict[str, Any]], *, own_image: str = "") -> Result:
    """Argo CD 가 지금 커밋과 수정안 커밋으로 렌더한 리소스를 비교한다 (Application 하나의 manifests).

    고친 파일이 values 든 매니페스트든 Application 이든, 실제로 바뀌는 리소스만 본다.
    리소스가 생기거나 없어지면, 허용 종류 밖이 바뀌면, 바뀐 리소스가 너무 많으면 실패.
    """
    r = Result(ok=False)
    bm = {_rid(d): d for d in before}
    am = {_rid(d): d for d in after}
    added, removed = sorted(set(am) - set(bm)), sorted(set(bm) - set(am))
    if added or removed:
        r.errors.append("수정안이 리소스를 만들거나 없앱니다 (" + ", ".join([f"+{x}" for x in added] + [f"-{x}" for x in removed])
                        + "). 있는 리소스의 값만 바꾸세요.")
    changed = [k for k in bm if k in am and bm[k] != am[k]]
    if len(changed) > MAX_CHANGED_RESOURCES:
        r.errors.append(f"바뀌는 리소스가 {len(changed)}개입니다 ({MAX_CHANGED_RESOURCES}개까지). 원인에 해당하는 값만 바꾸세요.")
    for k in changed:
        a, b = bm[k], am[k]
        if a.get("kind") not in RENDER_KINDS:
            r.errors.append(f"{k} 가 바뀝니다. 이 종류는 수정안으로 바꿀 수 없습니다 (워크로드, ConfigMap, HPA, Application 의 동기화 방식만).")
            continue
        ch = field_diff(a, b)
        r.changes += [Change(f"{k} · {c.path}", c.before, c.after) for c in ch]
        r.errors += [f"{k} · {e}" for e in safety(a, b, ch, own_image)]
        r.impact += impact(a, b, ch)
        kind, ns, name = ident(b)
        r.targets.append({"kind": kind, "namespace": ns, "name": name})
    if not changed and not (added or removed):
        r.errors.append("렌더 결과가 그대로입니다. 고친 값이 이 앱의 리소스에 닿지 않습니다 (values 칸 이름을 확인하세요).")
    r.ok = not r.errors
    return r
