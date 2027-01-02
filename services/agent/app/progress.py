"""수정안 진행기의 상태 (설계: langGraph docs/fix-proposal-loop-design.md, 책임 지도·예외와 겹침).

LLM 이 아니라 이 표가 정한다: 어느 상태에서 어디로 갈 수 있는지, 상태마다 얼마나 기다리는지(제한 시간), 얼마 간격으로 다시 보는지,
사람에게 무엇을 보여 주고 어떤 버튼을 붙이는지. 바깥을 보는 일(CI, PR, Argo CD, 지표 질의)은 3·4단계에서 붙인다.

버튼 값은 수정안 id 뿐이다. 무엇을 할지는 fix_runs 에 저장된 것을 쓴다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from . import aftermerge, revise


@dataclass(frozen=True)
class State:
    label: str  # 사람이 읽는 한 줄 (Slack·KubeScope 글)
    next: frozenset[str] = frozenset()
    limit: timedelta | None = None  # 이 상태에 머물 수 있는 시간. 넘으면 overdue
    poll: timedelta | None = None  # 바깥 결과를 기다리는 상태면 다시 볼 간격 (작업을 이만큼 미룬다)
    buttons: tuple[str, ...] = ()  # 이 상태의 글에 붙는 버튼 (action_id)
    notify_once: bool = False  # 제한 시간을 넘어도 멈추지 않고 한 번만 알린다 (PR 7일)


def _s(label: str, nxt: str = "", limit: float | None = None, poll: float | None = None, buttons: tuple[str, ...] = (), notify_once: bool = False) -> State:
    return State(label, frozenset(x for x in nxt.split() if x), timedelta(minutes=limit) if limit else None,
                 timedelta(seconds=poll) if poll else None, buttons, notify_once)


# 끝 상태 (더 가지 않음). 실패·만료·버림·PR 닫힘으로 끝나면 fix/ 브랜치를 지운다 (정리는 진행기가).
TERMINAL = frozenset({"verified", "reverted", "reworked", "failed", "discarded", "not_target", "stopped", "expired"})
_END = " failed stopped"  # 어느 진행 상태에서든 갈 수 있는 곳: 검사 수단 장애가 길어짐, 전역 끄기·연결 꺼짐

STATES: dict[str, State] = {
    "queued": _s("수정안을 만들려고 줄 섬", "locating expired" + _END, limit=60),
    "locating": _s("고칠 파일을 찾는 중", "writing not_target" + _END, limit=10),
    "writing": _s("수정안을 쓰는 중", "checking ready" + _END, limit=15),
    # 쓴 직후부터 글에 바뀌는 줄을 보여 주고 [버리기] 를 붙인다 (사람은 검사를 기다리지 않고 이 안으로 갈지 정한다)
    "checking": _s("수정안을 검사하는 중", "writing waiting_ci ready discarded" + _END, limit=15, buttons=("act_fix_discard",)),
    # CI: 설정은 fix/<id> 한 번, 코드는 재현(fix/<id>-repro, 실패해야 함) → 수정(fix/<id>, 통과해야 함)
    "waiting_ci": _s("저장소 CI 결과를 기다리는 중", "waiting_ci writing ready discarded" + _END, limit=45, poll=60, buttons=("act_fix_discard",)),
    "ready": _s("준비됨 · PR 을 올릴지 정해 주세요", "pr_open discarded file_changed expired writing" + _END, limit=24 * 60,
                buttons=("act_fix_pr", "act_fix_discard", "act_fix_revise")),
    "file_changed": _s("그 사이 파일이 바뀌어 PR 을 올리지 않음", "queued discarded expired", limit=24 * 60, buttons=("act_fix_retry", "act_fix_discard")),
    # PR 을 올린 뒤에도 [버리기]: fix 브랜치를 지우면 GitHub 이 열린 PR 을 닫는다
    "pr_open": _s("PR 을 올림 · 검토와 병합을 기다리는 중", "merged discarded file_changed ready" + _END, limit=7 * 24 * 60, poll=600, notify_once=True,
                  buttons=("act_fix_discard",)),
    "merged": _s("병합됨 · 반영을 기다리는 중", "building deploying" + _END, limit=10, poll=60),
    "building": _s("이미지를 만드는 중", "deploying" + _END, limit=30, poll=120),  # 코드 수정만
    "deploying": _s("배포 저장소와 Argo CD 반영을 기다리는 중", "rolling_out" + _END, limit=30, poll=60),
    "rolling_out": _s("파드를 바꿔 띄우는 중", "verifying" + _END, limit=15, poll=30),
    "verifying": _s("반영 뒤 나아졌는지 보는 중", "verified analyzing" + _END, limit=120, poll=120),
    # 나아지지 않으면 왜 그런지 분석한다 (읽기만 하므로 저절로). 분석이 실패하거나 늦어도 not_improved 로 가서 [되돌리기] 는 남는다
    "analyzing": _s("나아지지 않아 원인을 분석하는 중", "not_improved" + _END, limit=15),
    # [다시 고치기] 는 분석이 다음 안을 냈고 시도가 남았을 때만 보인다 (buttons_for)
    # [다시 확인]: 판정 뒤 자료가 더 쌓였거나 판정이 반영 전 값을 봤을 때, 지금 자료로 다시 판정한다
    "not_improved": _s("반영했지만 나아지지 않음", "reverting reworked discarded expired verifying", limit=7 * 24 * 60,
                       buttons=("act_fix_reverify", "act_fix_rework", "act_fix_revert", "act_fix_discard")),
    "reverting": _s("되돌리기 PR 을 올림 · 병합을 기다리는 중", "reverted not_improved" + _END, limit=7 * 24 * 60, poll=600, notify_once=True),
    "verified": _s("반영 확인 · 나아짐"),
    "reverted": _s("되돌림"),
    "reworked": _s("다시 고침 · 새 수정안으로 이어감"),
    "failed": _s("수정안을 만들지 못함"),
    "discarded": _s("버림"),
    "not_target": _s("고칠 대상이 아님"),
    "stopped": _s("멈춤 (수정 기능이 꺼짐)"),
    "expired": _s("시간이 지나 끝냄"),
}

BUTTON_LABELS = {"act_fix_pr": "PR 올리기", "act_fix_discard": "버리기", "act_fix_retry": "다시 만들기", "act_fix_revert": "되돌리기",
                 "act_fix_rework": "다시 고치기", "act_fix_reverify": "다시 확인", "act_fix_revise": "댓글로 다시 쓰기"}
# 누르기 전 확인 문구 (Slack 진행 글은 n8n 이 같은 문구를 쓴다. KubeScope 수정안 화면은 이것을 받는다)
BUTTON_CONFIRM = {"act_fix_pr": "이 수정안을 PR 로 올립니다. 병합 전에는 아무것도 바뀌지 않습니다.",
                  "act_fix_discard": "이 수정안과 fix 브랜치를 버립니다. 올린 PR 이 있으면 함께 닫힙니다.", "act_fix_retry": "바뀐 파일을 기준으로 수정안을 처음부터 다시 만듭니다.",
                  "act_fix_revert": "반영한 변경을 되돌리는 PR 을 올립니다.",
                  "act_fix_rework": "원인 분석을 바탕으로 새 수정안을 만듭니다. 만든 뒤 PR 을 올릴지 다시 정합니다.",
                  "act_fix_reverify": "지금 자료로 반영 결과를 다시 봅니다. 기준을 지키면 ‘나아짐’ 으로 바뀝니다. 저장소는 바꾸지 않습니다.",
                  "act_fix_revise": "고른 댓글로 초안을 다시 쓰고 검사합니다. 통과하지 못하면 지금 초안을 그대로 둡니다. PR 은 올리지 않습니다."}
# 버튼을 누를 수 있는 상태 (누른 순간 다시 확인한다. 글이 늦게 고쳐졌거나 두 곳에서 눌러도 한 번만 통한다)
BUTTON_FROM = {"act_fix_pr": frozenset({"ready"}), "act_fix_discard": frozenset({"checking", "waiting_ci", "ready", "file_changed", "pr_open", "not_improved"}),
               "act_fix_retry": frozenset({"file_changed"}), "act_fix_revert": frozenset({"not_improved"}), "act_fix_rework": frozenset({"not_improved"}),
               "act_fix_reverify": frozenset({"not_improved"}), "act_fix_revise": frozenset({"ready"})}
BUTTON_TO = {"act_fix_pr": "pr_open", "act_fix_discard": "discarded", "act_fix_retry": "queued", "act_fix_revert": "reverting", "act_fix_rework": "reworked", "act_fix_reverify": "verifying", "act_fix_revise": "writing"}
MAX_ATTEMPTS = 3  # 쓰기 시도 (CI 실패 포함)
MAX_REWORKS = 2  # 사건 하나에 다시 고치기 (처음 수정안까지 3번)
# 새 진행 글을 먼저 올려야 하는 버튼: n8n 이 [수정안 만들기] 처럼 글을 올리고 /fixes/{id}/rework 로 보낸다 (press 로는 못 누름)
REWORK = "act_fix_rework"
# 고른 댓글이 함께 와야 하는 버튼: KubeScope 수정안 화면에만 보낸다 (Slack 에는 초안 댓글이 없다)
REVISE = "act_fix_revise"


def can_rework(run: dict[str, Any]) -> bool:
    """[다시 고치기] 를 붙일지: 분석이 다음 인계서를 냈고, 다시 고치기가 남았을 때."""
    retro = (run.get("work") or {}).get("retro") or {}
    return bool(retro.get("next")) and len((run.get("handoff") or {}).get("previous") or []) < MAX_REWORKS


def buttons_for(run: dict[str, Any]) -> tuple[str, ...]:
    return tuple(b for b in STATES[run["state"]].buttons if (b != REWORK or can_rework(run)) and (b != REVISE or revise.can(run)))


def recommended(run: dict[str, Any]) -> str | None:
    """강조할 버튼 하나: 지금 권하는 길. 나아지지 않았으면 원인 분석의 권고를 따르고, 분석이 없으면 강조하지 않는다."""
    shown = buttons_for(run)
    if run["state"] == "not_improved":
        rec = ((run.get("work") or {}).get("retro") or {}).get("recommend")
        pick = REWORK if rec in ("build_on", "undo") else "act_fix_revert" if rec == "revert" else None
    else:
        pick = {"ready": "act_fix_pr", "file_changed": "act_fix_retry"}.get(run["state"])
    return pick if pick in shown else None


def styled(run: dict[str, Any]) -> list[tuple[str, str]]:
    """(버튼, 모양). 권하는 버튼만 primary, 나머지는 빈 모양 (버리기 같은 것의 색은 그리는 쪽이 정한다)."""
    pick = recommended(run)
    return [(b, "primary" if b == pick else "") for b in buttons_for(run)]

assert all(n in STATES for s in STATES.values() for n in s.next), "모르는 상태로 가는 길"
assert BUTTON_CONFIRM.keys() == BUTTON_LABELS.keys(), "확인 문구 없는 버튼"
assert TERMINAL == {k for k, v in STATES.items() if not v.next}, "끝 상태 표가 맞지 않음"


class Bad(ValueError):
    """갈 수 없는 상태 이동."""


def can(src: str, dst: str) -> bool:
    return src in STATES and dst in STATES[src].next


def check(src: str, dst: str) -> None:
    if not can(src, dst):
        raise Bad(f"{src} → {dst} 로 갈 수 없습니다")


def overdue(state: str, since: datetime, now: datetime) -> bool:
    lim = STATES[state].limit
    return lim is not None and now - since > lim


def on_overdue(state: str) -> str | None:
    """제한 시간을 넘으면 어디로: 사람의 결정을 기다리던 상태는 만료, 바깥을 기다리던 상태는 실패. 한 번만 알리는 상태는 None (그대로)."""
    s = STATES[state]
    if s.notify_once or state in TERMINAL:
        return None
    if state == "analyzing":  # 분석이 늦어도 바뀐 것은 이미 반영돼 있다: 되돌리기를 고를 수 있게
        return "not_improved"
    # 사람의 결정을 기다리는 상태 = [버리기] 말고 다른 버튼이 있는 상태 (검사 중의 [버리기] 는 기다림이 아니다)
    return "expired" if state == "queued" or any(b != "act_fix_discard" for b in s.buttons) else "failed"


def next_poll(state: str) -> float | None:
    p = STATES[state].poll
    return p.total_seconds() if p else None


def event(run: dict[str, Any]) -> dict[str, Any]:
    """n8n 에 보내는 진행 이벤트. n8n 은 place 의 글(처음 버튼이 눌린 Slack 글 또는 KubeScope 채널)을 이 내용으로 고친다.
    같은 상태를 두 번 받아도 같은 글이 된다 (마지막 상태만 보면 된다)."""
    st = STATES[run["state"]]
    return {
        "fix_run": run["id"],
        "state": run["state"],
        "label": st.label,
        "terminal": run["state"] in TERMINAL,
        "kind": run.get("kind"),
        "attempts": run.get("attempts", 0),
        "place": run.get("place") or {},
        "incident_id": run.get("incident_id"),
        "error": run.get("error"),
        "pr_number": run.get("pr_number"),
        # 바꾼 내용 (쓴 직후부터 Slack 본문에): 리소스·칸 단위 5줄, 영향, 줄 단위 diff (n8n 이 60줄에서 자른다)
        "detail": _detail(run),
        "buttons": [{"action_id": b, "text": BUTTON_LABELS[b], "value": run["id"], "style": s} for b, s in styled(run) if b != REVISE],
        # 나아지지 않은 원인 분석과 이어진 시도 (n8n 이 진행 글에, KubeScope 가 수정안 화면에)
        "retro": retro_view(run),
        "previous": [p.get("id") for p in (run.get("handoff") or {}).get("previous") or []],
        "next": (run.get("work") or {}).get("next"),
        # KubeScope 수정안 화면에 보낼 것 (n8n 이 gateway 를 거쳐 /hooks/fixes 로). 진행 글이 없으면 None
        "kubescope": kubescope(run),
    }


_KIND = {"config": "설정", "code": "코드"}
_BY = re.compile(r"^([UW][A-Z0-9]{4,20}|kubescope:[0-9a-f-]{36})$")
_SLACK = re.compile(r"^[CDG][A-Z0-9]{4,20}$")  # 진행 글의 Slack 채널 ID (KubeScope 가 같은 모양만 받는다)


def _iso(v: Any) -> str | None:
    return v.isoformat() if isinstance(v, datetime) else (str(v) if v else None)


def kubescope(run: dict[str, Any]) -> dict[str, Any] | None:
    """KubeScope 의 수정안 한 줄 (통째로 보낸다, 같은 id 면 KubeScope 가 고친다).
    place 는 진행 글의 Slack ts: gateway 가 그 글을 KubeScope 채널에 스레드 답글로 넣을 때 쓴 key 와 같다.
    thread 는 그 글이 달린 Slack 스레드: 진행 글이 채널에 없어도 같은 스레드의 보고서 카드가 있는 채널에서 보인다.
    slack 과 actions 는 그 글의 Slack 채널과 지금 누를 수 있는 버튼: KubeScope 수정안 화면에서 누르면 그 글에서 누른 것처럼 온다.
    누가 만들고 눌렀는지는 ID 로 보내고, KubeScope 가 이름으로 바꿔 보인다."""
    place = run.get("place") or {}
    key = str(place.get("ts") or "")
    if not key:
        return None
    h, w = run.get("handoff") or {}, run.get("work") or {}
    targets = [{"kind": t.get("kind", ""), "namespace": t.get("namespace", ""), "name": t.get("name", "")} for t in (h.get("targets") or [])[:5]]
    first = targets[0] if targets else None
    what = f"{first['kind']} {first['namespace'] + '/' if first['namespace'] else ''}{first['name']}" if first else (w.get("app") or "")
    created = _iso(run.get("created_at"))
    history = []
    for x in (run.get("history") or [])[-100:]:
        step = {"at": _iso(x.get("at")) or created, "from": x.get("from") or "", "to": x.get("to") or ""}
        if x.get("note"):
            step["note"] = str(x["note"])[:300]
        if _BY.match(str(x.get("by") or "")):
            step["by"] = x["by"]
        if step["at"]:
            history.append(step)
    by = str(run.get("created_by") or "")
    review = w.get("review") or {}
    return {
        "id": run["id"],
        "state": run["state"],
        "label": STATES[run["state"]].label,
        "terminal": run["state"] in TERMINAL,
        "kind": run.get("kind") or "config",
        "incident": run.get("incident_id"),
        "title": " ".join(str(w.get("title") or "").split())[:80] or (f"{what} {_KIND.get(run.get('kind') or '', '')} 수정안".strip() if what else "수정안"),
        "reason": w.get("reason") or "",
        "hypothesis": h.get("hypothesis") or "",
        "repo": run.get("repo") or "",
        "path": run.get("path") or "",
        "branch": run.get("branch") or "",
        "pr": run.get("pr_number"),
        "attempts": run.get("attempts", 0),
        "error": run.get("error") or "",
        "targets": targets,
        "changes": (w.get("changes") or [])[:50],
        "impact": w.get("impact") or [],
        "diff": readable_diff(run.get("patch") or "", run.get("path")),
        "history": history,
        "place": key,
        "thread": str(place.get("thread_ts") or ""),
        "slack": str(place.get("channel") or "") if _SLACK.match(str(place.get("channel") or "")) else "",
        "actions": [{"id": b, "value": run["id"], "label": BUTTON_LABELS[b], "style": s,
                     "confirm": {"title": BUTTON_LABELS[b], "text": BUTTON_CONFIRM[b], "ok": "확인"}} for b, s in styled(run)],
        "retro": retro_view(run),
        "report": report(run),
        "previous": [p.get("id") for p in h.get("previous") or [] if p.get("id")],
        "next": w.get("next") or "",
        # 댓글로 다시 쓴 수정안에만: 옛 KubeScope 는 모르는 칸을 거절한다
        **({"review": {"round": review["round"], "replies": review["replies"]}} if review.get("replies") else {}),
        "created_by": by if _BY.match(by) else "",
        "created_at": created,
    }


def _check(name: str, detail: str, done: bool, running: bool) -> dict[str, str]:
    return {"name": name, "detail": detail, "result": "pass" if done else "running" if running else "wait"}


def report(run: dict[str, Any]) -> dict[str, Any]:
    """수정안 화면이 문제·검사·반영 확인을 한 줄기로 보일 자료: 조사의 근거, 챗봇이 돌린 검사, 반영 확인 기준과 값.
    모델 글은 인계서를 만들 때 이미 가리고 자른 것만 쓴다."""
    h, w = run.get("handoff") or {}, run.get("work") or {}
    st = run["state"]
    steps = [x.get("to") for x in run.get("history") or []]
    if revise.active(run) and "ready" in steps:  # 댓글로 다시 쓰는 중: 앞 초안의 검사 결과는 세지 않는다
        steps = steps[len(steps) - steps[::-1].index("ready"):]
    reached = set(steps)
    after_ci = bool(reached & {"ready", "pr_open", "merged"})
    if (run.get("kind") or "config") == "config":
        names = ", ".join(str(c) for c in (w.get("checks") or [])[:6])
        checks = [
            _check("렌더 · 서버 dry-run", "Argo CD 로 매니페스트를 그려 클러스터에 넣지 않고 검사", bool(reached & {"waiting_ci"}) or after_ci, st == "checking"),
            _check("저장소 CI", names or "저장소의 필수 검사", after_ci, st == "waiting_ci"),
        ]
    else:
        tests = ", ".join(str(t) for t in (w.get("tests") or [])[:4])
        phase = w.get("phase") or "repro"
        checks = [
            _check("재현 테스트", f"{tests or '새 테스트'} 가 고치기 전 코드에서 실패해야 함", bool(w.get("repro")) or after_ci, st == "waiting_ci" and phase == "repro"),
            _check("고친 코드의 CI", "재현 테스트를 포함해 모두 통과해야 함", after_ci, st == "waiting_ci" and phase == "fix"),
        ]
    dw = h.get("done_when") or {}
    verify = None
    if dw.get("query"):
        verify = {"query": str(dw["query"])[:500], "op": dw.get("op"), "threshold": dw.get("threshold"), "window": dw.get("window"),
                  "waitMinutes": aftermerge.window_minutes(dw.get("window") or "15m") + aftermerge.lookback_minutes(dw["query"]),
                  "from": _iso(datetime.fromtimestamp(float(w["verify_from"]), tz=timezone.utc)) if w.get("verify_from") else None,
                  "before": str(w.get("verify_before") or "")[:200], "after": str(w.get("verify_result") or "")[:200]}
    return {
        "subject": _subject(h, w),
        "category": h.get("category") or "",
        "evidence": [{"source": str(e.get("source") or "")[:40], "summary": str(e.get("summary") or "")[:300], "at": str(e.get("at") or "")[:20]}
                     for e in (h.get("evidence") or [])[:8] if e.get("summary")],
        "frames": [f"{f.get('file')}:{f.get('line')}" + (f" {f['function']}" if f.get("function") else "") for f in (h.get("frames") or [])[:5]],
        "checks": checks,
        "verify": verify,
    }


def _subject(h: dict[str, Any], w: dict[str, Any]) -> str:
    t = (h.get("targets") or [None])[0]
    if not t:
        return str(w.get("app") or "")
    return f"{t.get('kind', '')} {t['namespace'] + '/' if t.get('namespace') else ''}{t.get('name', '')}".strip()


CAUSES = {"hypothesis_wrong": "원인 가설이 틀림", "change_too_small": "방향은 맞지만 모자람", "not_effective": "바꾼 것이 먹지 않음",
          "measure_wrong": "판정 질의·기준이 문제", "other": "설정·코드 밖의 원인"}
RECOMMEND = {"build_on": "지금 변경 위에 더 고치기", "undo": "지금 변경을 물리고 다르게 고치기", "revert": "되돌리기"}


def retro_view(run: dict[str, Any]) -> dict[str, Any] | None:
    """나아지지 않은 원인 분석 (사람이 읽을 모양). 분석이 없으면 None."""
    r = (run.get("work") or {}).get("retro")
    if not isinstance(r, dict) or not r.get("cause"):
        return None
    nxt = r.get("next") or {}
    return {
        "cause": r["cause"],
        "cause_label": CAUSES.get(r["cause"], r["cause"]),
        "summary": r.get("summary") or "",
        "evidence": [{"source": e.get("source", ""), "summary": e.get("summary", "")} for e in (r.get("evidence") or [])[:5]],
        "recommend": r.get("recommend") or "",
        "recommend_label": RECOMMEND.get(r.get("recommend") or "", ""),
        "next_hypothesis": nxt.get("hypothesis") or "",
        "before": r.get("before") or "",
        "after": r.get("after") or "",
        "can_rework": can_rework(run),
        "rework_left": max(0, MAX_REWORKS - len((run.get("handoff") or {}).get("previous") or [])),
    }


def _detail(run: dict[str, Any]) -> dict[str, Any] | None:
    w = run.get("work") or {}
    if not run.get("repo"):
        return None
    return {
        "app": w.get("app"),
        "repo": run.get("repo"),
        "path": run.get("path"),
        "branch": run.get("branch"),
        "reason": w.get("reason"),
        "changes": (w.get("changes") or [])[:5],
        "more_changes": max(0, len(w.get("changes") or []) - 5),
        "impact": w.get("impact") or [],
        "commit": w.get("commit"),
        "diff": readable_diff(run.get("patch") or "", run.get("path")) or None,
    }


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def readable_diff(diff: str, path: str | None = None) -> str:
    """사람에게 보여 줄 diff: `--- before` · `+++ after` · `@@ -33,6 +33,6 @@` 머리 줄은 마크다운·Slack 코드 블록에서 읽기 어려워
    빼고, 그 자리에 `# 파일 33번째 줄부터` 주석 한 줄을 둔다 (12-14 사용자 요청). 저장하는 patch 는 그대로 (재현 테스트 이름을 찾는 데 쓴다)."""
    out: list[str] = []
    cur = path
    for line in diff.splitlines():
        if line.startswith("--- "):
            continue
        if line.startswith("+++ "):
            name = line[4:].strip()
            if name not in ("after", "/dev/null"):
                cur = name[2:] if name.startswith("b/") else name
            continue
        m = _HUNK.match(line)
        if m:
            out.append(f"# {cur} {m.group(1)}번째 줄부터" if cur else f"# {m.group(1)}번째 줄부터")
            continue
        out.append(line)
    return "\n".join(out)
