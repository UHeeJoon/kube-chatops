import asyncio
import json

import httpx2
import pytest

from app import gateway


def test_non_get_calls_send_a_json_object(monkeypatch):
    # 게이트웨이는 GET 이 아닌 호출의 본문이 JSON 객체여야 받는다. 본문 없는 DELETE 는 400 이었다 (12-14 fix/ 브랜치가 안 지워짐).
    seen = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append((req.method, req.content))
        return httpx2.Response(204) if req.method == "DELETE" else httpx2.Response(200, json={})

    real = httpx2.AsyncClient
    monkeypatch.setattr(gateway.httpx2, "AsyncClient", lambda **kw: real(transport=httpx2.MockTransport(handler), **kw))
    gw = gateway.Gateway("http://gw", "t")
    asyncio.run(gw.github("DELETE", "workloads", "git/refs/heads/fix/0123456789ab"))
    asyncio.run(gw.github("GET", "workloads", "pulls/1"))
    assert seen[0][0] == "DELETE" and json.loads(seen[0][1]) == {}
    assert seen[1] == ("GET", b"")


def test_kubescope_fix_posts_the_snapshot(monkeypatch):
    seen = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append((req.method, req.url.path, json.loads(req.content), req.headers["authorization"]))
        return httpx2.Response(200, json={"ok": True, "sent": True})

    real = httpx2.AsyncClient
    monkeypatch.setattr(gateway.httpx2, "AsyncClient", lambda **kw: real(transport=httpx2.MockTransport(handler), **kw))
    assert asyncio.run(gateway.Gateway("http://gw", "t").kubescope_fix({"id": "0123456789ab"})) is True
    assert seen == [("POST", "/kubescope/fixes", {"id": "0123456789ab"}, "Bearer t")]


def test_connection_not_checked_yet_is_waited_for(monkeypatch):
    conns = {"a": {"role": "manifests", "agent": {"usable": True, "retry": False, "reason": None}},
             "b": {"role": "code", "agent": {"usable": False, "retry": False, "reason": "권한 없음"}}, "c": {}}
    real = httpx2.AsyncClient
    monkeypatch.setattr(gateway.httpx2, "AsyncClient", lambda **kw: real(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json={"connections": conns})), **kw))
    gw = gateway.Gateway("http://gw", "t")
    assert list(asyncio.run(gw.connections())) == ["a"]  # 막힌 이유가 정해진 연결만 뺀다
    conns["b"]["agent"] = {"usable": False, "retry": True, "reason": "GitHub 에 닿지 못했습니다"}
    with pytest.raises(gateway.Unavailable, match="b: GitHub"):
        asyncio.run(gw.connections())
