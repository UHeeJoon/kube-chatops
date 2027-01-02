"""MCP 연결: 실제 MCP 서버를 띄워 여러 서버를 동시에 열고, 죽은 서버는 빼고, 끝나면 모두 닫는다."""

import asyncio
import contextlib
import socket
import time

import httpx2
import uvicorn
from mcp.server.mcpserver import MCPServer

from app import toolbox as tb

ALL = ("prometheus", "loki", "kubescope")


@contextlib.asynccontextmanager
async def _server():
    server = MCPServer("t")

    @server.tool()
    async def current_problems(namespace: str = "") -> str:
        """문제"""
        return '{"at":"2026-12-11T16:00:00Z","namespace":"%s"}' % namespace

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    run = uvicorn.Server(uvicorn.Config(server.streamable_http_app(stateless_http=True, json_response=True), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(run.serve())
    while not run.started:
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        run.should_exit = True
        await task


def _targets(monkeypatch, urls):
    monkeypatch.setattr(type(tb.settings), "mcp_targets", lambda self: {n: (u, "t") for n, u in urls.items()})


def test_dead_server_is_left_out_and_everything_is_closed(monkeypatch):
    made = []

    class Http(httpx2.AsyncClient):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    monkeypatch.setattr(tb.httpx2, "AsyncClient", Http)

    async def go():
        async with _server() as url:
            _targets(monkeypatch, {"kubescope": url, "loki": "http://127.0.0.1:9/mcp"})
            async with tb.Toolbox() as box:
                assert box.unavailable == ["loki"]
                assert [t["name"] for t in box.tools] == ["kubescope__current_problems"]
                both = await asyncio.gather(*(box.call("kubescope__current_problems", {"namespace": n}) for n in ("a", "b")))
            return both

    both = asyncio.run(go())
    assert [e for _, e in both] == [False, False]
    assert '"2026-12-12T01:00:00+09:00"' in both[0][0] and '"a"' in both[0][0] and '"b"' in both[1][0]
    assert len(made) == 2 and all(c.is_closed for c in made)


def test_hung_servers_are_waited_for_together(monkeypatch):
    monkeypatch.setattr(tb, "CONNECT_SECONDS", 0.5)

    async def go():
        hang = await asyncio.start_server(lambda r, w: asyncio.sleep(60), "127.0.0.1", 0)
        url = f"http://127.0.0.1:{hang.sockets[0].getsockname()[1]}/mcp"
        _targets(monkeypatch, {n: url for n in ALL})
        start = time.perf_counter()
        box = tb.Toolbox()
        try:
            await box.__aenter__()
            return box.unavailable, time.perf_counter() - start
        finally:
            await box.__aexit__()
            hang.close()

    names, took = asyncio.run(go())
    assert names == list(ALL) and took < 1.2


def test_dropped_call_is_tried_once_more(monkeypatch):
    monkeypatch.setattr(tb, "RETRY_AFTER", 0)

    class Flaky:
        def __init__(self, error, fails):
            self.error, self.fails, self.asked = error, fails, 0

        async def call_tool(self, tool, args):
            self.asked += 1
            if self.asked <= self.fails:
                raise self.error
            return type("R", (), {"content": [type("C", (), {"type": "text", "text": "{}"})()], "is_error": False})()

    async def ask(client):
        box = tb.Toolbox()
        box._clients["kubescope"] = client
        return (await box.call("kubescope__current_problems", {}))[1], client.asked

    assert asyncio.run(ask(Flaky(ConnectionError("x"), 1))) == (False, 2)
    assert asyncio.run(ask(Flaky(ConnectionError("x"), 9))) == (True, 2)
    assert asyncio.run(ask(Flaky(TimeoutError(), 9))) == (True, 1)
