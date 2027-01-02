"""댓글로 다시 쓰기의 전체 흐름: 가짜 저장소·Argo CD·모델로 준비됨 → 쓰기 → 검사 → CI → 준비됨. DB 대신 같은 규칙의 가짜를 쓴다."""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

try:
    from app import fixcheck, main, revise
    from app import progress as pg
except Exception:  # noqa: BLE001 — 서비스 의존성이나 설정이 없으면 (CI 의 단위 시험) 건너뛴다
    main = None
pytestmark = pytest.mark.skipif(main is None, reason="agent 의존성 없음")

FILE = "a: 1\nmemory: 1Gi\n"
C = [{"id": 3, "text": "3Gi 로"}]


class Runs:
    def __init__(self, run):
        self.run = run

    async def get(self, _):
        return self.run

    async def spent_today(self, _):
        return 0.0

    async def move(self, _, dst, *, expect, note="", by="", **f):
        if self.run["state"] != expect:
            return None
        pg.check(expect, dst)
        self.run = {**self.run, "error": None, **f, "state": dst, "history": [*self.run["history"], {"to": dst, "note": note}]}
        return self.run

    async def update(self, _, *, expect, **f):
        self.run = {**self.run, **f}
        return self.run


def go(monkeypatch, *, ci="success", stop="end_turn", enabled=True):
    old = {"id": "0123456789ab", "state": "ready", "kind": "config", "connection": "c", "repo": "o/h", "path": "v.yaml", "branch": "fix/0123456789ab", "base_sha": "s0",
           "patch": "-memory: 1Gi\n+memory: 2Gi", "content_hash": "h", "attempts": 1, "handoff": {}, "place": {"channel": "C0123", "ts": "1.2"}, "history": [], "error": None,
           "work": {"app": "loki", "base_branch": "main", "source": {"kind": "values", "repo": "r", "path": "p", "revision": "main", "position": None}, "commit": "c0", "title": "옛 제목"}}
    runs = Runs({**old, **revise.start(old, C), "state": "writing"})
    deleted, asked = [], []

    async def llm(ctx, node, **kw):
        asked.append(kw)
        return NS(stop_reason=stop, out={"edits": [{"find": "1Gi", "replace": "3Gi"}], "title": "새 제목", "reason": "댓글대로", "not_fixable": None,
                                         "replies": [{"comment": 3, "done": True, "text": "3Gi 로 올렸습니다"}]})

    async def commit(gw, conn, base, branch, path, content, msg):
        assert branch == "fix/0123456789ab-r1" and "3Gi" in content
        return "m1", "c1"

    async def discard(gw, conn, branch):
        deleted.append(branch)

    async def render(*a):
        return fixcheck.Result(ok=True)

    async def result(*a):
        return ci, "렌더 실패"

    async def nothing(*a, **k):
        return FILE, "s1"

    async def conns():
        return {}

    async def zero():
        return 0.0

    monkeypatch.setattr(main.g, "_llm", llm)
    monkeypatch.setattr(main.g, "_text", lambda r: json.dumps(r.out))
    for name, fn in (("commit", commit), ("discard_branch", discard), ("render_check", render), ("ci_result", result)):
        monkeypatch.setattr(main.fixwork, name, fn)
    monkeypatch.setattr(main.settings, "fix_enabled", enabled)
    state = NS(fixes=runs, fix_blocked=None, fix_pending=False, fix_tools=(None, NS(read=nothing, connections=conns), None), ledger=NS(spent_today=zero))
    asyncio.run(main._run_fix(state, old["id"]))
    return old, runs.run, deleted, asked


def test_new_draft_replaces_the_old_one(monkeypatch):
    _, run, deleted, asked = go(monkeypatch)
    assert run["state"] == "ready" and run["branch"].endswith("-r1") and run["work"]["title"] == "새 제목" and run["work"]["commit"] == "c1"
    assert "3Gi" in run["patch"] and deleted == ["fix/0123456789ab"] and len(asked) == 1
    assert run["work"]["review"] == {"round": 1, "replies": [{"comment": 3, "done": True, "text": "3Gi 로 올렸습니다"}]}
    assert "review_comments" in asked[0]["messages"][0]["content"] and "replies" in asked[0]["output_config"]["format"]["schema"]["required"]


@pytest.mark.parametrize("kw, calls", [({"ci": "failure"}, None), ({"stop": "refusal"}, 1), ({"enabled": False}, 0)])
def test_failure_keeps_the_old_draft(monkeypatch, kw, calls):
    old, run, deleted, asked = go(monkeypatch, **kw)
    assert run["state"] == "ready" and {k: run[k] for k in revise.ROW} == {k: old[k] for k in revise.ROW}
    assert run["work"]["commit"] == "c0" and run["work"]["title"] == "옛 제목" and "kept" not in run["work"] and run["work"]["revisions"] == 1
    assert run["error"].startswith("댓글로 다시 쓰지 못해") and deleted == ["fix/0123456789ab-r1"]
    assert len(asked) == (main.settings.fix_max_attempts if calls is None else calls)
