"""Tetragon 기록(Loki 의 JSON 한 줄) → 분석에 쓰는 납작한 이벤트.

기록은 공격자가 쓴 글이다: 실행 파일 경로와 인자가 그대로 들어온다. 여기서는 모양만 고르고(길이 자르기),
값을 정책에 넣을 때의 검사는 risk.py 가 한다.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

GUARD_LABEL = "kube-chatops.io/runtime-guard"
PURPOSE_LABEL = "kube-chatops/purpose"
QUARANTINE_LABEL = "security.kube-chatops/quarantine"
SELECTOR = '{namespace="kube-system", container="export-stdout"}'
# Deployment 파드: <이름>-<ReplicaSet 해시>-<5자>, Job 파드·StatefulSet: <이름>-<5자|번호>
_POD_SUFFIX = re.compile(r"^(?P<w>.+?)(?:-[a-f0-9]{6,10})?-(?:[a-z0-9]{5}|\d+)$")
_RUNC = re.compile(r"^/proc/self/fd/\d+$|/runc$")
BLOCK_ACTIONS = {"SIGKILL", "OVERRIDE"}


@dataclass(frozen=True)
class Event:
    time: str  # RFC3339 (UTC)
    kind: str  # exec | kprobe
    namespace: str
    workload: str
    pod: str
    binary: str
    args: str
    parent: str
    exec_id: str
    parent_exec_id: str
    policy: str = ""
    action: str = ""  # SIGKILL | OVERRIDE | POST | ""
    hook: str = ""
    target: str = ""  # kprobe 가 본 대상: 실행하려던 파일, 지우려던 경로
    guard: str = ""  # 보호 라벨 값: enforce | audit | ""
    purpose: str = ""  # security-test 면 일부러 공격받는 워크로드
    quarantined: bool = False
    labels_known: bool = field(default=True, compare=False)
    ints: tuple[int, ...] = field(default=(), compare=False)  # kprobe 의 정수 인자 (sys_kill: 받는 pid, 시그널)
    cpid: int = field(default=0, compare=False)  # 컨테이너 안의 PID (1 이면 컨테이너 시작 프로세스)

    @property
    def at(self) -> datetime:
        return datetime.fromisoformat(_iso(self.time))

    @property
    def day(self) -> str:
        return self.time[:10]

    @property
    def blocked(self) -> bool:
        return self.action in BLOCK_ACTIONS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _iso(t: str) -> str:
    """나노초까지 오는 시각을 파이썬이 읽는 마이크로초로 자른다."""
    head, _, frac = t.rstrip("Z").partition(".")
    return f"{head}.{(frac + '000000')[:6]}+00:00"


def basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def workload_of(pod: dict[str, Any]) -> str:
    """워크로드 이름. 격리된 파드는 소유 관계가 끊겨 파드 이름이 그대로 온다 → 해시 꼬리를 뗀다."""
    name, workload, kind = pod.get("name") or "", pod.get("workload") or "", pod.get("workload_kind") or ""
    if workload and kind != "Pod" and workload != name:
        return workload
    m = _POD_SUFFIX.match(name)
    return m.group("w") if m else (workload or name)


def _target(ev: dict[str, Any]) -> str:
    """kprobe 인자에서 대상 경로. 지우기는 인자 1(지워지는 것), 실행은 인자 0."""
    found = []
    for a in ev.get("args") or []:
        v = (a.get("path_arg") or {}).get("path") or (a.get("file_arg") or {}).get("path") or (a.get("linux_binprm_arg") or {}).get("path") or a.get("string_arg")
        if isinstance(v, str) and v:
            found.append(v)
    if not found:
        return ""
    return found[-1] if (ev.get("function_name") or "").startswith(("security_path_unlink", "security_path_rmdir")) else found[0]


def parse_line(line: str) -> Event | None:
    """기록 한 줄. 파드 밖(노드) 프로세스, 런타임 내부 실행, 모르는 종류는 None."""
    try:
        doc = json.loads(line)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    if isinstance(doc.get("process_exec"), dict):
        kind, ev = "exec", doc["process_exec"]
    elif isinstance(doc.get("process_kprobe"), dict):
        kind, ev = "kprobe", doc["process_kprobe"]
    else:
        return None
    proc, parent = ev.get("process") or {}, ev.get("parent") or {}
    pod = proc.get("pod") or {}
    if not pod.get("namespace") or not pod.get("name"):
        return None
    binary = str(proc.get("binary") or "")
    if kind == "exec" and _RUNC.search(binary):
        return None
    labels = pod.get("pod_labels") or {}
    return Event(
        time=str(doc.get("time") or proc.get("start_time") or ""),
        kind=kind,
        namespace=str(pod["namespace"]),
        workload=workload_of(pod),
        pod=str(pod["name"]),
        binary=binary[:200],
        args=str(proc.get("arguments") or "")[:300],
        parent=str(parent.get("binary") or "")[:200],
        exec_id=str(proc.get("exec_id") or ""),
        parent_exec_id=str(proc.get("parent_exec_id") or ""),
        policy=str(ev.get("policy_name") or "") if kind == "kprobe" else "",
        action=str(ev.get("action") or "").removeprefix("KPROBE_ACTION_") if kind == "kprobe" else "",
        hook=str(ev.get("function_name") or "") if kind == "kprobe" else "",
        target=_target(ev)[:200] if kind == "kprobe" else "",
        guard=str(labels.get(GUARD_LABEL) or ""),
        purpose=str(labels.get(PURPOSE_LABEL) or ""),
        quarantined=labels.get(QUARANTINE_LABEL) == "true",
        ints=_ints(ev) if kind == "kprobe" else (),
        cpid=_int((pod.get("container") or {}).get("pid")),
    )


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _ints(ev: dict[str, Any]) -> tuple[int, ...]:
    out = []
    for a in ev.get("args") or []:
        v = a.get("int_arg")
        if isinstance(v, int) and not isinstance(v, bool):
            out.append(v)
    return tuple(out)


def parse_lines(lines: Iterator[str]) -> list[Event]:
    seen: set[tuple] = set()
    out: list[Event] = []
    for line in lines:
        e = parse_line(line)
        if e is None or not e.time:
            continue
        key = (e.time, e.kind, e.exec_id, e.policy, e.hook, e.target)
        if key in seen:  # 시간 창이 겹치거나 Loki 가 같은 줄을 두 번 줄 때
            continue
        seen.add(key)
        out.append(e)
    out.sort(key=lambda e: e.time)
    return out


def fetch_lines(loki_url: str, start: datetime, end: datetime, *, chunk: timedelta = timedelta(hours=6), limit: int = 5000) -> Iterator[str]:
    """Loki 에서 기록을 시간 창으로 나눠 읽는다 (한 번에 limit 줄). 창이 가득 차면 반으로 나눠 다시 읽는다. 읽기만 한다."""
    import httpx

    def read(client: httpx.Client, a: datetime, b: datetime) -> Iterator[str]:
        r = client.get(f"{loki_url.rstrip('/')}/loki/api/v1/query_range",
                       params={"query": SELECTOR, "start": int(a.timestamp() * 1e9), "end": int(b.timestamp() * 1e9), "limit": limit, "direction": "forward"})
        r.raise_for_status()
        rows = [line for stream in r.json()["data"]["result"] for _, line in stream["values"]]
        if len(rows) >= limit and b - a > timedelta(minutes=1):
            mid = a + (b - a) / 2
            yield from read(client, a, mid)
            yield from read(client, mid, b)
            return
        yield from rows

    with httpx.Client(timeout=60) as client:
        at = start
        while at < end:
            nxt = min(at + chunk, end)
            yield from read(client, at, nxt)
            at = nxt


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
