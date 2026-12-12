"""조사 → 수정 인계서 검사 (app/handoff.py)."""

from app.handoff import build

GOOD = {
    "category": "config",
    "targets": [{"kind": "Deployment", "namespace": "demo", "name": "demo-app"}],
    "hypothesis": "평소 사용 870Mi 가 한도 1Gi 의 85%",
    "evidence": [{"source": "query_range", "summary": "메모리 870Mi, 한도 1Gi", "at": "03:10"}],
    "frames": [{"file": "app/main.py", "line": 10, "function": "f"}],
    "done_when": {"language": "promql", "query": "max(container_memory_working_set_bytes) / 1073741824", "op": "<", "threshold": 0.8, "window": "30m"},
}


def test_a_good_handoff_is_kept_and_config_drops_frames():
    h = build(GOOD, security=False)
    assert h["category"] == "config" and h["targets"][0]["name"] == "demo-app" and h["frames"] == []
    assert h["done_when"]["threshold"] == 0.8


def test_no_handoff_for_security_unknown_or_missing_pieces():
    assert build(GOOD, security=True) is None
    assert build({**GOOD, "category": "unknown"}, security=False) is None
    assert build({**GOOD, "targets": [{"kind": "Deployment", "namespace": "Demo!", "name": "x"}]}, security=False) is None
    assert build({**GOOD, "done_when": {**GOOD["done_when"], "window": "forever"}}, security=False) is None
    assert build(None, security=False) is None


def test_secrets_mails_and_ips_are_masked_and_paths_checked():
    raw = {**GOOD, "category": "backend",
           "hypothesis": "token=abcdefghijk 로 실패, 사용자 a.b@example.com, 10.0.0.12 에서",
           "frames": [{"file": "../etc/passwd", "line": 1, "function": "x"}, {"file": "app/db.py", "line": 42, "function": "Repo.get"}]}
    h = build(raw, security=False)
    assert "abcdefghijk" not in h["hypothesis"] and "example.com" not in h["hypothesis"] and "10.0.0.12" not in h["hypothesis"]
    assert h["frames"] == [{"file": "app/db.py", "line": 42, "function": "Repo.get"}]


def test_report_tool_gets_handoff_only_when_asked():
    from app.handoff import HANDOFF_SCHEMA
    from app.prompts import REPORT_TOOL, with_handoff

    assert "handoff" not in REPORT_TOOL["input_schema"]["properties"]  # 꺼져 있을 때의 도구는 그대로
    t = with_handoff(REPORT_TOOL, HANDOFF_SCHEMA)
    assert "handoff" in t["input_schema"]["required"] and t["strict"] is True
    assert "handoff" not in REPORT_TOOL["input_schema"]["required"]  # 원본을 바꾸지 않는다
