"""나아지지 않은 수정안의 원인 분석 (app/retro.py)과 진행표의 다시 고치기 (app/progress.py)."""

from app import progress
from app.retro import before_query, build, child_handoff, fact, prompt

DW = {"language": "promql", "query": "max(mem) / 1e9", "op": "<", "threshold": 0.8, "window": "30m"}
H = {"category": "config", "targets": [{"kind": "Deployment", "namespace": "demo", "name": "demo-app"}], "hypothesis": "메모리 한도가 작다",
     "evidence": [], "frames": [], "done_when": DW}
NEXT = {**H, "hypothesis": "누수가 있어 한도를 올려도 찬다", "evidence": [{"source": "metric", "summary": "30분에 200Mi 씩 늚", "at": "03:10"}]}
RAW = {"cause": "hypothesis_wrong", "summary": "한도를 두 배로 올렸지만 사용량도 함께 늘어 비율이 0.95 그대로입니다.",
       "evidence": [{"source": "metric", "summary": "0.95 → 0.94"}], "recommend": "undo", "rework": True, "next": NEXT}


def run(**kw):
    base = {"id": "a1b2c3d4e5f6", "state": "not_improved", "handoff": H, "path": "demo/app.yaml", "pr_number": 12, "patch": "-  memory: 24Mi\n+  memory: 48Mi",
            "work": {"reason": "한도를 두 배로", "changes": ["Deployment demo/demo-app memory 24Mi → 48Mi"], "verify_result": "30분 동안 최댓값 0.95 (기준 < 0.8)"}}
    return {**base, **kw}


def test_before_query_looks_at_the_same_window_when_the_fix_was_made():
    assert before_query(DW, 125) == "max_over_time((max(mem) / 1e9)[30m:1m] offset 125m)"
    assert before_query({**DW, "op": ">"}, 0).startswith("min_over_time(") and before_query(DW, 0).endswith("offset 1m)")


def test_build_keeps_a_checked_next_handoff_only_when_reworking_makes_sense():
    r = build(RAW, run(), before="0.97", after="0.95")
    assert r["cause"] == "hypothesis_wrong" and r["recommend"] == "undo" and r["next"]["hypothesis"].startswith("누수")
    assert build({**RAW, "cause": "other"}, run(), before="", after="")["next"] is None
    assert build({**RAW, "recommend": "revert"}, run(), before="", after="")["next"] is None
    assert build({**RAW, "rework": False}, run(), before="", after="")["next"] is None
    assert build({**RAW, "next": {**NEXT, "category": "backend"}}, run(), before="", after="")["next"] is None  # 범주가 바뀌면 사람이 조사부터
    assert build({**RAW, "next": {**NEXT, "done_when": {}}}, run(), before="", after="")["next"] is None
    assert build({**RAW, "cause": "모름"}, run(), before="", after="") is None
    assert build({**RAW, "summary": " "}, run(), before="", after="") is None


def test_secrets_in_the_analysis_are_masked():
    r = build({**RAW, "summary": "token: ghp_abcdefghijklmnopqrstuvwxyz0123 로 접속"}, run(), before="", after="")
    assert "ghp_" not in r["summary"]
    assert "ghp_" not in fact("loki", "password=hunter2hunter2 ghp_abcdefghijklmnopqrstuvwxyz0123")


def test_child_handoff_carries_every_previous_attempt():
    first = run(work={**run()["work"], "retro": build(RAW, run(), before="0.97", after="0.95")})
    h = child_handoff(first)
    assert h["hypothesis"].startswith("누수") and [p["id"] for p in h["previous"]] == ["a1b2c3d4e5f6"]
    assert h["previous"][0]["changes"] == ["Deployment demo/demo-app memory 24Mi → 48Mi"] and h["previous"][0]["pr_number"] == 12
    second = run(id="b1b2c3d4e5f6", handoff=h, work={**first["work"]})
    assert [p["id"] for p in child_handoff(second)["previous"]] == ["a1b2c3d4e5f6", "b1b2c3d4e5f6"]
    assert child_handoff(run()) is None  # 분석이 없으면 없다


def test_prompt_has_the_facts_and_previous_attempts():
    h = {**H, "previous": [{"id": "x", "hypothesis": "예전 가설"}]}
    text = prompt(run(handoff=h), "0.97", "0.95", [fact("k8s__get_events demo", "OOMKilled")], lambda t: t)
    assert "예전 가설" in text and "수정 전: 0.97" in text and "OOMKilled" in text and "memory: 48Mi" in text


def test_rework_button_only_with_a_next_handoff_and_reworks_left():
    plain = run()
    assert progress.buttons_for(plain) == ("act_fix_reverify", "act_fix_revert", "act_fix_discard")
    analysed = run(work={**plain["work"], "retro": build(RAW, run(), before="", after="")})
    assert progress.buttons_for(analysed) == ("act_fix_reverify", "act_fix_rework", "act_fix_revert", "act_fix_discard")
    used_up = {**analysed, "handoff": {**H, "previous": [{"id": "a"}, {"id": "b"}]}}
    assert progress.buttons_for(used_up) == ("act_fix_reverify", "act_fix_revert", "act_fix_discard")
    v = progress.retro_view(analysed)
    assert v["cause_label"] == "원인 가설이 틀림" and v["recommend_label"].startswith("지금 변경을 물리고") and v["can_rework"] and v["rework_left"] == 2
    assert progress.retro_view(plain) is None
    ev = progress.event({**analysed, "place": {"channel": "C0CLECWG67R", "ts": "1.1"}})
    assert [b["action_id"] for b in ev["buttons"]][:2] == ["act_fix_reverify", "act_fix_rework"] and ev["retro"]["cause"] == "hypothesis_wrong"


def test_analysis_moves_and_overdue():
    assert progress.can("verifying", "analyzing") and progress.can("analyzing", "not_improved") and not progress.can("verifying", "not_improved")
    assert progress.can("not_improved", "reworked") and "reworked" in progress.TERMINAL
    assert progress.on_overdue("analyzing") == "not_improved"
