"""인계서 도구가 든 요청을 API 가 400 으로 거절했을 때: 빼면 되는 경우에만 끈다."""

import asyncio
from types import SimpleNamespace

import pytest

try:
    import anthropic
    import httpx

    from app import graph as g
except ImportError:  # 순수 함수만 시험하는 환경
    g = None

pytestmark = pytest.mark.skipif(g is None, reason="agent 의존성 없음")
WITH = "안내 + 인계서"


def _bad():
    return anthropic.BadRequestError("bad", response=httpx.Response(400, request=httpx.Request("POST", "http://x")), body=None)


def _setup(monkeypatch, llm):
    monkeypatch.setattr(g, "EXTRA_TOOLS", [g._handoff.HANDOFF_TOOL])
    monkeypatch.setattr(g, "SYSTEM_TEXT", WITH)
    monkeypatch.setattr(g, "_llm", llm)
    runtime = SimpleNamespace(context=SimpleNamespace(toolbox=SimpleNamespace(tools=[]), usage=SimpleNamespace(cost_usd=0.0)))
    return lambda: g.investigate({"messages": [{"role": "user", "content": "q"}], "model": "m", "effort": "low"}, runtime)


def _ok():
    return SimpleNamespace(content=[SimpleNamespace(to_dict=lambda: {"type": "text", "text": "답"})], stop_reason="end_turn")


def _has_handoff(kw):
    return any(t["name"] == g.HANDOFF for t in kw["tools"])


def test_turned_off_when_the_request_passes_without_it(monkeypatch):
    sent = []

    async def llm(ctx, endpoint, **kw):
        sent.append((_has_handoff(kw), kw["system"][0]["text"]))
        if _has_handoff(kw):
            raise _bad()
        return _ok()

    asyncio.run(_setup(monkeypatch, llm)())
    assert sent == [(True, WITH), (False, g.INVESTIGATE_SYSTEM)]  # 안내 글도 함께 뺀다
    assert g.EXTRA_TOOLS == [] and g.SYSTEM_TEXT == g.INVESTIGATE_SYSTEM


def test_kept_when_the_conversation_itself_is_rejected(monkeypatch):
    async def llm(ctx, endpoint, **kw):
        raise _bad()

    with pytest.raises(anthropic.BadRequestError):
        asyncio.run(_setup(monkeypatch, llm)())
    assert g.EXTRA_TOOLS and g.SYSTEM_TEXT == WITH


def test_two_investigations_rejected_together_both_go_on(monkeypatch):
    async def llm(ctx, endpoint, **kw):
        n = llm.n = getattr(llm, "n", 0) + 1
        await asyncio.sleep(0.02 if n == 2 else 0)
        if _has_handoff(kw):
            raise _bad()
        return _ok()

    run = _setup(monkeypatch, llm)

    async def both():
        return await asyncio.gather(run(), run())

    assert all(r["messages"] for r in asyncio.run(both()))
