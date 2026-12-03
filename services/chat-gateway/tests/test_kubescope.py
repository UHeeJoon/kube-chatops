from app.kubescope import Meta, payload, plain


def test_plain_links_mentions_emoji():
    text, links = plain(":lock: *격리* <@U123> 확인 <https://scope.ascode.click/inspect/p1|KubeScope> · <https://x.io/a> &lt;b&gt; :unknown_x:")
    assert text == "🔒 격리  확인 KubeScope · https://x.io/a <b>"
    assert links == [{"label": "KubeScope", "url": "https://scope.ascode.click/inspect/p1"}, {"label": "링크", "url": "https://x.io/a"}]


def test_payload_from_blocks_and_label_filter():
    meta = Meta(title=":red_circle: 장애 · 메모리 누수", thread="171.1", severity="critical",
                labels={"namespace": "demo", "alertname": "X", "bad-label": "v", "pod": "p" * 400})
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "*원인*\n• 누수"}}, {"type": "actions", "elements": []},
              {"type": "context", "elements": [{"type": "mrkdwn", "text": "도구 3회"}]}]
    p = payload(meta, "대체 글", blocks)
    assert p["title"] == "🔴 장애 · 메모리 누수"
    assert p["text"] == "원인\n• 누수\n\n도구 3회"
    assert "bad-label" not in p["labels"] and len(p["labels"]["pod"]) == 300
    assert p["kind"] == "bot" and p["thread"] == "171.1"


def test_payload_text_only():
    p = payload(Meta(title="처리했습니다"), "재시작했습니다", None)
    assert p["text"] == "재시작했습니다" and p["labels"] == {} and p["links"] == []


def test_meta_rejects_bad_kind():
    import pytest
    with pytest.raises(ValueError):
        Meta.model_validate({"kind": "question", "title": "x"})


def test_answer_key_roundtrip():
    import pytest
    from app.kubescope import answer, key_thread, new_key
    k = new_key("12")
    assert key_thread(k) == 12
    for bad in ("12.345", "ks-x-abc", "ks-12-zz", ""):
        with pytest.raises(ValueError):
            key_thread(bad)
    with pytest.raises(ValueError):
        new_key("171.1")  # Slack 스레드는 KubeScope 답이 아니다
    a = answer(12, k, "t", [{"type": "section", "text": {"type": "mrkdwn", "text": "*원인* <https://x/y|링크>\n둘째 줄"}}])
    assert a["reply_to"] == 12 and a["key"] == k and a["title"] == "원인 링크" and a["links"] == [{"label": "링크", "url": "https://x/y"}]
