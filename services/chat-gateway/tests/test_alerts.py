"""플랫폼 알림 → Slack 글. 틀은 하나, 칸은 ① 어노테이션 ② 묶음·사전 ③ 영어 요약 순서로 채운다."""

import json
from datetime import datetime, timezone

from app import alerts

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def group(status="firing", alerts_=None, **labels):
    base = {"alertname": "KubeStatefulSetReplicasMismatch", "severity": "warning", "namespace": "storage", "statefulset": "redis-node"} | labels
    return {"status": status, "groupKey": "{}:{alertname=\"x\"}", "alerts": alerts_ or [
        {"status": status, "labels": base, "fingerprint": "f1",
         "annotations": {"summary": "StatefulSet has not matched the expected number of replicas.",
                         "description": "StatefulSet storage/redis-node has not matched the expected number of replicas for longer than 15 minutes.",
                         "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubestatefulsetreplicasmismatch"},
         "startsAt": "2026-12-10T10:12:00Z", "endsAt": "2026-12-10T11:10:00Z" if status == "resolved" else "0001-01-01T00:00:00Z"}]}


def text_of(msg):
    return json.dumps(msg["blocks"], ensure_ascii=False)


def test_default_rule_gets_korean_title_and_family_sentences():
    m = alerts.render(group(), grafana_url="https://grafana.example", now=NOW)
    head = m["blocks"][0]["text"]["text"]
    assert head == ":large_orange_circle: *경고 · StatefulSet storage/redis-node: 15분 넘게 원하는 수만큼 뜨지 않음*"
    t = text_of(m)
    assert "*영향:* DB·저장소면 복제가 줄어" in t and "*할 일:* 뜨지 못한 파드의 이벤트" in t
    assert "12월 10일 19:12 · 1시간 48분째" in t
    assert "`KubeStatefulSetReplicasMismatch` · 워크로드 · 원문과 확인 명령은 스레드에" in t
    assert "대응 문서" in t and "search=KubeStatefulSetReplicasMismatch" in t
    assert "warning" not in head


def test_resolved_changes_head_and_drops_actions():
    m = alerts.render(group("resolved"), now=NOW)
    assert m["blocks"][0]["text"]["text"].startswith(":large_green_circle: *해소 · StatefulSet storage/redis-node: 15분 넘게 원하는 수만큼 뜨지 않음 · 20:10 해소 (58분)")
    assert not any(b["type"] == "actions" for b in m["blocks"]) and "할 일" not in text_of(m)
    assert "58분 동안 이어졌습니다" in alerts.thread_note(group("resolved"), NOW)


def test_our_rule_annotations_fill_the_slots():
    g = group(alerts_=[{"status": "firing", "fingerprint": "a", "startsAt": "2026-12-10T05:03:00Z",
                        "labels": {"alertname": "AiopsBudgetNearLimit", "severity": "warning", "namespace": "aiops"},
                        "annotations": {"title": "오늘 LLM 예산의 84% 를 썼습니다", "impact": "다 쓰면 자정까지 AI 조사가 멈춥니다.",
                                        "action": "같은 알림이 반복되는지 사건 목록에서 확인", "value": "$4.21 / 하루 $5",
                                        "description": "예산을 다 쓰면 자정까지 조사가 멈춘다."}}])
    m = alerts.render(g, now=NOW)
    t = text_of(m)
    assert m["blocks"][0]["text"]["text"] == ":large_orange_circle: *경고 · 오늘 LLM 예산의 84% 를 썼습니다 (aiops)*"
    assert "*영향:* 다 쓰면 자정까지" in t and "*할 일:* 같은 알림이" in t and "*지금 값*\\n$4.21 / 하루 $5" in t
    assert "시시점" not in t and "예산을 다 쓰면 자정까지 조사가 멈춘다" not in t  # 설명은 스레드로


def test_unknown_rule_keeps_frame_with_english_summary():
    g = group(alerts_=[{"status": "firing", "fingerprint": "a", "startsAt": "2026-12-10T11:00:00Z",
                        "labels": {"alertname": "SomethingNew", "severity": "critical", "namespace": "x"},
                        "annotations": {"summary": "Something is broken."}}])
    m = alerts.render(g, now=NOW)
    t = text_of(m)
    assert m["blocks"][0]["text"]["text"].startswith(":red_circle: *장애 · SomethingNew")
    assert "*할 일:* 대응 문서 확인" in t and "Something is broken." in t and "아직 한국어 설명이 없는 알림" in t


def test_many_targets_listed_up_to_three():
    pods = [{"status": "firing", "fingerprint": str(i), "startsAt": "2026-12-10T11:00:00Z",
             "labels": {"alertname": "KubePodCrashLooping", "severity": "warning", "namespace": "demo", "pod": f"p{i}"},
             "annotations": {"summary": "Pod is crash looping."}} for i in range(5)]
    m = alerts.render(group(alerts_=pods), now=NOW)
    assert "계속 재시작됨 (CrashLoopBackOff) · 파드 demo/p0, 파드 demo/p1, 파드 demo/p2 외 2개" in m["blocks"][0]["text"]["text"]


def test_labels_cannot_inject_slack_markup():
    g = group(alerts_=[{"status": "firing", "fingerprint": "a", "startsAt": "2026-12-10T11:00:00Z",
                        "labels": {"alertname": "KubePodNotReady", "severity": "warning", "namespace": "demo", "pod": "<!channel>*x*"},
                        "annotations": {}}])
    t = text_of(alerts.render(g, now=NOW))
    assert "<!channel>" not in t and "&lt;!channel&gt;" in t


def test_details_go_to_thread_with_labels():
    d = alerts.details(group())
    assert d.startswith("*자세히*") and "has not matched" in d and "statefulset" not in d.split("\n")[0]
    assert "namespace=`storage`" in d
    assert alerts.details({"alerts": [{"labels": {}, "annotations": {}}]}) == ""


def test_value_splits_into_evidence_fields():
    assert alerts.value_fields("위험도: 0.92 / 1 (0.8 이상 위험)\n한 일: 둘러보기, 비밀 읽기") == [
        ("위험도", "0.92 / 1 (0.8 이상 위험)"), ("한 일", "둘러보기, 비밀 읽기")]
    assert alerts.value_fields("쓴 금액: $4.21 (하루 한도 $5) | 남은 시간: 자정까지 9시간")[1] == ("남은 시간", "자정까지 9시간")
    # 이름이 없거나 시각처럼 보이면 "지금 값" 한 칸
    assert alerts.value_fields("$4.21 / 하루 $5") == [("지금 값", "$4.21 / 하루 $5")]
    assert alerts.value_fields("18:17 부터 3회") == [("지금 값", "18:17 부터 3회")]
    assert len(alerts.value_fields("a: 1 | b: 2 | c: 3 | d: 4 | e: 5")) == 4
    assert alerts.value_fields("") == []


def windowed(status="firing"):
    return {"status": status, "groupKey": "w", "alerts": [{"status": status, "fingerprint": "w1",
            "labels": {"alertname": "AiopsSlackForwardFailing", "severity": "warning"},
            "annotations": {"title": "Slack 멘션·버튼을 n8n 으로 넘기지 못함 (15분에 3건)", "impact": "봇에게 한 질문과 누른 버튼이 처리되지 않습니다.",
                            "action": "n8n 이 떠 있는지, chat-gateway 로그를 확인", "window": "15m",
                            "description": "멘션이나 버튼 클릭이 처리되지 않았다. n8n 상태와 chat-gateway 로그를 본다."},
            "startsAt": "2026-12-12T10:35:00Z", "endsAt": "2026-12-12T10:50:00Z" if status == "resolved" else "0001-01-01T00:00:00Z"}]}


def test_own_rule_has_no_thread_details_and_tail_does_not_promise_one():
    assert alerts.details(windowed()) == ""
    g = windowed()
    g["alerts"][0]["annotations"]["description"] = "확인 명령: kubectl -n aiops logs deploy/chat-gateway"
    assert "kubectl -n aiops logs" in alerts.details(g)
    tail = alerts.render(windowed(), now=NOW)["blocks"][-1]["elements"][0]["text"]
    assert "스레드에" not in tail


def test_windowed_count_alert_does_not_claim_duration():
    m = alerts.render(windowed("resolved"), now=NOW)
    assert m["blocks"][0]["text"]["text"].endswith("· 19:50 해소*")
    note = alerts.thread_note(windowed("resolved"), now=NOW)
    assert note == ":large_green_circle: 12월 12일 19:50 해소 · 15분 동안 새로 생기지 않았습니다"
    assert "이어졌습니다" not in note


def test_own_rule_lists_targets_only_when_head_cannot_show_them():
    many = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "X", "namespace": "demo", "pod": f"p{i}"},
                                            "annotations": {"title": "t", "description": "d"}} for i in range(5)]}
    d = alerts.details(many)
    assert d.startswith("*자세히*") and "파드 demo/p4" in d and "• d" not in d
