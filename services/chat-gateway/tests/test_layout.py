"""색 띠: 머리 아래를 심각도 색의 첨부로 감싸고, 버튼을 누르면 다시 블록 하나로 편다."""

from app import layout

HEAD = {"type": "section", "text": {"type": "mrkdwn", "text": ":red_circle: *공격 의심 · 파드 1개를 격리했습니다*"}}
BODY = {"type": "section", "text": {"type": "mrkdwn", "text": "*할 일:* 조사 결과 확인"}}
TAIL = {"type": "context", "elements": [{"type": "mrkdwn", "text": "`DemoWebshellRepeated`"}]}


def test_head_stays_on_top_and_rest_gets_color():
    blocks, atts = layout.to_slack([HEAD, BODY, TAIL])
    assert blocks == [HEAD]
    assert atts == [{"color": "#E01E5A", "blocks": [BODY, TAIL]}]


def test_plain_posts_are_left_alone():
    plain = [{"type": "section", "text": {"type": "mrkdwn", "text": "경과\n• 18:17 ..."}}, TAIL]
    assert layout.to_slack(plain) == (plain, [])
    assert layout.to_slack([HEAD]) == ([HEAD], [])
    assert layout.to_slack(None) == (None, [])


def test_round_trip_through_slack_message():
    blocks, atts = layout.to_slack([HEAD, BODY, TAIL])
    assert layout.from_slack({"blocks": blocks, "attachments": atts}) == [HEAD, BODY, TAIL]
    assert layout.from_slack({"blocks": [BODY]}) == [BODY]
    assert layout.from_slack(None) is None
