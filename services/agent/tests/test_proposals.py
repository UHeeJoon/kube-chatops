"""승인 버튼의 제안(app/proposals.py)을 실제 Postgres 에서 시험한다. JOBS_TEST_DSN 이 없으면 건너뛴다."""

from __future__ import annotations

import asyncio
import os

import pytest

DSN = os.environ.get("JOBS_TEST_DSN", "")
try:  # test_safety.py 가 수집 단계에서 psycopg_pool 을 가짜로 바꾸므로 파일을 읽을 때 잡아 둔다 (test_jobs.py 와 같은 이유)
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from app.proposals import Invalid, Proposals
except ImportError:
    Proposals = None
pytestmark = pytest.mark.skipif(not DSN or Proposals is None, reason="JOBS_TEST_DSN 또는 psycopg 없음")

C, TS = "C123", "1764000000.000100"


def with_store(fn):
    def test():
        async def main():
            pool = AsyncConnectionPool(DSN + " options='-c search_path=pg_temp'", min_size=1, max_size=1, open=False,
                                       kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
            await pool.open(wait=True)
            p = Proposals(pool)
            await p.setup()
            try:
                await fn(p, pool)
            finally:
                await pool.close()
        asyncio.run(main())
    test.__name__ = fn.__name__
    return test


async def sql(pool, stmt, *args):
    async with pool.connection() as c:
        await c.execute(stmt, args)


@with_store
async def test_a_proposal_runs_once_on_its_own_message(p, pool):
    [r] = await p.register(C, TS, [{"action": "restart", "namespace": "demo", "name": "demo-app"}])
    assert r["used"] is False and len(r["id"]) == 32
    # 다른 조치·다른 글에서 같은 id: 모르는 제안
    assert (await p.use(r["id"], "scale", "U1", C, TS))[0] == 404
    assert (await p.use(r["id"], "restart", "U1", C, "1764000000.000200"))[0] == 404
    assert await p.use(r["id"], "restart", "U1", C, TS) == (200, {"namespace": "demo", "name": "demo-app"})
    code, out = await p.use(r["id"], "restart", "U2", C, TS)
    assert code == 409 and out["used_by"] == "U1"


@with_store
async def test_two_clicks_at_once_only_one_passes(p, pool):
    [r] = await p.register(C, TS, [{"action": "scale", "namespace": "demo", "name": "demo-app"}])
    codes = sorted(c for c, _ in await asyncio.gather(*(p.use(r["id"], "scale", f"U{i}", C, TS) for i in range(5))))
    assert codes == [200, 409, 409, 409, 409]


@with_store
async def test_redrawing_the_report_keeps_the_same_proposal_and_shows_it_used(p, pool):
    item = {"action": "rollback", "namespace": "shop", "name": "cart-api"}
    [first] = await p.register(C, TS, [item])
    await p.use(first["id"], "rollback", "U1", C, TS)
    [again] = await p.register(C, TS, [item])
    assert again == {"id": first["id"], "used": True, "used_by": "U1"}


@with_store
async def test_expired_and_malformed(p, pool):
    [r] = await p.register(C, TS, [{"action": "restart", "namespace": "demo", "name": "demo-app"}])
    await sql(pool, "update action_proposals set expires_at = now() - interval '1 second'")
    assert (await p.use(r["id"], "restart", "U1", C, TS))[0] == 410
    for bad in ({"action": "delete", "namespace": "demo", "name": "x"}, {"action": "restart", "namespace": "Demo", "name": "x"},
                {"action": "restart", "namespace": "demo", "name": "a/b"}):
        with pytest.raises(Invalid):
            await p.register(C, TS, [bad])
    with pytest.raises(Invalid):
        await p.register("c<!>", TS, [])
    with pytest.raises(Invalid):
        await p.use("../x", "restart", "U1", C, TS)
