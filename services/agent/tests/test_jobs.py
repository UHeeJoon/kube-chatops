"""작업 대기열(app/jobs.py)을 실제 Postgres 에서 시험한다. JOBS_TEST_DSN 이 없으면 건너뛴다 (CI 는 postgres 서비스를 띄운다).

연결 하나짜리 풀에 search_path=pg_temp 를 걸어, 테이블이 그 세션에만 생기고 끝나면 사라지게 한다.
"""

from __future__ import annotations

import asyncio
import os

try:
    import pytest
except ImportError:  # 파드 안에서 pytest 없이 직접 부를 때
    pytest = None

DSN = os.environ.get("JOBS_TEST_DSN", "")
# 진짜 모듈을 파일을 읽을 때 잡아 둔다. test_safety.py 가 수집 단계에서 psycopg_pool.AsyncConnectionPool 과 Jsonb 를
# 가짜로 바꿔 놓기 때문에, 시험 함수 안에서 import 하면 가짜를 받는다 (CI 첫 실행이 그래서 실패했다).
try:
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from app.jobs import ABANDONED, DEPTH, Jobs
except ImportError:
    Jobs = None
if pytest is not None:
    pytestmark = pytest.mark.skipif(not DSN or Jobs is None, reason="JOBS_TEST_DSN 또는 psycopg 없음")


def with_jobs(**opts):
    """시험 함수에 (Jobs, pool) 을 넘겨 실행한다."""
    def deco(fn):
        def test():
            async def main():
                pool = AsyncConnectionPool(DSN + " options='-c search_path=pg_temp'", min_size=1, max_size=1, open=False,
                                           kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
                await pool.open(wait=True)
                q = Jobs(pool, **opts)
                await q.setup()
                try:
                    await fn(q, pool)
                finally:
                    await q.stop(grace=0.1)
                    await pool.close()
            asyncio.run(main())
        test.__name__ = fn.__name__
        return test
    return deco


async def put(q, thread, priority=2, key=None):
    return (await q.enqueue(thread_id=thread, priority=priority, request={"thread_id": thread}, context={"c": thread}, key=key))["job_id"]


async def sql(pool, stmt, *args):
    async with pool.connection() as c:
        cur = await c.execute(stmt, args)
        return await cur.fetchall() if cur.description else None


async def ok(body):
    return True


@with_jobs()
async def test_claims_by_priority_then_arrival(q, pool):
    human, alert, security, alert2 = await put(q, "H"), await put(q, "A", 1), await put(q, "S", 0), await put(q, "A2", 1)
    assert [(await q.claim())["id"] for _ in range(4)] == [security, alert, alert2, human]
    assert await q.claim() is None


@with_jobs()
async def test_one_thread_runs_one_job_at_a_time(q, pool):
    first, second = await put(q, "T", 2), await put(q, "T", 0)  # 둘째의 우선순위가 높아도 같은 스레드의 앞 작업이 먼저다
    assert (await q.claim())["id"] == first
    assert await q.claim() is None
    await q.finish(first, 200, {})
    assert (await q.claim())["id"] == second


@with_jobs()
async def test_same_key_returns_the_first_job(q, pool):
    a = await q.enqueue(thread_id="T", priority=2, request={}, context=None, key="k")
    b = await q.enqueue(thread_id="T", priority=2, request={}, context=None, key="k")
    assert a["created"] and not b["created"] and a["job_id"] == b["job_id"]


@with_jobs(aging_seconds=120)
async def test_a_long_waiting_request_jumps_the_queue(q, pool):
    human, _ = await put(q, "H", 2), await put(q, "S", 0)
    await sql(pool, "update agent_jobs set created_at = now() - interval '3 minutes' where id = %s", human)
    assert (await q.claim())["id"] == human


@with_jobs(stale_seconds=1)
async def test_a_job_whose_worker_died_is_claimed_again_until_the_attempt_limit(q, pool):
    job = await put(q, "T")
    assert (await q.claim())["attempts"] == 1
    assert await q.claim() is None  # 표시가 살아 있는 동안은 다시 꺼내지 않는다
    await sql(pool, "update agent_jobs set heartbeat_at = now() - interval '5 seconds'")
    again = await q.claim()
    assert again["id"] == job and again["attempts"] == 2


@with_jobs()
async def test_only_the_owner_finishes_and_requeue_keeps_the_attempt(q, pool):
    job = await put(q, "T")
    await q.claim()
    mine = q.worker
    q.worker = "someone-else"
    assert await q.finish(job, 200, {}) is None
    q.worker = mine
    await q.requeue(job)
    row = (await sql(pool, "select status, attempts from agent_jobs where id = %s", job))[0]
    assert (row["status"], row["attempts"]) == ("queued", 0)


@with_jobs(max_attempts=2, timeout_seconds=0.3)
async def test_worker_delivers_results_failures_and_timeouts(q, pool):
    sent = {}

    async def run(req):
        if req["thread_id"] == "boom":
            raise RuntimeError("x")
        if req["thread_id"] == "slow":
            await asyncio.sleep(5)
        return 200, {"answer": req["thread_id"]}

    async def deliver(body):
        sent[body["context"]["c"]] = body["status_code"]
        return True

    fine, boom, slow, worn = await put(q, "fine"), await put(q, "boom"), await put(q, "slow"), await put(q, "worn")
    await sql(pool, "update agent_jobs set attempts = 2 where id = %s", worn)  # 이미 두 번 끊긴 작업
    q.start(run, deliver, workers=2)
    await asyncio.sleep(1.5)
    assert sent == {"fine": 200, "boom": 500, "slow": 504, "worn": 500}
    rows = {r["id"]: r for r in await sql(pool, "select id, status, delivered_at from agent_jobs")}
    assert rows[fine]["status"] == "done" and all(rows[i]["status"] == "failed" for i in (boom, slow, worn))
    assert all(r["delivered_at"] for r in rows.values())


@with_jobs()
async def test_worker_survives_a_database_error(q, pool):
    real, calls = q.finish, {"n": 0}

    async def flaky(*a):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("db down")
        return await real(*a)

    q.finish = flaky

    async def run(req):
        return 200, {}

    first, second = await put(q, "A"), await put(q, "B")
    q.start(run, ok, workers=1)
    await asyncio.sleep(2)
    rows = {r["id"]: r["status"] for r in await sql(pool, "select id, status from agent_jobs")}
    assert rows[second] == "done"  # 첫 작업에서 오류가 나도 워커는 다음 작업을 처리한다
    assert rows[first] == "running"  # 끝내지 못한 작업은 표시가 끊기면 다시 꺼내진다


@with_jobs()
async def test_stopping_puts_a_running_job_back(q, pool):
    async def run(req):
        await asyncio.sleep(30)
        return 200, {}

    job = await put(q, "T")
    q.start(run, ok, workers=1)
    await asyncio.sleep(0.3)
    await q.stop(grace=0.1)
    row = (await sql(pool, "select status, attempts from agent_jobs where id = %s", job))[0]
    assert (row["status"], row["attempts"]) == ("queued", 0)


@with_jobs(redeliver_hours=24)
async def test_undelivered_results_are_sent_again_for_a_day(q, pool):
    sent = []

    async def deliver(body):
        sent.append(body["job_id"])
        return True

    recent, old_fast, old_slow, expired = [await put(q, t) for t in ("a", "b", "c", "d")]
    await sql(pool, "update agent_jobs set status = 'done', status_code = 200, finished_at = now() - interval '1 minute'")
    # 3시간 전에 끝났고 빠른 재시도를 다 썼다: 마지막 시도가 5분 넘었으면 다시, 아니면 기다린다
    await sql(pool, "update agent_jobs set finished_at = now() - interval '3 hours', delivery_attempts = 40, delivery_tried_at = now() - interval '6 minutes' where id = %s", old_slow)
    await sql(pool, "update agent_jobs set finished_at = now() - interval '3 hours', delivery_attempts = 40, delivery_tried_at = now() - interval '1 minute' where id = %s", old_fast)
    await sql(pool, "update agent_jobs set finished_at = now() - interval '25 hours' where id = %s", expired)
    await q._redeliver(deliver)
    assert sorted(sent) == sorted([recent, old_slow])
    await q._gauges()
    assert DEPTH.labels("undelivered")._value.get() == 1 and ABANDONED._value.get() == 1


@with_jobs(retention_days=7)
async def test_purge_removes_only_old_finished_jobs(q, pool):
    old_done, old_failed, recent, waiting, running = [await put(q, t) for t in "abcde"]
    await sql(pool, "update agent_jobs set status = 'done', finished_at = now() - interval '8 days' where id = %s", old_done)
    await sql(pool, "update agent_jobs set status = 'failed', finished_at = now() - interval '30 days' where id = %s", old_failed)
    await sql(pool, "update agent_jobs set status = 'done', finished_at = now() - interval '6 days' where id = %s", recent)
    await sql(pool, "update agent_jobs set created_at = now() - interval '30 days' where id = %s", waiting)
    await sql(pool, "update agent_jobs set status = 'running', created_at = now() - interval '30 days' where id = %s", running)
    assert await q.purge() == 2
    assert sorted(r["id"] for r in await sql(pool, "select id from agent_jobs")) == [recent, waiting, running]
