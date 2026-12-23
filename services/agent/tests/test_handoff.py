"""조사 → 수정 인계서 검사 (app/handoff.py)."""

from app import handoff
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


def test_handoff_is_a_separate_non_strict_tool():
    from app.handoff import HANDOFF_TOOL
    from app.prompts import REPORT_TOOL

    assert "handoff" not in REPORT_TOOL["input_schema"]["properties"]  # 보고서 도구(strict)는 그대로
    assert not HANDOFF_TOOL.get("strict")  # strict 문법이 커지면 MCP 도구와 함께 400 (12-13)
    assert set(HANDOFF_TOOL["input_schema"]["required"]) == set(HANDOFF_TOOL["input_schema"]["properties"])


def test_from_page_takes_only_a_checked_config_handoff():
    raw = {"category": "config", "targets": [{"kind": "Deployment", "namespace": "shop", "name": "web"}],
           "hypothesis": "CPU 요청 2 → 800m (24시간 p95 + 20%)", "evidence": [{"source": "kubescope", "summary": "p95 0.6 코어", "at": "05:30"}],
           "frames": [], "done_when": {"language": "promql", "query": 'sum(kube_pod_container_resource_requests{namespace="shop",resource="cpu"})', "op": "<=", "threshold": 0.84, "window": "30m"}}
    h = handoff.from_page(raw)
    assert h and h["targets"] == raw["targets"] and h["done_when"]["threshold"] == 0.84
    assert handoff.from_page({**raw, "category": "backend"}) is None  # 화면에서는 설정만
    assert handoff.from_page({**raw, "done_when": None}) is None  # 반영 확인 기준이 없으면 끝을 판정할 수 없다
    assert handoff.from_page({**raw, "targets": [{"kind": "Deployment", "namespace": "shop", "name": "../x"}]}) is None
    assert handoff.from_page("x") is None

