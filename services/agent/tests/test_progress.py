"""수정안 진행기의 상태 표 (app/progress.py)."""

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
