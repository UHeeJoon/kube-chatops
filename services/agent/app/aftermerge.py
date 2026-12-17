"""수정안 PR 을 올린 뒤의 판단 (설계: langGraph docs/fix-proposal-loop-design.md, 흐름: 설정 수정).

PR 상태 → 병합 커밋이 Argo CD 앱에 들어왔는지 → 롤아웃이 끝났는지 → 반영 확인 질의(done_when)가 기준을 지키는지.
바깥을 부르는 일은 main 의 진행기가 하고, 여기는 받은 응답으로 다음을 정하는 순수 함수만 둔다.
"""

from __future__ import annotations

import json
import re
from typing import Any

# 반영 확인은 진행 상태 verifying 의 제한 시간(120분) 안에 끝나야 하므로 창을 60분까지로 줄인다.
MAX_WINDOW_MIN = 60
_WINDOW = re.compile(r"^(\d{1,3})([mh])$")


def pr_outcome(pr: dict[str, Any] | None) -> tuple[str, str | None]:
    """("merged" | "closed" | "open", 병합 커밋)."""
    pr = pr or {}
    if pr.get("merged") or pr.get("merged_at"):
        return "merged", str(pr.get("merge_commit_sha") or "") or None
    if pr.get("state") == "closed":
        return "closed", None
    return "open", None


def app_revisions(app: dict[str, Any] | None) -> list[str]:
    """Argo CD 앱이 지금 맞춘 커밋 (여러 소스면 소스마다)."""
    sync = ((app or {}).get("status") or {}).get("sync") or {}
    revs = [str(r) for r in sync.get("revisions") or [] if r]
    return revs or ([str(sync["revision"])] if sync.get("revision") else [])


def app_settled(app: dict[str, Any] | None) -> tuple[bool, str]:
    """(롤아웃이 끝났는지, 지금 상태 한 줄). Synced 이고 Healthy 이며 진행 중인 동기화가 없을 때 끝."""
    st = (app or {}).get("status") or {}
    sync, health = (st.get("sync") or {}).get("status"), (st.get("health") or {}).get("status")
    phase = (st.get("operationState") or {}).get("phase")
    running = phase in ("Running", "Terminating")
    return sync == "Synced" and health == "Healthy" and not running, f"sync={sync} health={health}" + (f" op={phase}" if phase else "")


def contains(compare: dict[str, Any] | None) -> bool:
    """compare/{병합 커밋}...{앱 커밋} 응답: 앱 커밋이 병합 커밋을 포함하는지 (같거나 앞섬)."""
    return (compare or {}).get("status") in ("identical", "ahead")


def window_minutes(window: str) -> int:
    m = _WINDOW.match(str(window or ""))
    if not m:
        return 15
    n = int(m.group(1)) * (60 if m.group(2) == "h" else 1)
    return max(1, min(n, MAX_WINDOW_MIN))


_RANGE = re.compile(r"\[(\d{1,4})([smhd])(?::[^\]]*)?\]")
_UNIT_MIN = {"s": 1 / 60, "m": 1, "h": 60, "d": 24 * 60}


def lookback_minutes(query: str) -> int:
    """기준 질의 안의 범위(rate(x[5m]), increase(x[10m]))가 거슬러 보는 길이 (분, 올림, 최대 MAX_WINDOW_MIN).
    판정 창의 첫 지점도 이만큼 앞을 보므로, 반영 뒤 이만큼 더 기다려야 반영 전 값이 섞이지 않는다."""
    worst = 0.0
    for n, unit in _RANGE.findall(str(query or "")):
        worst = max(worst, int(n) * _UNIT_MIN[unit])
    return min(MAX_WINDOW_MIN, int(-(-worst // 1)))


def verify_query(done_when: dict[str, Any]) -> str:
    """창 전체에서 기준을 지켰는지 보는 PromQL. "<"·"<=" 는 창 안의 최댓값, ">"·">=" 는 최솟값을 본다."""
    fn = "max_over_time" if done_when["op"] in ("<", "<=") else "min_over_time"
    return f"{fn}(({done_when['query']})[{window_minutes(done_when['window'])}m:1m])"


def _holds(v: float, op: str, threshold: float) -> bool:
    return {"<": v < threshold, "<=": v <= threshold, ">": v > threshold, ">=": v >= threshold}[op]


def judge(tool_text: str, done_when: dict[str, Any]) -> tuple[str, str]:
    """query_instant 결과로 ("ok" | "bad" | "none", 한 줄). none 은 값이 없거나 읽지 못함 (다시 본다)."""
    body = tool_text.strip()
    if body.startswith("<tool_output>"):
        body = body.removeprefix("<tool_output>").removesuffix("</tool_output>").strip()
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return "none", f"결과를 읽지 못했습니다: {body[:200]}"
    if data.get("type") == "scalar":
        values = [data.get("value")]
    else:
        values = [s.get("value") for s in data.get("series") or []]
    nums = [float(v) for v in values if isinstance(v, int | float) or (isinstance(v, str) and _is_num(v))]
    if not nums:
        return "none", "기준 지표에 값이 없습니다"
    op, th = done_when["op"], float(done_when["threshold"])
    worst = max(nums) if op in ("<", "<=") else min(nums)
    line = f"{window_minutes(done_when['window'])}분 동안 {'최댓값' if op in ('<', '<=') else '최솟값'} {worst:g} (기준 {op} {th:g})"
    return ("ok" if all(_holds(v, op, th) for v in nums) else "bad"), line


def _is_num(s: str) -> bool:
    try:
        float(s)
    except ValueError:
        return False
    return True
