"""기록 → 공격 세션 → 워크로드별 평소 행동 → 정책 제안.

데이터가 작다 (7일에 1만 건, 실행 기록은 수백 건). 그래서 무거운 모델이 아니라 빈도 기준선 + 위험 분류 + 과거 기록에 걸어 보기다.
모든 제안에는 근거(언제, 어느 파드, 무엇을)와 "지난 기록에 적용했으면 정상 실행이 몇 번 걸렸나" 가 붙는다.

용어
- 공격 세션: 차단(SIGKILL·OVERRIDE) 기록이 있는 파드의 그 앞뒤 WINDOW 분, 그리고 격리한 파드의 격리 시각 앞 QUARANTINE_BEFORE 분 안의
  같은 프로세스 줄기 (밖에서 들어온 셸·웹 서버가 띄운 셸과 그 자식들).
  차단 기록은 사람이 이미 "이건 공격" 이라고 정한 정책에 걸린 것이라 가장 믿을 만한 표지다.
  격리는 감사 기록에서 읽는다 (자동 격리, 사람이 누른 격리 버튼). 처음 보는 공격은 막힌 실행이 없어도 사람이 격리하면 여기로 들어온다.
  감사 기록이 없는 격리(기록을 남기기 전의 격리)는 실행 기록의 격리 라벨이 처음 보인 시각으로 대신한다.
- 공격 쪽 기록: 세션 안이거나, 일부러 공격받는 워크로드(kube-chatops/purpose=security-test)의 것. 나머지가 "평소".
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from . import baseline, risk
from .events import Event, Quarantine, basename
from .judge import entry_of

WINDOW = timedelta(minutes=10)
QUARANTINE_BEFORE = timedelta(minutes=60)  # 격리 시각 앞 이만큼을 그 격리의 공격 세션으로 본다
MIN_DAYS = 3  # 워크로드를 이보다 적게 봤으면 차단을 제안하지 않는다 (자료 부족)
TOOLS_AUDIT = "runtime-guard-tools-audit"
DELETE_AUDIT = "runtime-guard-delete-audit"
PROTECTED_ROOTS = ("/etc/", "/usr/", "/app/", "/var/www/", "/opt/", "/boot/")
# 지금 손으로 넣어 둔 차단 목록 (homelab runtime-guard.yaml, demo privesc-block). 이미 막는 것은 다시 제안하지 않는다.
KNOWN_EXEC_DENY = frozenset({"curl", "wget", "nc", "ncat", "netcat", "socat", "nmap", "ssh", "scp", "sftp", "telnet", "ftp",
                             "apt", "apt-get", "dpkg", "apk", "pip", "pip3", "npm", "yum", "dnf",
                             "su", "sudo", "pkexec", "doas", "nsenter", "unshare", "capsh", "setcap", "chroot"})
_EXEC_HOOKS = ("security_bprm_creds_for_exec", "sys_execve", "__x64_sys_execve", "__arm64_sys_execve")
EVIDENCE = 5
MIN_DELETE_DAYS = 2  # 지우기 기록 정책을 본 날 수 (넣은 날 + 하루). 그 전의 0건은 "평소에 안 지운다" 의 근거가 못 된다


@dataclass(frozen=True)
class Decided:
    """이미 사람이 정한 것 (MLflow 태그에서 읽는다). 다시 제안하지 않는다."""
    ids: frozenset[str] = frozenset()  # 제안 id (무시했거나 PR 을 올린 것)
    exec_values: frozenset[str] = frozenset()  # exec-deny 로 이미 다룬 실행 파일
    path_values: frozenset[str] = frozenset()
    allow_workloads: frozenset[str] = frozenset()  # exec-allow 로 이미 다룬 워크로드 (목록이 늘어 id 가 바뀌어도 다시 내지 않는다)


class Sessions:
    def __init__(self, events: Iterable[Event], window: timedelta = WINDOW, quarantines: Iterable[Quarantine] = (),
                 before: timedelta = QUARANTINE_BEFORE) -> None:
        events = sorted(events, key=lambda e: e.time)
        spans: dict[str, list[list[datetime]]] = defaultdict(list)
        self.block_count = 0
        for e in events:
            if e.kind == "kprobe" and e.blocked:
                self.block_count += 1
                t = e.at
                rows = spans[e.pod]
                if rows and t - window <= rows[-1][1]:  # 시간순이라 앞 구간과 이어지면 늘린다
                    rows[-1][1] = t + window
                else:
                    rows.append([t - window, t + window])
        self.spans = dict(spans)
        # 격리: 파드마다 처음 한 건. 감사 기록에 없는 격리 파드는 격리 라벨이 붙은 첫 기록 시각으로
        first: dict[tuple[str, str], Quarantine] = {}
        for q in sorted(quarantines, key=lambda q: q.at):
            first.setdefault((q.namespace, q.pod), q)
        for e in events:
            if e.quarantined and (e.namespace, e.pod) not in first:
                first[(e.namespace, e.pod)] = Quarantine(time=e.time, namespace=e.namespace, pod=e.pod, kind="label")
        by_pod: dict[tuple[str, str], list[Event]] = defaultdict(list)
        for e in events:
            if (e.namespace, e.pod) in first:
                by_pod[(e.namespace, e.pod)].append(e)
        self.cases: list[Quarantine] = []
        self.case_of: dict[Event, int] = {}
        for key, q in sorted(first.items(), key=lambda kv: kv[1].at):
            t = q.at
            rows = [e for e in by_pod.get(key, ()) if t - before <= e.at <= t]
            lineage: set[str] = set()
            for e in rows:
                if e.kind == "exec" and e.exec_id and (entry_of(e) or e.parent_exec_id in lineage):
                    lineage.add(e.exec_id)
            # 줄기의 시작(셸)을 못 봤으면(기록 누락) 그 60분 전체를 쓴다. 사람이 공격이라고 정한 파드라 놓치는 쪽보다 낫다
            picked = [e for e in rows if e.exec_id in lineage] if lineage else rows
            self.cases.append(q)
            for e in picked:
                self.case_of.setdefault(e, len(self.cases) - 1)

    def __contains__(self, e: Event) -> bool:
        return e in self.case_of or self._span(e) is not None

    def _span(self, e: Event) -> int | None:
        t = e.at
        for i, (a, b) in enumerate(self.spans.get(e.pod, ())):
            if a <= t <= b:
                return i
        return None

    def sources(self, rows: Iterable[Event]) -> dict[str, Any]:
        """근거 기록이 어느 사례에서 왔나: 격리 (누가, 언제, 어느 파드)와 커널 차단 세션 수. 카드의 "사례 출처" 줄."""
        cases: set[int] = set()
        blocked: set[tuple[str, int]] = set()
        for e in rows:
            if e in self.case_of:
                cases.add(self.case_of[e])
            elif (i := self._span(e)) is not None:
                blocked.add((e.pod, i))
        return {"quarantines": [self.cases[i].to_dict() for i in sorted(cases)], "blocked_sessions": len(blocked)}

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.spans.values()) + len(self.cases)


def _example(e: Event) -> dict[str, str]:
    return {"time": e.time[:19] + "Z", "namespace": e.namespace, "pod": e.pod, "process": f"{e.binary} {e.args}".strip()[:160],
            "parent": e.parent, "target": e.target, "policy": e.policy, "action": e.action}


def _evidence(rows: Iterable[Event]) -> list[dict[str, str]]:
    """근거로 보일 예. 실제 워크로드에서 일어난 것을 시험용 파드보다 앞에, 최근 것부터. 같은 실행(실행 기록 + 정책 기록)은 한 번만."""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for e in sorted(rows, key=lambda e: (e.purpose == "security-test", _neg(e.time))):
        key = (e.pod, f"{e.binary} {e.args}")
        if key in seen:
            continue
        seen.add(key)
        out.append(_example(e))
        if len(out) >= EVIDENCE:
            break
    return out


def _neg(t: str) -> tuple[int, ...]:
    """시각 문자열을 내림차순으로 정렬하기 위한 열쇠."""
    return tuple(-ord(c) for c in t)


def _root(path: str) -> str | None:
    for r in PROTECTED_ROOTS:
        if path == r.rstrip("/") or path.startswith(r):
            return r
    return None


def _rm_roots(e: Event) -> set[str]:
    """`rm -rf / --no-preserve-root`, `rm -rf /app /etc` 같은 실행이 노린 보호 경로."""
    out: set[str] = set()
    for word in e.args.split():
        if word in ("/", "/*"):
            return set(PROTECTED_ROOTS)
        r = _root(word.rstrip("*"))
        if r:
            out.add(r)
    return out


def analyze(events: list[Event], *, quarantines: Iterable[Quarantine] = (), decided: Decided = Decided(), now: datetime | None = None,
            min_days: int = MIN_DAYS) -> dict[str, Any]:
    events = sorted(events, key=lambda e: e.time)
    sessions = Sessions(events, quarantines=quarantines)

    def attack(e: Event) -> bool:
        return e.purpose == "security-test" or e in sessions

    # ── 워크로드별 평소 행동 ──
    days: dict[tuple[str, str], set[str]] = defaultdict(set)
    guard: dict[tuple[str, str], str] = {}
    purpose: dict[tuple[str, str], str] = {}
    usual: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))  # 평소 실행 파일 → 본 날
    for e in events:
        key = (e.namespace, e.workload)
        days[key].add(e.day)
        if not e.quarantined:  # 격리된 파드는 라벨이 전부 떼어져 있다
            if e.guard or key not in guard:
                guard[key] = e.guard
            if e.purpose:
                purpose[key] = e.purpose
        if e.kind == "exec" and not attack(e):
            usual[key][basename(e.binary)].add(e.day)
    all_days = sorted({e.day for e in events})
    enforce_workloads = {k for k, g in guard.items() if g == "enforce"}
    at_now = now or datetime.now(timezone.utc)
    # 평소 실행 목록이 허용 목록의 근거가 될 만큼 모였나 (보호 라벨 워크로드, 시험 앱 제외). 실행 허용 목록 제안이 이것을 쓴다
    labeled = {k for k, g in guard.items() if g and purpose.get(k) != "security-test"}
    baselines = baseline.readiness(events, attack=attack, workloads=labeled, now=at_now)
    changed = baseline.image_changes(events)

    def just_deployed(key: tuple[str, str]) -> datetime | None:
        at = changed.get(key)
        return at if at is not None and at_now - at < timedelta(days=baseline.SETTLE_DAYS) else None

    proposals: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    watch: list[dict[str, Any]] = []

    def add(template: str, values: list[str], **body: Any) -> None:
        reason = risk.validate(template, values)
        pid = risk.proposal_id(template, values)
        if reason:
            skipped.append({"template": template, "values": values, "reason": reason})
        elif pid in decided.ids:
            skipped.append({"template": template, "values": values, "reason": "이미 정한 제안 (무시했거나 PR 을 올림)", "id": pid})
        else:
            proposals.append({"id": pid, "template": template, "values": values, **body})

    # ── 1) 라벨 audit → enforce ──
    audit_hits: dict[tuple[str, str], list[Event]] = defaultdict(list)
    for e in events:
        if e.kind == "kprobe" and e.policy == TOOLS_AUDIT:
            audit_hits[(e.namespace, e.workload)].append(e)
    for key in sorted(k for k, g in guard.items() if g == "audit"):
        ns, wl = key
        name = f"{ns}/{wl}"
        if purpose.get(key) == "security-test":
            skipped.append({"template": "label-enforce", "values": [name], "reason": "일부러 공격받는 워크로드 (security-test): 재현 도구가 죽으므로 올리지 않는다"})
            continue
        seen = len(days[key])
        normal = [e for e in audit_hits.get(key, []) if not attack(e)]
        if seen < min_days:
            skipped.append({"template": "label-enforce", "values": [name], "reason": f"자료 부족: {seen}일 봄 (최소 {min_days}일)"})
        elif (at := just_deployed(key)) is not None:
            skipped.append({"template": "label-enforce", "values": [name],
                            "reason": f"배포 직후: 이미지가 {at:%m-%d %H:%M} 에 바뀌었다. 새 버전이 도구를 쓰는지 {baseline.SETTLE_DAYS}일 본다"})
        elif normal:
            tools = sorted({basename(e.target) for e in normal})
            skipped.append({"template": "label-enforce", "values": [name], "reason": f"평소에 쓰는 도구가 있다: {', '.join(tools)} ({len(normal)}번). 올리면 그 실행이 죽는다",
                            "examples": [_example(e) for e in normal[:EVIDENCE]]})
        else:
            attacked = [e for e in audit_hits.get(key, []) if attack(e)]
            add("label-enforce", [name], category="label", score=1.0 if attacked else 0.6,
                title=f"{name} 을 차단 대상으로 (audit → enforce)",
                summary=f"{seen}일 동안 평소 실행에서 내려받기·정찰 도구와 패키지 관리자를 쓴 적이 없습니다." + (f" 공격 중에는 {len(attacked)}번 쓰였습니다." if attacked else ""),
                simulation={"days": seen, "attack_hits": len(attacked), "normal_hits": 0},
                evidence=_evidence(attacked), cases=sessions.sources(attacked))

    # ── 2) 공격 세션에서 지나간 실행 → exec-deny ──
    blocked_exec = {e.exec_id for e in events if e.kind == "kprobe" and e.blocked}
    blocked_names = {basename(e.target) for e in events if e.kind == "kprobe" and e.blocked and e.hook.endswith(_EXEC_HOOKS)}
    passed: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        if e.kind == "exec" and e in sessions and e.exec_id not in blocked_exec:
            passed[basename(e.binary)].append(e)
    by_cat: dict[str, list[tuple[str, list[Event], int]]] = defaultdict(list)
    for name, rows in sorted(passed.items()):
        cat, weight = risk.classify(name)
        if name in risk.BY_PATH or name in KNOWN_EXEC_DENY or name in blocked_names or name in decided.exec_values:
            continue
        normal = [e for e in events if e.kind == "exec" and basename(e.binary) == name and (e.namespace, e.workload) in enforce_workloads and not attack(e)]
        home = {(e.namespace, e.workload) for e in rows}
        rare = not any(name in usual[k] for k in home)  # 그 워크로드의 평소 실행에 없던 것
        if weight < risk.PROPOSE_WEIGHT or not risk.exec_value_ok(name):
            if rare and name not in risk.FORBIDDEN_EXEC:
                watch.append({"binary": name, "category": cat, "count": len(rows), "note": "공격 중에만 보인 실행 (차단 제안 기준 아래)", "examples": [_example(e) for e in rows[:2]]})
            continue
        if normal:
            where = sorted({f"{e.namespace}/{e.workload}" for e in normal})
            skipped.append({"template": "exec-deny", "values": [name], "reason": f"차단 대상 워크로드가 평소에 쓴다: {', '.join(where)} ({len(normal)}번)",
                            "examples": [_example(e) for e in normal[:EVIDENCE]]})
            continue
        by_cat[cat].append((name, rows, len(rows)))
    for cat, items in sorted(by_cat.items()):
        values = sorted(n for n, _, _ in items)
        rows = [e for _, r, _ in items for e in r]
        add("exec-deny", values, category=cat, score=risk.CATEGORY.get(values[0], ("", 0.7))[1],
            title=f"{risk.CATEGORY_KO.get(cat, cat)} 실행 차단: {', '.join(values)}",
            summary=f"공격 중에 {len(rows)}번 실행됐고 막히지 않았습니다. 차단 대상 워크로드의 평소 실행에는 없습니다.",
            simulation={"days": len(all_days), "attack_hits": len(rows), "normal_hits": 0, "workloads": len(enforce_workloads)},
            evidence=_evidence(rows), cases=sessions.sources(rows))

    # ── 3) 시스템·앱 경로 지우기 → path-delete-deny ──
    deletes = [e for e in events if e.kind == "kprobe" and e.policy == DELETE_AUDIT]
    rm_execs = [e for e in events if e.kind == "exec" and basename(e.binary) in risk.BY_PATH and attack(e) and _rm_roots(e)]
    normal_by_root: dict[str, list[Event]] = defaultdict(list)
    attack_rows: list[Event] = list(rm_execs)
    for e in deletes:
        r = _root(e.target)
        if r is None:
            continue
        if attack(e):
            attack_rows.append(e)
        elif (e.namespace, e.workload) in enforce_workloads:
            normal_by_root[r].append(e)
    guard_days = sorted({e.day for e in events if e.policy.startswith("runtime-guard-")})
    watched = len(guard_days)  # 지우기 기록 정책이 켜진 뒤 본 날 수 (그 전의 0건은 "없었다" 가 아니다)
    values = [r for r in PROTECTED_ROOTS if r not in normal_by_root and r not in decided.path_values]
    for r, rows in sorted(normal_by_root.items()):
        skipped.append({"template": "path-delete-deny", "values": [r], "reason": f"차단 대상 워크로드가 평소에 지운다 ({len(rows)}번)", "examples": [_example(e) for e in rows[:EVIDENCE]]})
    if attack_rows and values:
        if watched < MIN_DELETE_DAYS or not enforce_workloads:
            skipped.append({"template": "path-delete-deny", "values": values,
                            "reason": f"지우기 기록을 {watched}일째 보는 중 (최소 {MIN_DELETE_DAYS}일). 평소 지우기가 0건인지 아직 알 수 없다" if enforce_workloads else "차단 대상(enforce) 워크로드가 없다"})
        else:
            add("path-delete-deny", values, category="destructive", score=0.9,
                title="시스템·앱 경로 지우기 차단",
                summary=f"공격 중에 시스템 경로를 지우려는 실행이 {len(attack_rows)}번 있었습니다. 기록을 본 {watched}일 동안 차단 대상 워크로드의 평소 지우기는 0번입니다.",
                simulation={"days": watched, "attack_hits": len(attack_rows), "normal_hits": 0, "workloads": len(enforce_workloads)},
                evidence=_evidence(attack_rows), cases=sessions.sources(attack_rows))

    # ── 4) 평소 실행 목록이 모인 워크로드 → exec-allow (목록 밖 실행을 기록만) ──
    for key, b in sorted(baselines.items()):
        name = b["workload"]
        if not b["ready"]:
            continue  # 까닭은 baselines 에 있다
        if name in decided.allow_workloads:
            skipped.append({"template": "exec-allow", "values": [name], "reason": "이미 정한 워크로드 (무시했거나 PR 을 올림)"})
            continue
        if not b["selector"]:
            skipped.append({"template": "exec-allow", "values": [name],
                            "reason": f"워크로드를 고를 라벨이 없거나 여럿이다 ({' 나 '.join(risk.APP_LABELS)} 하나가 있어야 정책이 이 워크로드만 고른다)"})
            continue
        paths = [p for p in b["paths"] if risk.allow_path_ok(p)]
        if len(paths) != len(b["paths"]) or not paths or len(paths) > risk.MAX_ALLOW_PATHS:
            skipped.append({"template": "exec-allow", "values": [name],
                            "reason": f"평소 실행 경로 {len(b['paths'])}개 가운데 정책에 넣을 수 없는 것이 있거나 {risk.MAX_ALLOW_PATHS}개를 넘는다"})
            continue
        allowed = set(paths)
        outside = [e for e in events if (e.namespace, e.workload) == key and e.kind == "exec" and attack(e) and e.cpid != 1 and e.binary not in allowed]
        add("exec-allow", [name, b["selector"], *paths], category="allowlist", score=0.5 + (0.3 if outside else 0.0),
            title=f"{name} 의 평소 실행 목록 ({len(paths)}개) 밖 실행을 기록",
            summary=f"학습 {b['train_days']}일로 만든 평소 실행 목록이 최근 {b['holdout_days']}일의 실행을 모두 덮습니다. "
                    f"목록 밖의 실행을 기록합니다 (막지 않음)." + (f" 지난 공격 중 목록 밖 실행은 {len(outside)}번이었습니다." if outside else ""),
            simulation={"days": b["train_days"] + b["holdout_days"], "attack_hits": len(outside), "normal_hits": 0},
            baseline={"train_days": b["train_days"], "holdout_days": b["holdout_days"], "paths": len(paths)},
            evidence=_evidence(outside), cases=sessions.sources(outside))

    # ── 지켜볼 것: 보호 라벨이 없는 워크로드에서 드물게 걸린 감시 기록 ──
    unlabeled: dict[tuple[str, str], list[Event]] = defaultdict(list)
    for e in events:
        key = (e.namespace, e.workload)
        if e.kind == "kprobe" and not e.blocked and not guard.get(key) and not e.quarantined:
            unlabeled[key].append(e)
    for (ns, wl), rows in sorted(unlabeled.items(), key=lambda kv: len(kv[1])):
        seen_days = len({e.day for e in rows})
        if all_days and seen_days / len(all_days) >= 0.5:  # 절반 넘는 날에 보이면 그 워크로드의 평소 행동 (예: longhorn 의 nsenter)
            continue
        watch.append({"workload": f"{ns}/{wl}", "count": len(rows), "days": seen_days, "policies": sorted({e.policy for e in rows}),
                      "note": "보호 라벨이 없는 워크로드에서 드물게 걸림. audit 라벨을 붙이면 실행 기록이 쌓인다", "examples": [_example(e) for e in rows[-2:]]})

    proposals.sort(key=lambda p: (-p["score"], p["id"]))
    return {
        "generated_at": (now or datetime.now(timezone.utc)).isoformat()[:19] + "Z",
        "stats": {"events": len(events), "exec": sum(e.kind == "exec" for e in events), "blocked": sessions.block_count, "sessions": sessions.count,
                  "quarantined_pods": len(sessions.cases),
                  "human_quarantines": sum(q.kind == "human" for q in sessions.cases), "days": len(all_days), "workloads": len(days),
                  "enforce": len(enforce_workloads), "audit": sum(g == "audit" for g in guard.values()),
                  "baseline_ready": sum(b["ready"] for b in baselines.values()), "baseline_workloads": len(baselines)},
        "proposals": proposals,
        "not_proposed": skipped,
        "watch": watch[:10],
        "baselines": list(baselines.values()),
    }
