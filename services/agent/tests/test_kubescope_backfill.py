import asyncio

import pytest

main = pytest.importorskip("app.main")


class _Runs:
    def __init__(self, runs):
        self.runs = runs

    async def recent(self):
        return self.runs


def _run(i, ts="1.2"):
    return {"id": f"{i:012x}", "state": "ready", "kind": "config", "place": {"channel": "C1", "ts": ts} if ts else {}, "handoff": {}, "work": {}, "history": []}


def test_backfill_sends_runs_with_a_place_and_keeps_going(monkeypatch):
    sent = []

    class Gw:
        def __init__(self, *a):
            pass

        async def kubescope_fix(self, fix):
            if fix["id"] == f"{2:012x}":
                raise main.GatewayDenied("bad")
            sent.append(fix["id"])
            return True

    monkeypatch.setattr(main, "Gateway", Gw)
    monkeypatch.setattr(main.settings, "agent_repo_token", main.settings.api_token)
    # 진행 글이 없는 것은 건너뛰고, 하나가 거절돼도 나머지는 보낸다
    n = asyncio.run(main._kubescope_backfill(_Runs([_run(1), _run(2), _run(3, ts=""), _run(4)])))
    assert n == 2 and sent == [f"{1:012x}", f"{4:012x}"]


def test_backfill_stops_when_gateway_is_down(monkeypatch):
    calls = []

    class Gw:
        def __init__(self, *a):
            pass

        async def kubescope_fix(self, fix):
            calls.append(fix["id"])
            raise main.GatewayUnavailable("down")

    monkeypatch.setattr(main, "Gateway", Gw)
    monkeypatch.setattr(main.settings, "agent_repo_token", main.settings.api_token)
    assert asyncio.run(main._kubescope_backfill(_Runs([_run(1), _run(2)]))) == 0
    assert len(calls) == 1
