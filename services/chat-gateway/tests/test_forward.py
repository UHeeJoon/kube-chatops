"""n8n 넘기기: 재시작 동안 다시 넘기는 간격, 링크 버튼 거르기."""

from app import forward


def test_delays_cover_restart_without_exceeding_total():
    d = forward.delays(90)
    assert d[:5] == [1, 2, 4, 8, 15] and max(d) == 15
    assert 75 <= sum(d) <= 90
    assert forward.delays(0) == []


def test_link_buttons_are_not_forwarded():
    for aid in ("alert_runbook", "alert_kubescope", "alert_grafana", "mlops_link", "policy_link"):
        assert forward.is_link(aid)
    for aid in ("sec_delete_pod", "act_restart", "mlops_retrain", "policy_approve"):
        assert not forward.is_link(aid)
