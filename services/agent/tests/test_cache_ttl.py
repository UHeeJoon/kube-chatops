import pytest

graph = pytest.importorskip("app.graph")

TOOLS = [{"name": "k8s__get"}, {"name": "submit_report"}]


def _ttl(blocks):
    return blocks[0]["cache_control"].get("ttl", "5m")


def test_system_cache_is_long_only_when_the_prefix_was_sent_within_an_hour(monkeypatch):
    monkeypatch.setattr(graph.settings, "system_cache_ttl", "auto")
    monkeypatch.setattr(graph, "_warm", {})
    # 처음 보내는 앞부분: 다시 읽힐지 모르니 5분 (쓰기 1.25배)
    assert _ttl(graph.system_blocks("m", TOOLS, now=0)) == "5m"
    # 한 시간 안에 같은 앞부분이 또 왔다: 몰려 오는 중이니 1시간
    assert _ttl(graph.system_blocks("m", TOOLS, now=600)) == "1h"
    # 한 시간 넘게 조용했다: 다시 5분
    assert _ttl(graph.system_blocks("m", TOOLS, now=600 + 3601)) == "5m"
    # 모델이나 도구 목록이 다르면 앞부분이 다르다
    assert _ttl(graph.system_blocks("other", TOOLS, now=4300)) == "5m"
    assert _ttl(graph.system_blocks("m", TOOLS[:1], now=4300)) == "5m"
    assert graph.system_blocks("m", TOOLS, now=4300)[0]["text"] == graph.SYSTEM_TEXT


def test_system_cache_fixed_setting(monkeypatch):
    monkeypatch.setattr(graph, "_warm", {})
    monkeypatch.setattr(graph.settings, "system_cache_ttl", "1h")
    assert _ttl(graph.system_blocks("m", TOOLS, now=0)) == "1h"
    monkeypatch.setattr(graph.settings, "system_cache_ttl", "5m")
    assert _ttl(graph.system_blocks("m", TOOLS, now=10)) == "5m"
