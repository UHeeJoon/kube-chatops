"""사건 보고를 런북 검색 서버에 넣을 때 응답에 따라 지울지 남길지."""

import asyncio

import pytest

try:
    import httpx2
    from pydantic import SecretStr

    from app import main
except Exception:  # noqa: BLE001 — 서비스 의존성이 없으면 건너뛴다
    main = None
pytestmark = pytest.mark.skipif(main is None, reason="agent 의존성 없음")


class Queue:
    def __init__(self):
        self.done = []

    async def index_done(self, source):
        self.done.append(source)


def _send(monkeypatch, handler):
    real = httpx2.AsyncClient
    monkeypatch.setattr(main.httpx2, "AsyncClient", lambda **kw: real(transport=httpx2.MockTransport(handler), **kw))
    monkeypatch.setattr(main.settings, "runbook_ingest_url", "http://runbook/ingest")
    monkeypatch.setattr(main.settings, "mcp_token_runbook", SecretStr("t"))
    q = Queue()
    return asyncio.run(main._index(q, {"source": "incident/1/report/1"})), q.done


@pytest.mark.parametrize("status, finished", [(200, True), (400, True), (401, False), (500, False), (503, False)])
def test_only_a_final_answer_leaves_the_queue(monkeypatch, status, finished):
    ok, done = _send(monkeypatch, lambda req: httpx2.Response(status, json={}))
    assert ok is finished and bool(done) is finished


def test_unreachable_server_keeps_the_report(monkeypatch):
    def down(req):
        raise httpx2.ConnectError("down")

    assert _send(monkeypatch, down) == (False, [])
