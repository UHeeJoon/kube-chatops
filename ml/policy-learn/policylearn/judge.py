"""런타임 이상 판단: Tetragon 기록으로 파드 안 세션이 평소와 다르거나 위험한지 판단한다 (python -m policylearn judge).

규칙에 걸려 막힌 것만 알리던 것을 넓힌다. 1분마다 Loki 의 Tetragon 기록(보호 라벨 붙은 파드의 실행, kprobe)을 읽어
세션(밖에서 들어온 셸 = kubectl exec, 웹 서버가 띄운 셸 = 원격 실행)마다 점수를 매긴다.
- 신호: 다른 프로세스에 시그널(kill), 기록 지우기, 권한·시스템 변조, 시스템 경로 지우기, 비밀 읽기, 감싼 명령, 역방향 셸,
  도구·패키지, 둘러보기, 이 워크로드에서 처음 보는 실행 파일, 차단·기록 정책에 걸림.
- 0.5 이상 이상, 0.8 이상 심각. 지표 runtime_session_risk 로 내보내고 알림은 Prometheus 규칙이 보낸다. 막지 않는다.
  지표의 guard 레이블(파드의 보호 라벨 값)로 규칙이 알림 카드에 사람이 누르는 격리 버튼을 붙일지 정한다. 점수로 자동 격리하지 않는다.
- 같은 규칙을 KubeScope 터미널 판단(kube-scope internal/backend/judge)이 쓴다. 한쪽을 고치면 다른 쪽도.
설계: langGraph docs/runtime-anomaly-judgement-design.md 3-3 (P3).

기록은 공격자가 쓴 글이다: 명령 인자를 지표 레이블에 넣지 않는다 (신호 이름만). 자세한 것은 /sessions 와 로그에.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable

from .events import Event, basename, fetch_lines, parse_lines

ANOMALOUS, CRITICAL = 0.5, 0.8
SHELLS = {"sh", "bash", "dash", "ash", "zsh", "ksh", "busybox"}
# 웹 서버·언어 런타임: 이것이 셸을 띄우면 원격 실행으로 본다
WEB = {"python", "python3", "java", "jspawnhelper", "php", "php-fpm", "php-cgi", "apache2", "httpd", "nginx", "node", "uvicorn", "gunicorn", "ruby", "perl"}
_RUNC = re.compile(r"^/proc/self/fd/\d+$|/runc$|containerd-shim")


@dataclass(frozen=True)
class Signal:
    code: str
    score: float
    text: str
    match: str = ""


# 명령 이름 → 신호 (kube-scope internal/backend/judge 의 commandRules 와 같다)
_CMD: dict[str, tuple[str, float, str]] = {}


def _cmds(code: str, score: float, text: str, *names: str) -> None:
    for n in names:
        _CMD[n] = (code, score, text)


_cmds("signal", 0.5, "다른 프로세스에 시그널을 보냄 (kill)", "kill", "pkill", "killall", "skill")
_cmds("privesc", 0.5, "권한 상승·격리 우회 도구", "su", "sudo", "doas", "pkexec", "nsenter", "unshare", "chroot", "capsh", "setcap")
_cmds("tamper", 0.5, "소유자·속성 변경", "chown", "chattr", "chgrp")
_cmds("tool", 0.3, "내려받기·원격 접속·스캔 도구", "curl", "wget", "nc", "ncat", "netcat", "socat", "nmap", "ssh", "scp", "sftp", "telnet", "ftp", "tftp", "rsync")
_cmds("package", 0.3, "패키지 설치 도구", "apt", "apt-get", "apk", "yum", "dnf", "microdnf", "zypper", "pip", "pip3", "npm", "gem")
_cmds("debug", 0.3, "프로세스 들여다보기 도구", "gdb", "strace", "ltrace")
_cmds("discovery", 0.05, "둘러보기", "id", "whoami", "uname", "hostname", "ps", "ls", "find", "netstat", "ss", "ip", "ifconfig", "mount", "df", "lsof", "top", "w", "who", "last")

# 명령 글 전체에서 찾는 것 (lineRules 와 같다)
_LINE: list[tuple[str, float, str, re.Pattern[str]]] = [
    ("reverse-shell", 0.6, "역방향 셸 시도", re.compile(r"/dev/(tcp|udp)/|bash\s+-i\s*[>&]|mkfifo\s|\bnc\b[^|;]*\s-e\s|\bsocat\b[^|;]*exec:")),
    ("history", 0.5, "명령 기록 지우기", re.compile(r"\bhistory\s+-c\b|\bunset\s+HISTFILE\b|HISTFILE=/dev/null|HISTSIZE=0|>\s*~?/?[\w/.]*\.(bash|zsh|sh|ash)_history|\brm\b[^;|]*_history")),
    ("tamper", 0.5, "권한·시스템 변조 (setuid, 시스템 경로 쓰기)", re.compile(r"\bchmod\s+(-\w+\s+)*([ugoa]*\+[rwxX]*s|0?[2-7][0-7]{3}\b)|(>|\btee\s+(-a\s+)?)\s*/(etc|usr|bin|sbin|lib|boot)/")),
    ("delete", 0.5, "시스템 경로 지우기", re.compile(r"\brm\s+(-\w+\s+)*(/|/\*|/(etc|usr|bin|sbin|lib|lib64|var|app|opt|boot|root|home)(/\S*)?)(\s|$)")),
    ("secret", 0.4, "비밀 읽기 (토큰, 비밀번호 파일, 환경 변수)", re.compile(r"/var/run/secrets|/run/secrets|serviceaccount/token|/etc/shadow|/etc/gshadow|\.kube/config|id_(rsa|ed25519)|\.aws/credentials|(^|[;&|]\s*)(env|printenv)\s*($|[;&|])|\bcat\s+\S*\.env\b")),
    ("encoded", 0.4, "감싼 명령 실행 (base64 풀어 실행, eval)", re.compile(r"base64\s+(-d|--decode)\b[^;]*\|\s*(ba|da|z)?sh\b|\beval\s|\|\s*(ba|da|z)?sh\s*($|[;&|])|python3?\s+-c\s+\S*(exec|b64decode)")),
]
_SPLIT = re.compile(r"\|\||&&|[;|&\n]|\$\(|`")
_WRAPPERS = {"exec", "nohup", "time", "timeout", "command", "builtin", "nice", "xargs"}

# kprobe 정책 → 신호
_POLICY: list[tuple[re.Pattern[str], str, float, str]] = [
    (re.compile(r"signal-audit$"), "signal", 0.5, "다른 프로세스에 시그널을 보냄 (kill)"),
    (re.compile(r"delete-(audit|block)$"), "delete", 0.5, "시스템 경로 지우기"),
    (re.compile(r"privesc"), "privesc", 0.5, "권한 상승 시도"),
    (re.compile(r"memory-tamper"), "tamper", 0.5, "메모리·프로세스 들여다보기"),
    (re.compile(r"mount-audit$"), "tamper", 0.5, "mount·커널 모듈 시도"),
    (re.compile(r"dropper"), "dropper", 0.5, "올린 파일 실행"),
    (re.compile(r"webroot-tamper"), "tamper", 0.5, "웹 루트 쓰기"),
    (re.compile(r"(recon|pkg|tools)-(block|audit)$"), "tool", 0.3, "내려받기·정찰 도구, 패키지 설치"),
]
SIGNAL_NAMES = {1: "HUP", 2: "INT", 3: "QUIT", 9: "KILL", 15: "TERM", 19: "STOP"}


def command_signals(text: str) -> list[Signal]:
    """명령 글 한 줄의 신호 (kube-scope judge.Line 과 같은 규칙)."""
    out: list[Signal] = []
    seen: set[tuple[str, str]] = set()

    def add(code: str, score: float, txt: str, match: str) -> None:
        if (code, match) not in seen:
            seen.add((code, match))
            out.append(Signal(code, score, txt, match.strip()))

    for seg in _SPLIT.split(text):
        fields = seg.split()
        while fields:
            name = basename(fields[0])
            if "=" in name:
                fields = fields[1:]
                continue
            if name in _WRAPPERS or (name == "env" and len(fields) > 1):
                fields = fields[1:]
                while fields and fields[0].startswith("-"):
                    fields = fields[1:]
                while fields and re.fullmatch(r"[\d.smhd]+", fields[0]):
                    fields = fields[1:]
                continue
            if name in _CMD:
                code, score, txt = _CMD[name]
                add(code, score, txt, name)
            break
    for code, score, txt, rx in _LINE:
        m = rx.search(text)
        if m:
            add(code, score, txt, m.group(0))
    return out


def _shell_text(e: Event) -> str:
    """실행 이벤트의 명령 글: sh -c "..." 면 따옴표 안을, 아니면 실행 파일 이름과 인자를."""
    name = basename(e.binary)
    if name in SHELLS:
        m = re.match(r'^-c\s+"(.*)"$|^-c\s+(.*)$', e.args.strip(), re.S)
        if m:
            return (m.group(1) or m.group(2) or "").replace('\\"', '"')
        return ""  # 대화형 셸 자체
    return f"{name} {e.args}".strip()


def entry_of(e: Event) -> str:
    """세션 진입점: exec(밖에서 들어온 셸), rce(웹 서버가 띄운 셸), 아니면 ""."""
    if e.kind != "exec":
        return ""
    if _RUNC.search(e.parent):
        # 컨테이너 시작 프로세스(컨테이너 안 PID 1)도 런타임이 띄운다: 밖에서 들어온 셸이 아니다
        return "" if e.cpid == 1 else "exec"
    if basename(e.binary) in SHELLS and re.sub(r"[\d.]+$", "", basename(e.parent)) in WEB:
        return "rce"
    return ""


@dataclass
class Session:
    id: str
    namespace: str
    workload: str
    pod: str
    entry: str
    started: str
    last: str = ""
    purpose: str = ""
    guard: str = ""  # 세션 파드의 보호 라벨 값 (enforce | audit | ""). 알림 카드의 격리 버튼은 이 값이 있을 때만 붙는다
    signals: dict[str, Signal] = field(default_factory=dict)
    discovery: set[str] = field(default_factory=set)
    novel: set[str] = field(default_factory=set)
    commands: list[str] = field(default_factory=list)
    level: str = ""
    flagged_at: str = ""
    logged: int = 0  # 마지막으로 로그에 남길 때의 신호·명령 수 (pending_update 참고)

    def score(self, *, novelty: bool = True) -> float:
        total = min(0.05 * len(self.discovery), 0.2) + sum(s.score for s in self.signals.values())
        if self.entry == "rce":
            total += 0.6
        if novelty:
            total += min(0.2 * len(self.novel), 0.4)
        return round(min(total, 1.0), 2)

    def reasons(self) -> list[dict[str, Any]]:
        rows = [{"code": s.code, "score": s.score, "text": s.text, "match": s.match} for s in self.signals.values()]
        if self.entry == "rce":
            rows.append({"code": "rce", "score": 0.6, "text": "웹 서버가 셸을 띄움 (원격 실행)", "match": ""})
        if self.novel:
            rows.append({"code": "novel", "score": min(0.2 * len(self.novel), 0.4), "text": "이 워크로드에서 처음 보는 실행 파일", "match": ", ".join(sorted(self.novel))})
        if self.discovery:
            rows.append({"code": "discovery", "score": min(0.05 * len(self.discovery), 0.2), "text": "둘러보기", "match": ", ".join(sorted(self.discovery))})
        return sorted(rows, key=lambda r: -r["score"])

    def size(self) -> int:
        return len(self.signals) + len(self.novel) + len(self.discovery) + len(self.commands)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "namespace": self.namespace, "workload": self.workload, "pod": self.pod, "entry": self.entry, "started": self.started,
                "last": self.last, "score": self.score(), "level": self.level, "flaggedAt": self.flagged_at, "securityTest": self.purpose == "security-test",
                "guard": self.guard, "reasons": self.reasons(), "commands": self.commands[-20:]}


@dataclass(frozen=True)
class Normal:
    """운영자가 정상으로 확인한 행동 (배포 저장소 mlops/runtime-judge/normal.yaml). 맞으면 그 신호·실행 파일을 점수에 넣지 않는다.

    namespace·workload 는 정확히 같아야 한다 ("*" 는 아무거나). code 는 신호 이름(signal, novel, tool …), match 는 걸린 글에
    들어 있어야 하는 글 (비우면 그 신호 전부). until(YYYY-MM-DD) 이 지나면 무시한다.
    """

    namespace: str
    workload: str
    code: str
    match: str = ""
    until: str = ""

    def covers(self, ns: str, workload: str, code: str, match: str, today: str) -> bool:
        if self.until and today > self.until:
            return False
        return (self.namespace in ("*", ns) and self.workload in ("*", workload) and self.code == code
                and (not self.match or self.match in match))


def load_normal(path: str) -> list[Normal]:
    """normal.yaml 을 읽는다 (JSON 도 YAML 이라 같은 파일에 JSON 을 둔다). 없거나 틀리면 빈 목록: 판단을 멈추지 않는다."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for r in (doc.get("items") if isinstance(doc, dict) else None) or []:
        if isinstance(r, dict) and r.get("namespace") and r.get("workload") and r.get("code"):
            out.append(Normal(str(r["namespace"]), str(r["workload"]), str(r["code"]), str(r.get("match") or ""), str(r.get("until") or "")))
    return out


class Judge:
    """세션 상태. 기록을 시간순으로 넣으면(add) 단계가 오른 세션을 돌려준다."""

    def __init__(self, baseline: dict[tuple[str, str], set[str]] | None = None, keep: timedelta = timedelta(hours=2), normal: list[Normal] | None = None):
        self.baseline = baseline or {}
        self.normal = normal or []
        self.keep = keep
        self.root: OrderedDict[str, str] = OrderedDict()  # exec_id → 세션 id
        self.sessions: dict[str, Session] = {}
        # 같은 웹 서버 프로세스가 10분 안에 띄운 셸은 한 세션 (원격 실행은 요청마다 셸이 따로 뜬다)
        self.rce_open: dict[tuple[str, str], str] = {}

    def _session_of(self, e: Event) -> Session | None:
        sid = self.root.get(e.exec_id) if e.exec_id else None
        if sid is None and e.kind == "exec":
            sid = self.root.get(e.parent_exec_id)
            entry = entry_of(e)
            if sid is None and entry == "rce":
                key = (e.pod, e.parent_exec_id)
                prev = self.sessions.get(self.rce_open.get(key, ""))
                if prev is not None and _seconds(prev.last or prev.started, e.time) <= 600:
                    sid = prev.id
            if sid is None and entry:
                sid = e.exec_id
                self.sessions[sid] = Session(id=sid, namespace=e.namespace, workload=e.workload, pod=e.pod, entry=entry, started=e.time, purpose=e.purpose,
                                             guard=e.guard if e.guard in ("enforce", "audit") else "")
                if entry == "rce":
                    self.rce_open[(e.pod, e.parent_exec_id)] = sid
            if sid is not None and e.exec_id:
                self.root[e.exec_id] = sid
                while len(self.root) > 50_000:
                    self.root.popitem(last=False)
        return self.sessions.get(sid) if sid else None

    def _normal(self, s: Session, code: str, match: str, at: str) -> bool:
        return any(n.covers(s.namespace, s.workload, code, match, at[:10]) for n in self.normal)

    def add(self, e: Event) -> Session | None:
        s = self._session_of(e)
        if s is None:
            return None
        s.last = e.time
        if e.kind == "exec":
            text = _shell_text(e)
            if text:
                s.commands.append(text[:200])
                for sig in command_signals(text):
                    if self._normal(s, sig.code, sig.match or text, e.time):
                        continue
                    if sig.code == "discovery":
                        s.discovery.add(sig.match)
                    else:
                        s.signals.setdefault(sig.code, sig)
            name = basename(e.binary)
            known = self.baseline.get((e.namespace, e.workload))
            if known is not None and name not in known and name not in SHELLS and not self._normal(s, "novel", name, e.time):
                s.novel.add(name)
        else:
            for rx, code, score, txt in _POLICY:
                if rx.search(e.policy):
                    match = e.target
                    if code == "signal" and len(e.ints) >= 2:
                        match = f"kill -{SIGNAL_NAMES.get(e.ints[1], e.ints[1])} {e.ints[0]}"
                    if e.blocked:
                        txt += " (막힘)"
                    if not self._normal(s, code, match, e.time):
                        s.signals.setdefault(code, Signal(code, score, txt, match))
                    break
        score = s.score()
        level = CRITICAL_NAME if score >= CRITICAL else ANOMALOUS_NAME if score >= ANOMALOUS else ""
        if level and level != s.level and (s.level != CRITICAL_NAME):
            s.level, s.flagged_at, s.logged = level, e.time, s.size()
            return s
        return None

    def pending_updates(self) -> list[Session]:
        """판단이 오른 뒤 신호나 명령이 더 쌓인 세션 (단계는 그대로). 로그에 updated 로 남겨 화면이 그 뒤의 행동도 보게 한다.
        부를 때마다 표시를 지우므로 차례(1분)마다 세션 하나에 한 줄을 넘지 않는다."""
        out = []
        for s in self.sessions.values():
            if s.level and s.size() != s.logged:
                s.logged = s.size()
                out.append(s)
        return out

    def expire(self, now: datetime) -> None:
        cut = (now - self.keep).strftime("%Y-%m-%dT%H:%M:%S")
        for sid in [k for k, s in self.sessions.items() if (s.last or s.started)[:19] < cut]:
            del self.sessions[sid]
        self.rce_open = {k: v for k, v in self.rce_open.items() if v in self.sessions}

    def recent(self, now: datetime, window: timedelta = timedelta(minutes=15)) -> list[Session]:
        cut = (now - window).strftime("%Y-%m-%dT%H:%M:%S")
        return [s for s in self.sessions.values() if s.level and (s.last or s.started)[:19] >= cut]


ANOMALOUS_NAME, CRITICAL_NAME = "anomalous", "critical"


def _seconds(a: str, b: str) -> float:
    """두 기록 시각(RFC3339) 사이의 초."""
    from .events import _iso

    return abs((datetime.fromisoformat(_iso(b)) - datetime.fromisoformat(_iso(a))).total_seconds())


def build_baseline(events: Iterable[Event], min_days: int = 2, normal: list[Normal] | None = None) -> dict[tuple[str, str], set[str]]:
    """워크로드마다 평소 실행 파일: 이상으로 판단되지 않은 실행 가운데 이틀 이상 본 것. 일부러 공격받는 워크로드도 같은 방식.
    정상으로 표시한 행동은 점수에 들지 않으므로 그 세션의 실행 파일도 기준에 들어간다."""
    events = list(events)
    j = Judge(normal=normal)
    flagged: set[str] = set()
    for e in events:
        if (s := j.add(e)) is not None:
            flagged.add(s.id)
    days: dict[tuple[str, str, str], set[str]] = {}
    for e in events:
        if e.kind != "exec":
            continue
        sid = j.root.get(e.exec_id)
        if sid in flagged:
            continue
        days.setdefault((e.namespace, e.workload, basename(e.binary)), set()).add(e.day)
    out: dict[tuple[str, str], set[str]] = {}
    for (ns, wl, name), d in days.items():
        out.setdefault((ns, wl), set())
        if len(d) >= min_days:
            out[(ns, wl)].add(name)
    return out


# ── 서비스: 1분마다 읽고, 지표와 /sessions 로 내보낸다 ──


def _metrics_text(j: Judge, stats: dict[str, float], now: datetime) -> str:
    lines = ["# HELP runtime_session_risk 최근 15분 안에 이상으로 판단한 세션의 점수 (0~1)", "# TYPE runtime_session_risk gauge"]
    for s in j.recent(now):
        codes = ",".join(sorted({r["code"] for r in s.reasons()}))
        labels = {"session_namespace": s.namespace, "workload": s.workload, "session_pod": s.pod, "entry": s.entry, "level": s.level,
                  "reasons": codes, "security_test": "true" if s.purpose == "security-test" else "false", "guard": s.guard}
        lab = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
        lines.append(f"runtime_session_risk{{{lab}}} {s.score()}")
    for name, help_ in (("runtime_judge_events_total", "읽은 기록 수"), ("runtime_judge_flagged_total", "단계가 오른 세션 수"), ("runtime_judge_errors_total", "읽기 실패 수")):
        lines += [f"# HELP {name} {help_}", f"# TYPE {name} counter", f"{name} {stats.get(name, 0)}"]
    lines += ["# HELP runtime_judge_last_success_timestamp 마지막으로 읽기에 성공한 시각", "# TYPE runtime_judge_last_success_timestamp gauge",
              f"runtime_judge_last_success_timestamp {stats.get('last_success', 0)}",
              "# HELP runtime_judge_baseline_workloads 평소 기준이 있는 워크로드 수", "# TYPE runtime_judge_baseline_workloads gauge",
              f"runtime_judge_baseline_workloads {len(j.baseline)}"]
    return "\n".join(lines) + "\n"


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:120]


def serve(loki_url: str, port: int = 8080, every: float = 60.0, baseline_days: float = 7.0, normal_path: str = "") -> None:
    lock = threading.Lock()
    stats: dict[str, float] = {}
    j = Judge()

    def log(**kv: Any) -> None:
        print(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **kv}, ensure_ascii=False), flush=True)

    class H(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            now = datetime.now(timezone.utc)
            with lock:
                if self.path.startswith("/metrics"):
                    body, ctype = _metrics_text(j, stats, now).encode(), "text/plain; version=0.0.4"
                elif self.path.startswith("/sessions"):
                    body, ctype = json.dumps({"items": [s.to_dict() for s in j.recent(now, timedelta(hours=2))]}, ensure_ascii=False).encode(), "application/json"
                elif self.path.startswith("/healthz"):
                    ok = time.time() - stats.get("last_success", 0) < every * 5 or stats.get("last_success", 0) == 0
                    body, ctype = (b"ok" if ok else b"stale"), "text/plain"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: Any) -> None:
            pass

    threading.Thread(target=ThreadingHTTPServer(("", port), H).serve_forever, daemon=True).start()
    log(step="start", port=port, every=every)

    refreshed = 0.0
    cursor = datetime.now(timezone.utc) - timedelta(minutes=15)
    seen: OrderedDict[tuple, None] = OrderedDict()
    while True:
        now = datetime.now(timezone.utc)
        try:
            if time.time() - refreshed > 6 * 3600:
                base = build_baseline(parse_lines(fetch_lines(loki_url, now - timedelta(days=baseline_days), now)),
                                      normal=load_normal(normal_path) if normal_path else None)
                with lock:
                    j.baseline = base
                refreshed = time.time()
                log(step="baseline", workloads=len(base))
            events = parse_lines(fetch_lines(loki_url, cursor - timedelta(minutes=2), now - timedelta(seconds=5), chunk=timedelta(hours=1)))
            fresh = []
            for e in events:
                key = (e.time, e.kind, e.exec_id, e.policy, e.hook, e.target)
                if key in seen:
                    continue
                seen[key] = None
                fresh.append(e)
            while len(seen) > 100_000:
                seen.popitem(last=False)
            normal = load_normal(normal_path) if normal_path else []  # ConfigMap 이 바뀌면 다음 차례부터 (kubelet 이 1분 안에 파일을 바꾼다)
            with lock:
                if normal != j.normal:
                    j.normal = normal
                    log(step="normal", items=len(normal))
                for e in fresh:
                    s = j.add(e)
                    if s is not None:
                        stats["runtime_judge_flagged_total"] = stats.get("runtime_judge_flagged_total", 0) + 1
                        log(step="flagged", **s.to_dict())
                for s in j.pending_updates():
                    log(step="updated", updatedAt=s.last, **s.to_dict())
                j.expire(now)
                stats["runtime_judge_events_total"] = stats.get("runtime_judge_events_total", 0) + len(fresh)
                stats["last_success"] = time.time()
            cursor = now - timedelta(seconds=5)
        except Exception as err:  # Loki 가 잠깐 안 될 때: 다음 차례에 같은 창부터 다시 읽는다
            stats["runtime_judge_errors_total"] = stats.get("runtime_judge_errors_total", 0) + 1
            log(step="error", error=str(err)[:300])
        time.sleep(every)


def main_from_env() -> None:
    serve(os.environ.get("LOKI_URL", "http://loki.monitoring.svc:3100"), int(os.environ.get("PORT", "8080")), float(os.environ.get("EVERY_SECONDS", "60")),
          normal_path=os.environ.get("NORMAL_FILE", ""))
