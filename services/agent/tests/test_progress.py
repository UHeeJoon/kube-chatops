"""수정안 진행기의 상태 표 (app/progress.py)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import progress as pg

T0 = datetime(2026, 12, 13, tzinfo=timezone.utc)


def test_every_state_that_can_time_out_has_a_way_out():
    for name, st in pg.STATES.items():
        if st.limit is None:
            continue
        dst = pg.on_overdue(name)
        assert dst is None or pg.can(name, dst), (name, dst)


def test_every_running_state_can_stop_and_buttons_lead_somewhere_allowed():
    for name in pg.STATES:
        if name in pg.TERMINAL or name in ("ready", "file_changed", "not_improved"):
            continue
        assert pg.can(name, "stopped") and pg.can(name, "failed"), name
    for action, srcs in pg.BUTTON_FROM.items():
        for s in srcs:
            assert pg.can(s, pg.BUTTON_TO[action]), (s, action)


def test_reverify_judges_again_from_not_improved_only():
    assert pg.BUTTON_TO["act_fix_reverify"] == "verifying" and pg.BUTTON_FROM["act_fix_reverify"] == {"not_improved"}
    assert pg.can("not_improved", "verifying") and not pg.can("verified", "verifying")
    assert pg.buttons_for({"state": "not_improved", "work": {}, "handoff": {}})[0] == "act_fix_reverify"
    assert len(pg.STATES["not_improved"].buttons) <= 4  # KubeScope 가 받는 수정안 버튼 수


def test_moves_outside_the_table_are_refused():
    assert not pg.can("queued", "pr_open")  # 검사를 건너뛰고 PR 로 갈 수 없다
    assert not pg.can("verified", "queued")
    with pytest.raises(pg.Bad):
        pg.check("writing", "merged")


def test_overdue_waits_for_people_end_as_expired_and_pr_only_reminds():
    assert pg.overdue("waiting_ci", T0, T0 + timedelta(minutes=46))
    assert not pg.overdue("waiting_ci", T0, T0 + timedelta(minutes=44))
    assert pg.on_overdue("waiting_ci") == "failed"
    assert pg.on_overdue("ready") == "expired"
    assert pg.on_overdue("pr_open") is None
    assert pg.next_poll("waiting_ci") == 60 and pg.next_poll("ready") is None


def test_event_carries_only_the_id_on_buttons():
    ev = pg.event({"id": "0123456789ab", "state": "ready", "kind": "config", "attempts": 1, "place": {"channel": "C1", "ts": "1.2"}})
    assert ev["label"].startswith("준비됨") and not ev["terminal"]
    assert [(b["action_id"], b["value"]) for b in ev["buttons"]] == [("act_fix_pr", "0123456789ab"), ("act_fix_discard", "0123456789ab")]
    assert all(b["action_id"].startswith("act_") for b in ev["buttons"])  # KubeScope·gateway 의 버튼 허용 규칙 안


def test_checking_shows_discard_and_still_fails_on_overdue():
    # 쓴 직후부터 [버리기] 를 붙이지만, 검사 중의 제한 시간 넘김은 사람 기다림(만료)이 아니라 실패다
    for st in ("checking", "waiting_ci"):
        assert pg.STATES[st].buttons == ("act_fix_discard",)
        assert pg.can(st, "discarded") and st in pg.BUTTON_FROM["act_fix_discard"]
        assert pg.on_overdue(st) == "failed"
    assert "checking" not in pg.BUTTON_FROM["act_fix_pr"]


def test_kubescope_snapshot_names_ids_and_place():
    at = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    run = {"id": "0123456789ab", "state": "pr_open", "kind": "config", "attempts": 1, "incident_id": 812, "pr_number": 57,
           "place": {"channel": "C1", "ts": "1765872000.000500", "thread_ts": "1765871000.000100"},
           "handoff": {"targets": [{"kind": "StatefulSet", "namespace": "demo", "name": "loki"}], "hypothesis": "메모리 한도가 작다"},
           "work": {"reason": "한도를 2Gi 로", "changes": ["StatefulSet demo/loki · limits.memory 1Gi → 2Gi"], "impact": ["Pod 가 다시 뜸"]},
           "repo": "o/r", "path": "apps/loki/values.yaml", "branch": "fix/0123456789ab", "patch": "--- before\n+++ after\n@@ -3,1 +3,1 @@\n-a\n+b",
           "created_by": "kubescope:0d7f9c2e-1111-4222-8333-944455556666", "created_at": at,
           "history": [{"to": "queued", "by": "kubescope:0d7f9c2e-1111-4222-8333-944455556666"},
                       {"at": "2026-12-16T08:05:00+00:00", "from": "ready", "to": "pr_open", "note": "PR 올리기", "by": "U0123ABCD"},
                       {"at": "2026-12-16T08:06:00+00:00", "from": "pr_open", "to": "pr_open", "by": "<bad>"}]}
    ks = pg.event(run)["kubescope"]
    assert ks["place"] == "1765872000.000500" and ks["thread"] == "1765871000.000100" and ks["pr"] == 57 and ks["title"] == "StatefulSet demo/loki 설정 수정안"
    assert ks["history"][0] == {"at": at.isoformat(), "from": "", "to": "queued", "by": "kubescope:0d7f9c2e-1111-4222-8333-944455556666"}
    assert ks["history"][1]["by"] == "U0123ABCD" and "by" not in ks["history"][2]
    assert ks["diff"].splitlines() == ["# apps/loki/values.yaml 3번째 줄부터", "-a", "+b"]
    assert ks["created_at"] == at.isoformat()
    json.dumps(pg.event(run))  # n8n 에 그대로 보낼 수 있어야 한다 (datetime 없음)
    assert pg.kubescope({**run, "place": {"channel": "C1"}}) is None
    # Slack 채널은 Slack 모양일 때만, 버튼은 그 상태의 것
    # PR 을 올린 뒤에도 [버리기] 만 (PR 이 함께 닫힌다)
    assert ks["slack"] == "" and [a["id"] for a in ks["actions"]] == ["act_fix_discard"]
    ready = pg.kubescope({**run, "state": "ready", "place": {**run["place"], "channel": "C0123ABCD"}})
    assert ready["slack"] == "C0123ABCD"
    assert [(a["id"], a["value"], a["label"], a["style"]) for a in ready["actions"]] == [
        ("act_fix_pr", "0123456789ab", "PR 올리기", "primary"), ("act_fix_discard", "0123456789ab", "버리기", "")]
    assert ready["actions"][1]["confirm"] == {"title": "버리기", "text": "이 수정안과 fix 브랜치를 버립니다. 올린 PR 이 있으면 함께 닫힙니다.", "ok": "확인"}


def test_kubescope_report_carries_evidence_checks_and_verify_criterion():
    base = {"id": "0123456789ab", "kind": "config", "attempts": 1, "place": {"channel": "C1", "ts": "1.1"}, "created_at": datetime(2026, 12, 16, tzinfo=timezone.utc),
            "handoff": {"category": "config", "targets": [{"kind": "Deployment", "namespace": "demo", "name": "app"}], "hypothesis": "한도가 작다",
                        "evidence": [{"source": "k8s__get_events", "summary": "OOMKilled 6번", "at": "10:02"}, {"source": "x", "summary": ""}],
                        "frames": [], "done_when": {"language": "promql", "query": "sum(increase(r{namespace=\"demo\"}[10m]))", "op": "<", "threshold": 1, "window": "15m"}},
            "work": {"title": "demo-app 메모리 한도 올리기", "checks": ["lint", "kubeconform"], "verify_from": 1765872000.0,
                     "verify_before": "15분 동안 최댓값 6 (기준 < 1)", "verify_result": "15분 동안 최댓값 0 (기준 < 1)"},
            "history": [{"to": "checking"}, {"to": "waiting_ci"}, {"to": "ready"}, {"to": "pr_open"}]}
    ks = pg.kubescope({**base, "state": "verified"})
    assert ks["title"] == "demo-app 메모리 한도 올리기"
    r = ks["report"]
    assert r["subject"] == "Deployment demo/app" and r["category"] == "config"
    assert r["evidence"] == [{"source": "k8s__get_events", "summary": "OOMKilled 6번", "at": "10:02"}]  # 빈 근거는 뺀다
    assert [(c["name"], c["result"]) for c in r["checks"]] == [("렌더 · 서버 dry-run", "pass"), ("저장소 CI", "pass")]
    assert "lint, kubeconform" in r["checks"][1]["detail"]
    v = r["verify"]
    assert v["waitMinutes"] == 25 and v["before"].endswith("6 (기준 < 1)") and v["after"].endswith("0 (기준 < 1)")
    assert v["from"] == "2025-12-16T08:00:00+00:00"
    json.dumps(ks)
    # 검사 중이면 첫 검사가 도는 중, 코드 수정안은 재현 테스트부터
    running = pg.kubescope({**base, "state": "checking", "history": [{"to": "checking"}]})["report"]["checks"]
    assert [c["result"] for c in running] == ["running", "wait"]
    code = pg.kubescope({**base, "kind": "code", "state": "waiting_ci", "history": [{"to": "waiting_ci"}],
                         "work": {**base["work"], "tests": ["test_zero"], "phase": "fix", "repro": "실패 (재현됨)"}})["report"]["checks"]
    assert [(c["name"], c["result"]) for c in code] == [("재현 테스트", "pass"), ("고친 코드의 CI", "running")] and "test_zero" in code[0]["detail"]


def test_only_the_recommended_button_is_primary():
    """강조는 권하는 길 하나: 준비됨은 PR, 파일이 바뀌면 다시 만들기, 나아지지 않으면 분석의 권고."""
    def styles(state, retro=None):
        run = {"id": "0123456789ab", "state": state, "work": {"retro": retro} if retro else {}, "handoff": {}}
        return {b: s for b, s in pg.styled(run) if s}

    assert styles("ready") == {"act_fix_pr": "primary"}
    assert styles("file_changed") == {"act_fix_retry": "primary"}
    nxt = {"hypothesis": "색인 이름이 틀렸다"}
    assert styles("not_improved", {"cause": "hypothesis_wrong", "recommend": "undo", "next": nxt}) == {"act_fix_rework": "primary"}
    assert styles("not_improved", {"cause": "change_too_small", "recommend": "build_on", "next": nxt}) == {"act_fix_rework": "primary"}
    assert styles("not_improved", {"cause": "other", "recommend": "revert"}) == {"act_fix_revert": "primary"}
    # 다시 고치기를 권해도 다음 안이 없어 버튼이 없으면 아무것도 강조하지 않는다
    assert styles("not_improved", {"cause": "hypothesis_wrong", "recommend": "undo"}) == {}
    # 분석이 없거나 실패했으면 강조하지 않는다 (사람이 고른다)
    assert styles("not_improved") == {}
    assert styles("checking") == {}
    # Slack 과 KubeScope 에 같은 모양이 간다
    run = {"id": "0123456789ab", "state": "not_improved", "work": {"retro": {"cause": "other", "recommend": "revert"}}, "handoff": {}, "place": {}}
    assert {b["action_id"]: b["style"] for b in pg.event(run)["buttons"]}["act_fix_revert"] == "primary"
