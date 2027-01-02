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


@with_fixes
async def test_rework_ends_the_old_fix_and_queues_a_child_in_one_step(f, pool):
    """나아지지 않은 수정안의 [다시 고치기]: 옛 것은 reworked(끝), 새 것은 분석의 다음 인계서와 지난 시도로 줄 선다 (12-17)."""
    nxt = {**H, "hypothesis": "CPU 한도가 원인", "done_when": {"query": "q", "op": "<", "threshold": 1, "window": "15m", "language": "promql"}}
    a = await f.create(incident_id=9, kind="config", handoff=H, place=PLACE, user="U1")
    for src, dst in (("queued", "locating"), ("locating", "writing")):
        await f.move(a["id"], dst, expect=src)
    await f.move(a["id"], "checking", expect="writing", repo="o/deploy", path="demo/app.yaml")
    for src, dst in (("checking", "ready"), ("ready", "pr_open"), ("pr_open", "merged"), ("merged", "deploying"),
                     ("deploying", "rolling_out"), ("rolling_out", "verifying"), ("verifying", "analyzing")):
        await f.move(a["id"], dst, expect=src)
    # 분석 전(다음 안 없음)에는 못 누른다
    await f.move(a["id"], "not_improved", expect="analyzing", work={"verify_result": "최댓값 0.95"})
    place2 = {**PLACE, "ts": "1797099600.000001"}
    code, out = await f.rework(a["id"], "U2", place2)
    assert code == 409
    await sql(pool, "update fix_runs set work = work || %s::jsonb where id = %s",
              '{"retro": {"cause": "hypothesis_wrong", "summary": "메모리는 그대로", "recommend": "undo", "next": ' +
              __import__("json").dumps(nxt) + '}}', a["id"])
    code, child = await f.rework(a["id"], "U2", place2)
    assert code == 201 and child["state"] == "queued" and child["incident_id"] == 9 and child["place"]["ts"] == place2["ts"]
    assert child["handoff"]["hypothesis"] == "CPU 한도가 원인"
    assert [p["id"] for p in child["handoff"]["previous"]] == [a["id"]] and child["handoff"]["previous"][0]["cause"] == "hypothesis_wrong"
    old = await f.get(a["id"])
    assert old["state"] == "reworked" and old["work"]["next"] == child["id"] and old["history"][-1]["by"] == "U2"
    # 두 번 누르면 409 (옛 것은 끝)
    assert (await f.rework(a["id"], "U2", place2))[0] == 409
    # press 로는 다시 고치기를 누를 수 없다 (새 진행 글이 필요)
    from app.fixruns import Invalid
    with pytest.raises(Invalid):
        await f.press(child["id"], "act_fix_rework", "U2")


@with_fixes
async def test_revise_keeps_the_draft_and_comes_back_when_it_takes_too_long(f, pool):
    c = [{"id": 3, "text": "3Gi 로"}]
    a = await f.create(incident_id=21, kind="config", handoff=H, place=PLACE, user="U1")
    for dst, src in (("locating", "queued"), ("writing", "locating"), ("checking", "writing")):
        await f.move(a["id"], dst, expect=src)
    await f.move(a["id"], "ready", expect="checking", branch=f"fix/{a['id']}", patch="+old", attempts=1, work={"commit": "c0", "app": "x"})
    await sql(pool, "update fix_runs set notified_state = state where id = %s", a["id"])
    with pytest.raises(ValueError):
        await f.press(a["id"], "act_fix_revise", "U2")
    with pytest.raises(ValueError):
        await f.revise(a["id"], "U2", [])
    code, row = await f.revise(a["id"], "kubescope:x", c)
    assert code == 200 and row["state"] == "writing" and row["branch"].endswith("-r1") and row["history"][-1]["by"] == "kubescope:x"
    assert (await f.revise(a["id"], "U2", c))[0] == 409  # 두 번째는 통하지 않는다
    await sql(pool, "update fix_runs set state_at = now() - interval '1 hour' where id = %s", a["id"])
    assert [m["state"] for m in await f.overdue()] == ["ready"]
    row = await f.get(a["id"])
    assert row["branch"] == f"fix/{a['id']}" and row["patch"] == "+old" and row["work"] == {"commit": "c0", "app": "x", "revisions": 1}
    assert "앞 초안" in row["error"] and row["notified_state"] is None  # 알린 적 있는 준비됨이어도 다시 알린다


@with_fixes
async def test_time_nobody_watched_does_not_count(f, pool):
    a = await f.create(incident_id=21, kind="config", handoff=H, place=PLACE, user="U1")
    age = "select extract(epoch from now() - state_at)::int / 60 as m from fix_runs"
    await sql(pool, "update fix_runs set state_at = now() - interval '130 minutes', updated_at = now() - interval '120 minutes'")
    assert await f.skip_unwatched() == 1 and (await sql(pool, age))[0]["m"] == 10  # 처음 뜬 때: 마지막 변경 뒤로는 세지 않는다
    assert await f.overdue() == []
    await sql(pool, "update fix_watch set at = now() - interval '3 days'")
    await sql(pool, "update fix_runs set state_at = now() - interval '3 days 20 minutes'")
    assert await f.skip_unwatched() == 1 and (await sql(pool, age))[0]["m"] == 20
    assert await f.skip_unwatched() == 0 and (await sql(pool, age))[0]["m"] == 20  # 지켜보는 동안은 그대로 센다
    await sql(pool, "update fix_runs set state_at = now() - interval '61 minutes'")
    assert await f.skip_unwatched() == 0 and [m["id"] for m in await f.overdue()] == [a["id"]]


@with_fixes
async def test_limits_wait_while_tools_are_unknown(f, pool):
    a = await f.create(incident_id=22, kind="config", handoff=H, place=PLACE, user="U1")
    await sql(pool, "update fix_runs set state_at = now() - interval '5 hours', updated_at = now()")
    hold = [True]

    async def deliver(_):
        return True

    f.start(deliver, every=0.01, paused=lambda: hold[0])
    await asyncio.sleep(0.1)
    assert (await f.get(a["id"]))["state"] == "queued"
    hold[0] = False
    await asyncio.sleep(0.2)
    await f.stop()
    assert (await f.get(a["id"]))["state"] == "expired"
