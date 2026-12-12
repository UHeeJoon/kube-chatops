"""Slack → n8n 넘기기의 규칙 (main 의 _forward·on_action 이 쓴다). Slack·설정 없이 시험할 수 있게 따로 둔다."""

from __future__ import annotations

# 링크 버튼의 action_id (n8n·알림 함수가 url 과 함께 붙인다). Slack 이 주소를 열어 주므로 n8n 에 넘기지 않는다
LINK_IDS = {"mlops_link", "policy_link"}


def is_link(action_id: str) -> bool:
    return action_id in LINK_IDS or action_id.startswith("alert_")


def delays(total: float) -> list[float]:
    """다시 넘기기 전에 기다릴 시간들: 1, 2, 4, 8, 15, 15 ... 초, 합이 total 을 넘지 않게.

    n8n 은 Recreate 라 배포 때 1~2분 내려간다. 90초면 보통의 재시작을 덮는다.
    """
    out: list[float] = []
    step = 1.0
    while sum(out) + step <= total:
        out.append(step)
        step = min(step * 2, 15.0)
    return out
