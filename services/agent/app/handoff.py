"""조사 → 수정 인계서 (설계: langGraph docs/fix-proposal-loop-design.md, 인계서).

수정 모드에는 로그 원문이 아니라 이 구조만 넘긴다. 모델이 쓴 인계서를 여기서 다시 검사해 모양·길이·값을 좁히고,
토큰·이메일·IP 처럼 보이는 글은 가린다. 보안 사건이거나 범주가 모름이면 인계서를 만들지 않는다 (수정안 버튼 없음).
"""

from __future__ import annotations

import re
from typing import Any

from .safety import guard_tool_text

CATEGORIES = ("config", "backend", "frontend")
MAX_TARGETS, MAX_EVIDENCE, MAX_FRAMES = 3, 5, 5

_KIND = re.compile(r"^[A-Z][A-Za-z]{1,40}$")
_NS = re.compile(r"^[a-z0-9-]{1,63}$")
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_FILE = re.compile(r"^[A-Za-z0-9_./@+-]{1,300}$")
_FUNC = re.compile(r"^[A-Za-z0-9_.<>$:]{1,120}$")
_WINDOW = re.compile(r"^\d{1,3}[mh]$")
_SECRETISH = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}"
    r"|(?i:(bearer|token|password|passwd|secret|api_?key)\s*[:= ]\s*)\S{6,}", re.S)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b")

# 인계서는 보고서와 따로, strict 가 아닌 도구로 받는다. 보고서 도구(strict)에 붙이면 MCP 도구와 함께 보낼 때
# "compiled grammar is too large" 로 조사 호출이 모두 400 이었다 (12-13). 모양·값 검사는 build() 가 한다.
HANDOFF_TOOL = {
    "name": "submit_handoff",
    "description": "수정 인계서를 낸다. 원인이 설정이나 코드에 있고 고치면 풀린다고 볼 근거가 있을 때만, submit_report 와 같은 응답에서 함께 부른다.",
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["category", "targets", "hypothesis", "evidence", "frames", "done_when"],
        "properties": {
            "category": {"type": "string", "enum": list(CATEGORIES)},
            "targets": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["kind", "namespace", "name"],
                                                   "properties": {"kind": {"type": "string"}, "namespace": {"type": "string"}, "name": {"type": "string"}}}},
            "hypothesis": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["source", "summary", "at"],
                                                    "properties": {"source": {"type": "string"}, "summary": {"type": "string"}, "at": {"type": "string"}}}},
            "frames": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["file", "line", "function"],
                                                  "properties": {"file": {"type": "string"}, "line": {"type": "integer"}, "function": {"type": "string"}}}},
            "done_when": {"type": "object", "additionalProperties": False, "required": ["language", "query", "op", "threshold", "window"],
                          "properties": {"language": {"type": "string", "enum": ["promql"]}, "query": {"type": "string"},
                                         "op": {"type": "string", "enum": ["<", "<=", ">", ">="]}, "threshold": {"type": "number"},
                                         "window": {"type": "string", "description": "예: 15m, 1h"}}},
        },
    },
}

PROMPT = """\
- submit_handoff: 원인이 설정(매니페스트·values) 또는 코드(백엔드·프론트엔드)에 있고 고치면 풀린다고 볼 근거가 있을 때만, submit_report 와 같은 응답에서 함께 부릅니다.
  보안 사건(공격·침해·주입 의심), 원인을 모를 때, 노드·스토리지·외부 서비스 문제면 부르지 않습니다.
  - category: config | backend | frontend. targets: 조사에서 실제로 본 리소스 (kind, namespace, name).
  - hypothesis: 한 문장 (예: "평소 사용 870Mi 가 한도 1Gi 의 85%"). evidence: 숫자·요약만, 로그 원문을 옮기지 않습니다 (source 는 도구 이름, at 은 KST HH:MM).
  - frames: 코드면 스택 추적에서 본 파일·줄·함수 (본 것만). 설정이면 빈 배열.
  - done_when: 고친 뒤 나아졌는지 볼 PromQL 하나와 기준 (예: promql, 메모리 사용률 질의, "<", 0.8, "30m"). 값이 하나로 나오는 질의로,
    지표마다 대상 네임스페이스 조건을 넣습니다 (범위 선택 [5m] 은 rate() 같은 함수 안에서만). 창은 60m 까지 봅니다.
"""


def _txt(v: Any, limit: int) -> str:
    s = str(v or "")
    s = _SECRETISH.sub("••••", s)
    s = _EMAIL.sub("•@•", s)
    s = _IP.sub("•.•.•.•", s)
    s, _ = guard_tool_text(s)
    return " ".join(s.split())[:limit]


def build(raw: Any, *, security: bool) -> dict[str, Any] | None:
    """모델이 쓴 인계서를 검사해 저장할 모양으로. 만들지 않을 때는 None."""
    if security or not isinstance(raw, dict) or raw.get("category") not in CATEGORIES:
        return None
    targets = []
    for t in (raw.get("targets") or [])[:MAX_TARGETS]:
        if isinstance(t, dict) and _KIND.match(str(t.get("kind", ""))) and _NS.match(str(t.get("namespace", ""))) and _NAME.match(str(t.get("name", ""))):
            targets.append({"kind": t["kind"], "namespace": t["namespace"], "name": t["name"]})
    hypothesis = _txt(raw.get("hypothesis"), 300)
    if not targets or not hypothesis:
        return None
    evidence = [{"source": _txt(e.get("source"), 40), "summary": _txt(e.get("summary"), 300), "at": _txt(e.get("at"), 20)}
                for e in (raw.get("evidence") or [])[:MAX_EVIDENCE] if isinstance(e, dict) and e.get("summary")]
    frames = []
    if raw["category"] != "config":
        for f in (raw.get("frames") or [])[:MAX_FRAMES]:
            if (isinstance(f, dict) and _FILE.match(str(f.get("file", ""))) and ".." not in str(f.get("file")).split("/")
                    and isinstance(f.get("line"), int) and 0 < f["line"] < 1_000_000):
                fn = str(f.get("function") or "")
                frames.append({"file": f["file"], "line": f["line"], "function": fn if _FUNC.match(fn) else ""})
    dw = raw.get("done_when")
    done_when = None
    if (isinstance(dw, dict) and dw.get("language") == "promql" and dw.get("op") in ("<", "<=", ">", ">=")
            and isinstance(dw.get("threshold"), (int, float)) and _WINDOW.match(str(dw.get("window", ""))) and 0 < len(str(dw.get("query", ""))) <= 500):
        done_when = {"language": dw["language"], "query": str(dw["query"]), "op": dw["op"], "threshold": float(dw["threshold"]), "window": dw["window"]}
    if done_when is None:  # 반영 확인 기준이 없으면 끝을 판정할 수 없다
        return None
    return {"category": raw["category"], "targets": targets, "hypothesis": hypothesis, "evidence": evidence, "frames": frames, "done_when": done_when}


def from_page(raw: Any) -> dict[str, Any] | None:
    """KubeScope 화면(비용·네트워크 정책·만들기)이 만든 인계서. 조사의 인계서와 같은 검사를 지나고 설정 수정이어야 한다.
    만들기는 create.manifest(화면에서 쓴 YAML)를 더 싣는다. 있는데 틀리면 인계서 전체를 받지 않는다."""
    from . import newfile  # newfile → locate → gateway 를 인계서 모듈이 늘 들고 있지 않게

    h = build(raw, security=False)
    if not h or h["category"] != "config":
        return None
    if isinstance(raw, dict) and raw.get("create") is not None:
        create = newfile.from_handoff(raw.get("create"), h["targets"])
        if create is None:
            return None
        h["create"] = create
    return h

