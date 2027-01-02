"""도구 결과 다듬기: 현지 시각, 깨지지 않게 줄이기."""

import json
from zoneinfo import ZoneInfo

from app.results import fit, localize

KST = ZoneInfo("Asia/Seoul")


def test_times_become_local_with_offset():
    raw = '{"active_at":"2026-12-11T16:00:00Z","at":"2026-12-11T09:55:00.123456Z","first_ts":1797000000,"last_ts": 1797000000123,"step_seconds":1797000000}'
    out = json.loads(localize(raw, KST))
    assert out["active_at"] == "2026-12-12T01:00:00+09:00"
    assert out["at"] == "2026-12-11T18:55:00.123456+09:00"
    assert out["first_ts"] == out["last_ts"] and out["first_ts"].endswith("+09:00")
    assert out["step_seconds"] == 1797000000


def test_log_lines_and_empty_times_are_left_as_they_are():
    line = json.dumps({"line": json.dumps({"time": "2026-12-11T16:00:00Z", "ts": 1797000000}), "zero": "0001-01-01T00:00:00Z", "text": "at 2026-12-11T16:00:00Z"})
    assert localize(line, ZoneInfo("America/New_York")) == line


def test_long_json_keeps_both_ends_and_stays_json():
    raw = json.dumps({"total": 200, "changes": [{"n": i, "note": "가" * 100} for i in range(200)]}, ensure_ascii=False)
    out = fit(raw, 6000)
    body, _, note = out.rpartition("\n")
    got = json.loads(body)
    assert len(out) <= 6000 and "줄임" in note and got["total"] == 200
    assert got["changes"][0]["n"] == 0 and got["changes"][-1]["n"] == 199
    assert any(isinstance(x, str) and "생략" in x for x in got["changes"])


def test_short_and_plain_text():
    assert fit("짧음", 10) == "짧음"
    assert fit("가" * 20, 10).startswith("가" * 10 + "\n...[뒤 10자 잘림")


def test_one_long_document_keeps_most_of_its_text():
    out = fit(json.dumps({"title": "런북", "content": "가" * 15000}, ensure_ascii=False), 12000)
    assert out.count("가") == 8000 and "7000자 생략" in out


def test_alert_text_counts_every_target_and_says_common_things_once():
    from app.results import alert_text

    common = {"alertname": "PodDown", "namespace": "shop"}
    alert = {"status": "firing", "total": 42, "commonLabels": common, "commonAnnotations": {"summary": "파드가 죽음"},
             "alerts": [{"labels": {**common, "pod": f"web-{i}"}, "annotations": {"summary": "파드가 죽음"}, "startsAt": "2027-01-02T05:00:00Z"} for i in range(30)]}
    got = json.loads(alert_text(alert, ZoneInfo("Asia/Seoul")))
    assert got["total"] == 42 and len(got["alerts"]) == 30
    assert got["alerts"][0] == {"startsAt": "2027-01-02T14:00:00+09:00", "labels": {"pod": "web-0"}}
    short = alert_text(alert, ZoneInfo("Asia/Seoul"), limit=900)
    assert len(short) <= 900 and '"status":"firing","total":42' in short
    assert json.loads(alert_text({}, ZoneInfo("Asia/Seoul")))["total"] == 0
