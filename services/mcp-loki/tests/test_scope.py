"""mcp-loki: 모든 도구가 허용 네임스페이스 밖을 거절하고, 입력이 LogQL 선택자를 벗어나지 못한다."""

import asyncio

import pytest
from mcp_common import ToolInputError
from mcp_common.testing import Blocked, assert_tools_scoped

from app import main

UNSCOPED = {
    "security_events": "네임스페이스를 받지 않는다. SECURITY_NAMESPACE(demo) 고정이고 결과도 그 값으로 다시 거른다 (아래 시험)",
    "waf_blocks": "네임스페이스를 받지 않는다. WAF_SELECTOR(demo 의 waf 컨테이너) 고정",
    "runtime_judgements": "네임스페이스를 받지 않는다. 판단기 로그에서 세션 네임스페이스가 SECURITY_NAMESPACE(demo) 인 줄만 (아래 시험)",
}


@pytest.fixture(autouse=True)
def no_backend(monkeypatch):
    monkeypatch.setattr(main, "http", Blocked("http"))


def test_every_tool_is_scoped_or_reviewed():
    checked = asyncio.run(assert_tools_scoped(main, UNSCOPED))
    assert checked == ["error_summary", "search_logs"]


def test_fixed_selectors_stay_in_demo():
    assert main.SECURITY_NAMESPACE == "demo"
    assert main.WAF_SELECTOR.startswith('{namespace="demo"')
    assert main.TETRAGON_SELECTOR == '{namespace="kube-system", container="export-stdout"}'


@pytest.mark.parametrize("service", ['demo-app"} or {namespace="kube-system', "demo-app.*", "a|b", "Demo", "-x", 'x",namespace="kube-system'])
def test_service_cannot_break_selector(service):
    with pytest.raises(ToolInputError):
        main._selector("demo", service)


def test_contains_is_quoted():
    """contains 는 줄 필터 문자열로만 들어간다: 따옴표를 넣어도 선택자나 새 단계를 만들지 못한다."""
    q = main._quote('x" | json | namespace="kube-system')
    assert q.startswith('"') and q.endswith('"') and '\\"' in q
    assert main._selector("demo", "demo-app") == '{namespace="demo", pod=~"demo-app-[a-z0-9]+(-[a-z0-9]+)?"}'


@pytest.mark.parametrize("pod", ['x"} |= "', "a b", "Pod", 'x","namespace":"kube-system'])
def test_security_events_pod_is_validated(pod):
    out = asyncio.run(main.security_events(pod=pod))
    assert out.startswith("입력 오류"), out[:200]


def test_runtime_judgements_keeps_demo_only(monkeypatch):
    """판단기 로그에는 모든 네임스페이스의 세션이 있다: demo 의 것만 돌려준다. pod 는 줄 필터를 벗어나지 못한다."""
    import json

    seen = {}

    async def fake_get(path, params):
        seen["query"] = params["query"]
        rows = [
            {"step": "flagged", "namespace": "demo", "pod": "attack-lab-python-1", "workload": "attack-lab-python", "entry": "rce", "level": "critical",
             "score": 1.0, "flaggedAt": "2026-12-05T14:38:35Z", "id": "s1", "reasons": [{"code": "signal", "score": 0.5, "text": "kill", "match": "kill"}],
             "commands": ["sleep 300 & kill -9 $p"], "securityTest": True},
            {"step": "updated", "updatedAt": "2026-12-05T14:40:00Z", "namespace": "demo", "pod": "attack-lab-python-1", "workload": "attack-lab-python", "entry": "rce",
             "level": "critical", "score": 1.0, "flaggedAt": "2026-12-05T14:38:35Z", "id": "s1",
             "reasons": [{"code": "signal", "score": 0.5, "text": "kill", "match": "kill"}, {"code": "history", "score": 0.5, "text": "기록", "match": "history -c"}],
             "commands": ["sleep 300 & kill -9 $p", "history -c"], "securityTest": True},
            {"step": "flagged", "namespace": "kube-system", "pod": "x", "level": "critical", "score": 1.0, "flaggedAt": "2026-12-05T14:39:00Z"},
        ]
        return {"result": [{"stream": {}, "values": [["1", json.dumps(r)] for r in rows]}]}

    monkeypatch.setattr(main, "_get", fake_get)
    out = json.loads(asyncio.run(main.runtime_judgements(minutes=60)))
    assert out["total"] == 1 and out["recent"][0]["pod"] == "attack-lab-python-1" and out["by_pod"][0]["codes"] == ["history", "signal"] and len(out["recent"][0]["commands"]) == 2
    assert seen["query"].startswith(main.JUDGE_SELECTOR) and '"namespace\\": \\"demo\\"' in seen["query"]
    seen.clear()
    asyncio.run(main.runtime_judgements(pod='x" |= "y'))  # 입력 오류는 도구 결과 글로 돌아간다 (instrumented)
    assert "query" not in seen
