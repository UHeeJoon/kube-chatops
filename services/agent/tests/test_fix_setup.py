"""수정안의 바깥 수단(Argo CD·gateway·API)이 에이전트보다 늦게 떠도 이어지는지."""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

try:
    import anthropic
    import httpx

    from app import main
    from app import progress as pg
    from app.gateway import Unavailable
    from app.jobs import Defer
except Exception:  # noqa: BLE001 — 서비스 의존성이 없으면 건너뛴다
    main = None
pytestmark = pytest.mark.skipif(main is None, reason="agent 의존성 없음")
TOOLS = ("argo", "gw", "dry")


def _loop(monkeypatch, answers, handoff=None):
    """_fix_tools 가 answers 를 차례로 돌려줄 때 확인을 끝까지 돌린다."""
    left = list(answers)

    async def tools():
        return left.pop(0)

    async def ok():
        return None

    monkeypatch.setattr(main, "_fix_tools", tools)
    monkeypatch.setattr(main.g, "enable_handoff", handoff or ok)
    monkeypatch.setattr(main.settings, "fix_enabled", True)
    state = NS(fix_tools=None, fix_blocked="모름", fix_pending=True)

    async def go():
        await asyncio.wait_for(main._fix_setup_loop(state, asyncio.Event(), delay=0.001), 2)

    asyncio.run(go())
    return state, left


def test_checks_again_until_argocd_is_up(monkeypatch):
    state, _ = _loop(monkeypatch, [(None, "Argo CD 에 닿지 못했습니다", True)] * 2 + [(TOOLS, None, False)])
    assert (state.fix_tools, state.fix_blocked, state.fix_pending) == (TOOLS, None, False)


def test_wrong_setup_is_not_checked_again(monkeypatch):
    state, left = _loop(monkeypatch, [(None, "토큰 없음", False), (TOOLS, None, False)])
    assert state.fix_blocked == "토큰 없음" and not state.fix_pending and len(left) == 1


def test_api_outage_does_not_stop_the_agent(monkeypatch):
    calls = []

    async def handoff():
        calls.append(1)
        if len(calls) == 1:
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "http://x"))

    state, _ = _loop(monkeypatch, [(TOOLS, None, False)] * 2, handoff)
    assert state.fix_blocked is None and len(calls) == 2


def test_usage_limit_is_not_a_refusal_of_the_tool(monkeypatch):
    async def create(**_):
        raise anthropic.BadRequestError("You have reached your specified API usage limits",
                                        response=httpx.Response(400, request=httpx.Request("POST", "http://x")), body=None)

    monkeypatch.setattr(main.g, "client", NS(beta=NS(messages=NS(create=create))))
    with pytest.raises(anthropic.BadRequestError):
        asyncio.run(main.g.enable_handoff())


class Runs:
    def __init__(self, state):
        self.run = {"id": "0123456789ab", "state": state, "kind": "config", "connection": "c", "branch": "fix/0123456789ab", "path": "v.yaml", "base_sha": "s0",
                    "work": {"base_branch": "main"}, "history": []}
        self.pressed = []

    async def get(self, _):
        return self.run

    async def press(self, _, action, user):
        self.pressed.append(action)
        self.run = {**self.run, "state": pg.BUTTON_TO[action]}
        return 200, self.run

    async def move(self, _, dst, *, expect, **f):
        pg.check(expect, dst)
        self.run = {**self.run, "state": dst}
        return self.run


def test_waiting_fix_is_put_off_while_tools_are_unknown(monkeypatch):
    monkeypatch.setattr(main.settings, "fix_enabled", True)
    runs = Runs("deploying")
    with pytest.raises(Defer):
        asyncio.run(main._run_fix(NS(fixes=runs, fix_pending=True, fix_blocked="모름", fix_tools=None), runs.run["id"]))
    assert runs.run["state"] == "deploying"


def _press(runs, tools, action="act_fix_pr"):
    async def body():
        return {"action_id": action, "user_id": "U1234"}

    req = NS(json=body, app=NS(state=NS(fixes=runs, fix_tools=tools, fix_blocked="Argo CD 에 닿지 못했습니다")))
    r = asyncio.run(main.fixes_use(runs.run["id"], req))
    return r.status_code, json.loads(r.body)


def test_button_without_tools_changes_nothing():
    runs = Runs("ready")
    code, out = _press(runs, None)
    assert code == 503 and "Argo CD" in out["error"] and runs.pressed == [] and runs.run["state"] == "ready"


@pytest.mark.parametrize("before, action", [("ready", "act_fix_pr"), ("not_improved", "act_fix_revert")])
def test_unreachable_repository_keeps_the_button(before, action):
    async def read(*_):
        raise Unavailable("chat-gateway 에 닿지 못했습니다")

    runs = Runs(before)
    code, out = _press(runs, (None, NS(read=read), None), action)
    assert code == 503 and "다시 눌러" in out["error"] and runs.run["state"] == before
