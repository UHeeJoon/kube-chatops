"""사건 묶기를 실제 Postgres 에서 시험한다 (JOBS_TEST_DSN. 없으면 건너뛴다)."""

import asyncio
import os

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.incidents import Incidents, search_document, timeline_rows, tool_trace

DSN = os.environ.get("JOBS_TEST_DSN", "")
ALERT = {"alerts": [{"labels": {"alertname": "HighErrors", "namespace": "shop", "pod": "web-1"}}]}


def _run(fn):
    async def main():
        pool = AsyncConnectionPool(DSN + " options='-c search_path=pg_temp'", min_size=1, max_size=1, open=False,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        await pool.open(wait=True)
        inc = Incidents(pool)
        await inc.setup()
        try:
            return await fn(inc)
        finally:
            await pool.close()
    return asyncio.run(main())


def _save(inc, thread, status, headline, alert=None):
    return inc.record(thread_id=thread, question="다시 조사해줘", alert=alert, report={"status": status, "headline": headline},
                      trace=[], timeline={}, stopped_by="done", tool_calls=1, cost_usd=0.1)


@pytest.mark.skipif(not DSN, reason="JOBS_TEST_DSN 없음")
def test_followup_in_an_incident_thread_joins_that_incident():
    async def go(inc):
        first = await _save(inc, "t1", "warning", "오류 조금", ALERT)
        before = (await inc.get(first["incident_id"]))["last_at"]
        again = await _save(inc, "t1", "critical", "주문의 30% 실패")
        other = await _save(inc, "t2", "warning", "다른 질문")
        return first, before, again, other, await inc.get(first["incident_id"])

    first, before, again, other, saved = _run(go)
    assert again["incident_id"] == first["incident_id"] != other["incident_id"]
    assert (again["report_no"], again["namespace"], again["category"]) == (2, "shop", "ops")
    assert (saved["title"], saved["severity"], saved["last_at"]) == ("주문의 30% 실패", "critical", before)


@pytest.mark.skipif(not DSN, reason="JOBS_TEST_DSN 없음")
def test_milder_report_keeps_the_title():
    async def go(inc):
        first = await _save(inc, "t1", "critical", "주문의 30% 실패", ALERT)
        await _save(inc, "t3", "warning", "오류 줄어듦", ALERT)
        return await inc.get(first["incident_id"])

    saved = _run(go)
    assert (saved["title"], saved["severity"], saved["report_count"]) == ("주문의 30% 실패", "critical", 2)


@pytest.mark.skipif(not DSN, reason="JOBS_TEST_DSN 없음")
def test_thread_state_remembers_security_incidents():
    attack = {"alerts": [{"labels": {"alertname": "Waf", "namespace": "shop", "category": "security"}}]}

    async def go(inc):
        await _save(inc, "ops", "warning", "오류", ALERT)
        await _save(inc, "sec", "critical", "공격", attack)
        async with inc.pool.connection() as conn:
            await conn.execute("update incident_reports set at = now() - interval '3 days' where thread_id = 'sec'")
        return [await inc.thread_state(t) for t in ("ops", "sec", "none")]

    assert _run(go) == [{"recent": True, "security": False}, {"recent": False, "security": True}, {"recent": False, "security": False}]


@pytest.mark.skipif(not DSN, reason="JOBS_TEST_DSN 없음")
def test_a_thread_pointed_at_an_earlier_incident_continues_it():
    attack = {"alerts": [{"labels": {"alertname": "Waf", "namespace": "shop", "category": "security"}}]}

    async def go(inc):
        first = await _save(inc, "t1", "critical", "공격", attack)
        await inc.link_thread("t2", attack, first["incident_id"])
        await inc.link_thread("busy", attack, None)
        states = [await inc.thread_state(t) for t in ("t2", "busy")]
        return first, states, await _save(inc, "t2", "ok", "멈춤"), await _save(inc, "busy", "warning", "따로")

    first, states, again, other = _run(go)
    assert states == [{"recent": True, "security": True}, {"recent": False, "security": True}]
    assert again["incident_id"] == first["incident_id"] != other["incident_id"]


@pytest.mark.skipif(not DSN, reason="JOBS_TEST_DSN 없음")
def test_list_keeps_to_the_given_namespaces():
    async def go(inc):
        await _save(inc, "t1", "warning", "오류", ALERT)
        return [len(await inc.list(10, ns)) for ns in (None, ["shop"], ["other"], [])]

    assert _run(go) == [1, 1, 0, 0]


def test_trace_covers_only_this_request():
    def turn(i, name):
        return [{"role": "user", "content": f"요청 종류: 조사\n\n질문: {i}"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": name, "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": "<tool_output>\nok\n</tool_output>"}]}]

    got = tool_trace([*turn("1", "k8s__get_events"), *turn("2", "loki__search_logs"), {"role": "assistant", "content": [
        {"type": "tool_use", "id": "9", "name": "submit_report", "input": {}}, {"type": "tool_use", "id": "8", "name": "submit_handoff", "input": {}}]}])
    assert got == [{"tool": "loki__search_logs", "args": {}, "result": "ok"}]


def test_incident_endpoints_hide_what_is_out_of_scope():
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.main import incidents_get, incidents_list

    class Fake:
        async def get(self, _id):
            return {"id": 1, "namespace": "shop", "title": "t", "opened_at": None, "last_at": None, "source": "alert", "report_count": 0, "cost_usd": 0.0, "reports": []}

        async def list(self, limit, namespaces):
            return [{"id": 1, "title": "<!channel> 확인"}] if namespaces is None else []

    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(incidents=Fake())))
    assert asyncio.run(incidents_get(1, req, None))["incident"]["id"] == asyncio.run(incidents_get(1, req, "pay,shop"))["incident"]["id"] == 1
    for ns in ("pay", ""):
        with pytest.raises(HTTPException) as e:
            asyncio.run(incidents_get(1, req, ns))
        assert e.value.status_code == 404
    assert "<!channel>" not in asyncio.run(incidents_list(req, 10, None))["incidents"][0]["title"]
    assert asyncio.run(incidents_list(req, 10, ""))["incidents"] == []


def test_many_targets_do_not_fill_the_timeline():
    fired = [{"alertname": "PodDown", "started_at": f"2027-01-02T05:0{i}:00Z", "summary": f"web-{i}"} for i in range(9)]
    rows = timeline_rows({"reports": [{"id": 1, "at": None, "timeline": {"alerts": fired}}]})
    assert len(rows) == 4 and "다른 대상 6개" in rows[-1][1]


def test_document_fits_the_byte_limits_of_the_search_server():
    report = {"headline": "가" * 300, "impact": ["나" * 400] * 20, "causes": [{"title": "다" * 300, "evidence": ["라" * 400] * 10}]}
    doc = search_document(1, 1, "HighErrors", "shop", report, "질문", {})
    assert len(doc["title"].encode()) <= 500 and len(doc["content"].encode()) <= 20_000
    assert doc["title"].endswith("가…") and "�" not in doc["content"]


@pytest.mark.skipif(not DSN, reason="JOBS_TEST_DSN 없음")
def test_report_waits_until_the_search_server_takes_it():
    async def go(inc):
        for n in (1, 2, 3):
            await inc.index_later({"source": f"incident/{n}/report/1", "title": str(n)})
        fresh = await inc.index_waiting()
        async with inc.pool.connection() as conn:
            await conn.execute("update incident_index_queue set at = now() - interval '5 minutes' where source <> 'incident/3/report/1'")
            await conn.execute("update incident_index_queue set at = now() - interval '8 days' where source = 'incident/3/report/1'")
        await inc.index_done("incident/1/report/1")
        return fresh, await inc.index_waiting()

    assert _run(go) == ([], [{"source": "incident/2/report/1", "title": "2"}])
