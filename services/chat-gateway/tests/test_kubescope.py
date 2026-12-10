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


def test_actions_names_and_payload_key():
    from app.kubescope import Meta, actions, names, origin, payload, rename, update
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "*원인* 누수"}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "act_restart", "value": "p-1", "text": {"type": "plain_text", "text": "재시작 승인"},
             "confirm": {"title": {"type": "plain_text", "text": "restart demo/demo-app"}, "text": {"type": "mrkdwn", "text": "`demo/demo-app` 파드를"},
                         "confirm": {"type": "plain_text", "text": "실행"}}},
            {"type": "button", "action_id": "sec_delete_pod", "value": "demo/p", "style": "danger", "text": {"type": "plain_text", "text": "격리 파드 삭제"}},
            {"type": "button", "action_id": "evil", "value": "x", "text": {"type": "plain_text", "text": "나쁜"}},
        ]},
    ]
    a = actions(blocks)
    assert [x["id"] for x in a] == ["act_restart", "sec_delete_pod"]
    assert a[0]["confirm"] == {"title": "restart demo/demo-app", "text": "`demo/demo-app` 파드를", "ok": "실행"} and a[1]["style"] == "danger"
    where = origin("C1", "171.2", "171.1", "t", blocks)
    p = payload(Meta(title="조사 결과"), "t", blocks, key="171.2", where=where)
    assert p["key"] == "171.2" and len(p["actions"]) == 2 and p["origin"]["thread"] == "171.1"
    assert "key" not in payload(Meta(kind="answer", title="x"), "t", blocks, key="1")
    u = update("171.2", "t", blocks[:1], where)
    assert u["update_only"] and u["actions"] == []
    uid = "00000000-0000-0000-0000-000000000001"
    assert names(f":white_check_mark: 재시작 · <@kubescope:{uid}> 승인", {uid: "김서연"}) == ":white_check_mark: 재시작 · *김서연* (KubeScope) 승인"
    assert rename([{"text": {"text": f"<@kubescope:{uid}>"}}], {})[0]["text"]["text"] == "*KubeScope 사용자* (KubeScope)"
    assert names("<@U0B330BGTJA> 승인", {uid: "x"}) == "<@U0B330BGTJA> 승인"


def test_slack_autolinks_stay_text():
    from app.kubescope import plain
    text, links = plain("보호 대상(`<http://kube-chatops.io/runtime-guard|kube-chatops.io/runtime-guard>: enforce`) · <https://scope.example/x|사건 보기>")
    assert "kube-chatops.io/runtime-guard: enforce" in text and links == [{"label": "사건 보기", "url": "https://scope.example/x"}]


def test_policy_buttons_pass_but_links_and_long_values_do_not():
    from app.kubescope import actions
    value = '{"i":"e3d669c0ab85","t":"exec-deny","v":["base64"]}'
    blocks = [{"type": "actions", "elements": [
        {"type": "button", "style": "primary", "action_id": "policy_approve", "value": value, "text": {"type": "plain_text", "text": "차단으로 PR"}},
        {"type": "button", "action_id": "policy_ignore", "value": value, "text": {"type": "plain_text", "text": "무시"}},
        {"type": "button", "action_id": "policy_link", "url": "https://mlflow/#/experiments", "text": {"type": "plain_text", "text": "MLflow"}},
        {"type": "button", "action_id": "policy_approve", "value": "x" * 501, "text": {"type": "plain_text", "text": "너무 김"}},
    ]}]
    a = actions(blocks)
    assert [x["id"] for x in a] == ["policy_approve", "policy_ignore"] and a[0]["value"] == value and a[0]["style"] == "primary"


def test_run_of_cleans_and_answer_carries_it():
    from app.kubescope import answer, run_of

    assert run_of(None) is None and run_of({"run": "x"}) is None
    run = run_of({"run": {"result": "answer", "seconds": "12.5", "cost_usd": 0.0123, "llm_calls": 3, "tool_calls": 2, "model": "m",
                          "tools": [{"tool": "k8s__get_events", "args": {"namespace": "demo"}, "status": "ok", "ms": 80}, "junk"],
                          "denied": ["loki__search_logs"], "extra": "dropped"}})
    assert run["seconds"] == 12.5 and run["llm_calls"] == 3 and len(run["tools"]) == 1 and "extra" not in run
    assert answer(5, "k", "답", None, run)["run"]["tools"][0]["tool"] == "k8s__get_events"
    assert "run" not in answer(5, "k", "답", None)
    big = run_of({"run": {"tools": [{"tool": "t", "args": {"q": "x" * 2000}} for _ in range(50)]}})
    assert all(t["args"] == {} for t in big["tools"])


def test_status_emoji_and_fields_survive():
    from app.kubescope import body_text, plain
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": ":large_orange_circle: *경고* · x"}},
              {"type": "section", "fields": [{"type": "mrkdwn", "text": "*지금 값*\n2/3"}, {"type": "mrkdwn", "text": "*시작*\n12월 10일 21:10"}]},
              {"type": "context", "elements": [{"type": "mrkdwn", "text": ":large_blue_circle: :x: :rocket: 끝"}]}]
    out, _ = plain(body_text("", blocks))
    assert out.startswith("🟠 경고 · x") and "지금 값: 2/3" in out and "시작: 12월 10일 21:10" in out and "🔵 ❌ 🚀 끝" in out
