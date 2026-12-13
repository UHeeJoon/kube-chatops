"""수정안 기록(app/fixruns.py)을 실제 Postgres 에서 시험한다. JOBS_TEST_DSN 이 없으면 건너뛴다."""

from __future__ import annotations

import asyncio
import os

import pytest

DSN = os.environ.get("JOBS_TEST_DSN", "")
try:  # test_safety.py 가 수집 단계에서 psycopg_pool 을 가짜로 바꾸기 전에 잡아 둔다
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from app.fixruns import Busy, FixRuns
except ImportError:
    FixRuns = None
pytestmark = pytest.mark.skipif(not DSN or FixRuns is None, reason="JOBS_TEST_DSN 또는 psycopg 없음")

H = {"category": "config", "targets": [], "hypothesis": "x", "evidence": [], "frames": [], "done_when": {}}
PLACE = {"channel": "C0CLECWG67R", "ts": "1797099500.053899"}


def with_fixes(fn):
    def test():
        async def main():
            pool = AsyncConnectionPool(DSN + " options='-c search_path=pg_temp'", min_size=1, max_size=1, open=False,
                                       kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
            await pool.open(wait=True)
            f = FixRuns(pool)
            await f.setup()
            try:
                await fn(f, pool)
            finally:
                await pool.close()
        asyncio.run(main())
    test.__name__ = fn.__name__
    return test


async def sql(pool, stmt, *args):
    async with pool.connection() as c:
        cur = await c.execute(stmt, args)
        return await cur.fetchall() if cur.description else None


@with_fixes
async def test_one_open_fix_per_incident_and_per_file(f, pool):
    a = await f.create(incident_id=7, kind="config", handoff=H, place=PLACE, user="U1")
    with pytest.raises(Busy) as e:
        await f.create(incident_id=7, kind="config", handoff=H, place=PLACE, user="U2")
    assert e.value.other == a["id"]
    b = await f.create(incident_id=8, kind="config", handoff=H, place=PLACE, user="U1")
    await f.move(a["id"], "locating", expect="queued")
    await f.move(b["id"], "locating", expect="queued")
    await f.move(a["id"], "writing", expect="locating", repo="o/deploy", path="demo/app.yaml")
    with pytest.raises(Busy):
        await f.move(b["id"], "writing", expect="locating", repo="o/deploy", path="demo/app.yaml")
    await f.move(a["id"], "failed", expect="writing", error="x")  # 끝나면 잠금이 풀린다
    assert (await f.move(b["id"], "writing", expect="locating", repo="o/deploy", path="demo/app.yaml"))["state"] == "writing"
    assert (await f.create(incident_id=7, kind="config", handoff=H, place=PLACE, user="U1"))["state"] == "queued"


@with_fixes
async def test_a_button_works_once_and_history_keeps_who(f, pool):
    a = await f.create(incident_id=1, kind="config", handoff=H, place=PLACE, user="U1")
    for dst, src in (("locating", "queued"), ("writing", "locating"), ("checking", "writing"), ("ready", "checking")):
        await f.move(a["id"], dst, expect=src)
    code, row = await f.press(a["id"], "act_fix_discard", "U9")
    assert code == 200 and row["state"] == "discarded" and row["history"][-1]["by"] == "U9"
    code, out = await f.press(a["id"], "act_fix_pr", "U8")
    assert code == 409 and out["state"] == "discarded"
    assert (await f.press("0123456789ab", "act_fix_pr", "U8"))[0] == 404


@with_fixes
async def test_overdue_runs_end_and_events_are_sent_until_delivered(f, pool):
    a = await f.create(incident_id=2, kind="config", handoff=H, place=PLACE, user="U1")
    await sql(pool, "update fix_runs set state_at = now() - interval '2 hours' where id = %s", a["id"])
    moved = await f.overdue()
    assert [(m["id"], m["state"]) for m in moved] == [(a["id"], "expired")]
    sent, fail = [], [True]

    async def deliver(ev):
        if fail[0]:
            fail[0] = False
            return False
        sent.append(ev["state"])
        return True

    assert await f.notify(deliver) == 0  # 첫 시도는 실패
    await sql(pool, "update fix_runs set notified_at = now() - interval '1 minute'")
    assert await f.notify(deliver) == 1 and sent == ["expired"]
    await sql(pool, "update fix_runs set notified_at = now() - interval '1 minute'")
    assert await f.notify(deliver) == 0  # 보낸 상태는 다시 보내지 않는다


@with_fixes
async def test_an_old_pr_is_reminded_once_without_closing(f, pool):
    a = await f.create(incident_id=3, kind="config", handoff=H, place=PLACE, user="U1")
    for dst, src in (("locating", "queued"), ("writing", "locating"), ("checking", "writing"), ("ready", "checking"), ("pr_open", "ready")):
        await f.move(a["id"], dst, expect=src)
    await sql(pool, "update fix_runs set state_at = now() - interval '8 days', notified_state = state where id = %s", a["id"])
    assert await f.overdue() == []
    row = await f.get(a["id"])
    assert row["state"] == "pr_open" and row["error"] and row["notified_state"] is None


@with_fixes
async def test_work_is_kept_updated_and_priced(f, pool):
    a = await f.create(incident_id=3, kind="config", handoff=H, place=PLACE, user="U1")
    await f.move(a["id"], "locating", expect="queued")
    w = {"app": "loki", "source": {"kind": "values"}, "cost_usd": 0.25}
    row = await f.move(a["id"], "writing", expect="locating", repo="o/h", path="v.yaml", work=w)
    assert row["work"] == w
    assert (await f.update(a["id"], expect="writing", attempts=2, work={**w, "cost_usd": 0.5}))["attempts"] == 2
    assert await f.update(a["id"], expect="checking", attempts=3) is None  # 상태가 다르면 바꾸지 않음
    assert await f.spent_today("Asia/Seoul") == pytest.approx(0.5)
    row = await f.move(a["id"], "checking", expect="writing", patch="--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n", work={**w, "cost_usd": 0.5, "commit": "c2"})
    from app import progress
    d = progress.event(row)["detail"]
    # 보여 주는 diff 는 머리 줄 대신 주석 한 줄 (저장한 patch 는 그대로)
    assert d["app"] == "loki" and d["commit"] == "c2" and d["diff"].splitlines()[1:] == ["-x", "+y"] and d["diff"].startswith("# ")
    assert row["patch"].startswith("--- a")
