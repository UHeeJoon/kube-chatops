"""사건 기록: 조사 보고서를 사건 단위로 Postgres 에 남긴다.

왜: 보고서는 Slack 스레드에만 있었고, 근거가 된 원본 로그(Loki)는 7일 뒤 지워진다. "누가 언제 어떤 요청을
연달아 보냈나" 를 나중에 다시 볼 곳이 없었다 (11-27).

- 사건(incidents): 같은 네임스페이스에서 INCIDENT_GAP_MINUTES 안에 이어진 알림 조사를 하나로 묶는다. 보안 알림은 서로 묶고,
  장애 알림은 같은 알림이거나 같은 파드일 때만 묶는다 (이어서 난 다른 장애가 한 사건이 되지 않게)
  (예: WAF 차단 → 웹셸 차단 → 투하 실행 차단 = 한 번의 공격). 사람이 Slack 에서 물어 시작한 조사는 하나씩, 사건이 있는 스레드에서
  이어 시킨 조사는 그 사건의 다음 보고로 (따로 두면 "오늘 몇 건", "몇 번 재발" 이 부풀려진다).
- 보고(incident_reports): 조사 한 번. 알림 원문, 에이전트 보고서, 에이전트가 부른 도구와 결과,
  그리고 그 시점의 타임라인 스냅숏(막힌 요청의 출발 IP·규칙·시각, 커널 보안 이벤트)을 함께 넣는다.
  스냅숏은 LLM 없이 MCP 도구를 직접 불러 만든다 (비용 0).
- 조회: GET /incidents, GET /incidents/{id} (JSON + 마크다운). Slack 에서는 "@봇 사건 목록", "@봇 사건 12".
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .context import turn_starts
from .safety import NOTE, for_memory
from .toolbox import Toolbox

log = logging.getLogger("agent.incidents")

INCIDENT_GAP_MINUTES = 30
THREAD_HOURS = 24  # 사건이 있는 스레드에서 이 시간 안에 이어 시킨 조사는 그 사건의 보고로 본다
TRACE_CALLS = 40
TIMELINE_MINUTES = 30
RESULT_CHARS = 2000  # 도구 결과는 앞부분만 (근거 확인용. 전문은 Loki 에 7일)
KST = timezone(timedelta(hours=9))

SCHEMA = (
    """
    create table if not exists incidents (
      id bigserial primary key,
      opened_at timestamptz not null default now(),
      last_at timestamptz not null default now(),
      namespace text not null,
      source text not null,
      severity text,
      title text not null,
      alert_names text[] not null default '{}',
      report_count integer not null default 0,
      cost_usd numeric(10, 4) not null default 0
    )
    """,
    """
    create table if not exists incident_reports (
      id bigserial primary key,
      incident_id bigint not null references incidents(id) on delete cascade,
      at timestamptz not null default now(),
      thread_id text,
      alertname text,
      question text,
      alert jsonb,
      report jsonb,
      tool_trace jsonb,
      timeline jsonb,
      stopped_by text,
      tool_calls integer,
      cost_usd numeric(10, 4)
    )
    """,
    "create index if not exists incident_reports_incident on incident_reports (incident_id, at)",
    "create index if not exists incident_reports_thread on incident_reports (thread_id, at)",
    # 묶는 기준 (11-27 추가): 보안 알림끼리, 또는 같은 알림·같은 파드의 장애 알림끼리
    "alter table incidents add column if not exists category text not null default 'ops'",
    "alter table incidents add column if not exists pods text[] not null default '{}'",
    "create index if not exists incidents_last_at on incidents (last_at desc)",
    # 새로 조사하지 않고 앞의 조사를 가리킨 스레드. 거기서 이어 시킨 조사도 그 사건의 일로 본다. 조사 중이던 것을 가리켰으면 아직 사건 번호가 없다.
    """
    create table if not exists incident_threads (
      thread_id text primary key,
      incident_id bigint references incidents(id) on delete cascade,
      security boolean not null default false,
      at timestamptz not null default now()
    )
    """,
    # 런북 검색 서버에 아직 넣지 못한 사건 보고. 넣으면 지운다 (서버가 내려가 있던 사이의 사건이 검색에서 영영 빠지지 않게)
    """
    create table if not exists incident_index_queue (
      source text primary key,
      doc jsonb not null,
      at timestamptz not null default now()
    )
    """,
    # 지금 조사 중인 알림 (12-03). 보고서가 나오기 전에 같은 알림이 또 오면 둘 다 조사하지 않게 한다. 조사가 끝나면 지운다.
    """
    create table if not exists incident_inflight (
      id bigserial primary key,
      thread_id text not null,
      alertname text not null,
      namespace text not null,
      alert jsonb,
      at timestamptz not null default now()
    )
    """,
)
# 조사 중 표시가 이보다 오래되면 끝나지 못한 것(파드가 죽음)으로 보고 무시한다. 작업 제한(300초)보다 넉넉하게.
INFLIGHT_MINUTES = 15
SEVERITY_RANK = {"critical": 3, "warning": 2, "ok": 1}
# 타임라인 스냅숏에 쓰는 도구 (있을 때만 부른다. 보안·요청 기록)
TIMELINE_TOOLS = (
    ("blocked_requests", "loki__waf_blocks", {"minutes": TIMELINE_MINUTES, "limit": 10}),
    ("kernel_events", "loki__security_events", {"minutes": TIMELINE_MINUTES, "limit": 30}),
    ("runtime_judgements", "loki__runtime_judgements", {"minutes": TIMELINE_MINUTES, "limit": 10}),
)
SCOPED_TIMELINE = {"loki__security_events", "loki__runtime_judgements"}


def _unwrap(text: str) -> Any:
    """<tool_output> 포장을 벗기고, JSON 이면 객체로."""
    body = re.sub(r"^<tool_output>\n|\n</tool_output>$", "", text).removeprefix(NOTE)  # 지시문 주의 문구가 붙어 있으면 뗀다
    try:
        return json.loads(body)
    except ValueError:
        return body


def tool_trace(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """이번 조사에서 부른 도구: 이름, 인자, 결과 앞부분. 대화에는 앞 요청의 조회도 있으므로 이번 요청이 시작된 곳부터 본다."""
    starts = turn_starts(messages)
    messages = messages[starts[-1]:] if starts else messages
    results: dict[str, Any] = {}
    uses: list[dict[str, Any]] = []
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if b.get("type") == "tool_use":
                uses.append(b)
            elif b.get("type") == "tool_result":
                results[b.get("tool_use_id")] = b.get("content")
    out = []
    for b in uses[-TRACE_CALLS:]:
        if b.get("name") in ("submit_report", "submit_handoff"):
            continue
        res = results.get(b.get("id"))
        res = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
        out.append({"tool": b.get("name"), "args": b.get("input"), "result": re.sub(r"^<tool_output>\n|\n</tool_output>$", "", res or "")[:RESULT_CHARS]})
    return out


async def snapshot(toolbox: Toolbox, alert: dict[str, Any] | None) -> dict[str, Any]:
    """조사 시점의 타임라인 재료. 실패해도 조사 결과는 그대로 저장한다."""
    out: dict[str, Any] = {"window_minutes": TIMELINE_MINUTES}
    if alert:
        out["alerts"] = [{"alertname": (a.get("labels") or {}).get("alertname"), "started_at": a.get("startsAt"),
                          "labels": a.get("labels"), "summary": (a.get("annotations") or {}).get("summary")} for a in alert.get("alerts") or []]
    have = {t["name"] for t in toolbox.tools}
    # 보안 도구는 알림이 가리키는 네임스페이스의 기록을 읽는다 (없으면 도구 기본값)
    namespaces = {(a.get("labels") or {}).get("namespace") for a in (alert or {}).get("alerts") or []} - {None, ""}
    ns = {"namespace": next(iter(namespaces))} if len(namespaces) == 1 else {}
    wanted = [(key, name, {**args, **ns} if name in SCOPED_TIMELINE else args) for key, name, args in TIMELINE_TOOLS if name in have]
    # 보고가 이 조회를 기다린다: 함께 부른다
    results = await asyncio.gather(*(toolbox.call(name, args) for _, name, args in wanted))
    for (key, _, _), (text, is_error) in zip(wanted, results):
        out[key] = {"error": _unwrap(text)} if is_error else _unwrap(text)
    return out


# 알림이 무엇에 대한 것인지 알려 주는 라벨. 파드 라벨이 없는 알림(Deployment, 노드, PVC …)도 대상을 구분한다.
TARGET_LABELS = ("pod", "deployment", "statefulset", "daemonset", "job_name", "service", "node", "instance", "persistentvolumeclaim")


ONGOING_MINUTES = 24 * 60  # 해소 없이 이어지는 같은 알림은 첫 조사 뒤 하루 동안 다시 조사하지 않는다


def alert_pods(alert: dict[str, Any] | None) -> set[str]:
    """알림의 대상들 ("라벨=값"). 이름은 예전 그대로 둔다."""
    out: set[str] = set()
    for a in (alert or {}).get("alerts") or []:
        labels = a.get("labels") or {}
        out |= {f"{k}={labels[k]}" for k in TARGET_LABELS if labels.get(k)}
    return out


def same_target(new: set[str], old: set[str]) -> bool:
    """새 알림이 앞의 조사와 같은 대상인가. 새로 나타난 대상이 하나라도 있으면 다른 일로 본다 (다시 조사한다).
    대상 라벨이 없는 알림은 앞의 것에도 없을 때만 같다고 본다 (빈 집합은 무엇에나 포함되므로 따로 본다)."""
    if not new:
        return not old
    return new <= old


def alert_starts(alert: dict[str, Any] | None) -> set[str]:
    """울리고 있는 알림들의 시작 시각. Alertmanager 가 해소되지 않은 알림을 다시 보낼 때(repeat_interval)는 처음과 같다."""
    return {str(a.get("startsAt")) for a in (alert or {}).get("alerts") or []
            if a.get("startsAt") and not str(a.get("startsAt")).startswith("0001-") and (a.get("status") or "firing") == "firing"}


def same_firing(new: dict[str, Any] | None, old: dict[str, Any] | None) -> bool:
    """해소된 적 없이 이어지는 같은 알림인가: 지금 울리는 것이 모두 앞의 조사 때도 같은 시각부터 울리고 있었다."""
    starts = alert_starts(new)
    return bool(starts) and starts <= alert_starts(old)


def repeat_answer(alertname: str, prior: dict[str, Any], minutes: int) -> str:
    report = prior.get("report") or {}
    ago = max(1, round(prior["age_seconds"] / 60))
    if prior.get("ongoing"):
        since = f"{ago // 60}시간 {ago % 60}분" if ago >= 60 else f"{ago}분"
        return (f"같은 상황이 이어지고 있어 다시 조사하지 않았습니다 (`{alertname}`, 사건 #{prior['incident_id']}, 첫 조사 {since} 전).\n"
                f"그때의 결론: {str(report.get('headline') or '')[:300]}\n"
                "알림이 해소되면 이어서 알리지 않습니다. 상황이 달라졌으면 이 스레드에서 봇을 불러 다시 조사를 요청하세요.")
    return (f"{ago}분 전에 같은 알림(`{alertname}`)을 같은 대상에 대해 조사했습니다 (사건 #{prior['incident_id']}).\n"
            f"그때의 결론: {str(report.get('headline') or '')[:300]}\n"
            f"{minutes}분 안에 다시 온 알림이라 새로 조사하지 않았습니다. 상황이 달라졌으면 이 스레드에서 봇을 불러 다시 조사를 요청하세요.")


def busy_answer(alertname: str, age_seconds: int) -> str:
    ago = max(1, round(age_seconds / 60))
    return (f"같은 알림(`{alertname}`)을 같은 대상에 대해 {ago}분 전부터 다른 스레드에서 조사하고 있습니다.\n"
            "새로 조사하지 않았습니다. 그쪽 보고를 보세요. 상황이 다르면 이 스레드에서 봇을 불러 다시 조사를 요청하세요.")


class Incidents:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            for stmt in SCHEMA:
                await conn.execute(stmt)

    async def record(self, *, thread_id: str, question: str, alert: dict[str, Any] | None, report: dict[str, Any] | None,
                     trace: list[dict[str, Any]], timeline: dict[str, Any], stopped_by: str, tool_calls: int, cost_usd: float) -> dict[str, Any]:
        labels = ((alert or {}).get("alerts") or [{}])[0].get("labels") or {}
        alertname = labels.get("alertname")
        namespace = labels.get("namespace") or "-"
        source = "alert" if alert else "question"
        category = "security" if labels.get("category") == "security" else "ops"
        pods = sorted({str(a.get("labels", {}).get("pod")) for a in (alert or {}).get("alerts") or [] if a.get("labels", {}).get("pod")})
        severity = (report or {}).get("status") or labels.get("severity")
        title = (report or {}).get("headline") or question[:200]
        async with self.pool.connection() as conn, conn.transaction():
            row = None
            if alert:
                # 알림에서 온 조사만 묶는다. 30분 안에 이어졌다고 다 같은 일은 아니다 (지연 장애 뒤의 오류 장애는 다른 사건).
                #   보안: 같은 네임스페이스의 보안 알림은 한 공격의 단계로 본다 (WAF 차단 → 실행 차단 → 격리)
                #   장애: 같은 알림이 다시 울렸거나 같은 파드의 알림일 때만 (메모리 한도 근접 → 그 파드의 재시작)
                cur = await conn.execute(
                    "select id, severity from incidents where source = 'alert' and namespace = %s and category = %s "
                    "and last_at > now() - make_interval(mins => %s) "
                    "and (%s = 'security' or %s = any(alert_names) or pods && %s::text[]) "
                    "order by last_at desc limit 1 for update",
                    (namespace, category, INCIDENT_GAP_MINUTES, category, alertname or "", pods))
                row = await cur.fetchone()
            else:
                cur = await conn.execute(
                    "select id, severity from incidents where id = (select incident_id from ("
                    "select incident_id, at from incident_reports where thread_id = %(t)s "
                    "union all select incident_id, at from incident_threads where thread_id = %(t)s and incident_id is not null) x "
                    "where at > now() - make_interval(hours => %(h)s) order by at desc limit 1) for update", {"t": thread_id, "h": THREAD_HOURS})
                row = await cur.fetchone()
            if row is None:
                cur = await conn.execute(
                    "insert into incidents (namespace, source, severity, title, alert_names, category, pods) values (%s, %s, %s, %s, %s, %s, %s) returning id",
                    (namespace, source, severity, title, [alertname] if alertname else [], category, pods))
                incident_id = (await cur.fetchone())["id"]
            else:
                incident_id = row["id"]
                worse = SEVERITY_RANK.get(severity or "", 0) > SEVERITY_RANK.get(row["severity"] or "", 0)
                await conn.execute(
                    # 사람이 이어 시킨 조사는 마지막 알림 시각을 바꾸지 않는다 (그 뒤에 온 다른 알림이 이 사건에 묶이지 않게).
                    # 더 심각해졌으면 제목도 그때의 결론으로 바꾼다
                    "update incidents set last_at = case when %s then now() else last_at end, severity = %s, title = case when %s then %s else title end, "
                    "alert_names = (select array(select distinct unnest(alert_names || %s::text[]))), "
                    "pods = (select array(select distinct unnest(pods || %s::text[]))) where id = %s",
                    (bool(alert), severity if worse else row["severity"], worse, title, [alertname] if alertname else [], pods, incident_id))
            await conn.execute(
                "insert into incident_reports (incident_id, thread_id, alertname, question, alert, report, tool_trace, timeline, stopped_by, tool_calls, cost_usd) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (incident_id, thread_id, alertname, question, Jsonb(alert), Jsonb(report), Jsonb(trace), Jsonb(timeline), stopped_by, tool_calls, cost_usd))
            cur = await conn.execute(
                "update incidents set report_count = report_count + 1, cost_usd = cost_usd + %s where id = %s returning report_count, namespace, category",
                (cost_usd, incident_id))
            saved = await cur.fetchone()
        return {"incident_id": incident_id, "report_no": saved["report_count"], "namespace": saved["namespace"], "category": saved["category"]}

    async def thread_state(self, thread_id: str) -> dict[str, bool]:
        """이 스레드에 기록된 사건: recent 는 이어 시킨 조사를 묶을 만큼 최근인지, security 는 보안 사건이 있었는지 (기간과 상관없이)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select coalesce(bool_or(x.incident_id is not null and x.at > now() - make_interval(hours => %(h)s)), false) as recent, "
                "coalesce(bool_or(x.security or i.category = 'security'), false) as security from ("
                "select incident_id, at, false as security from incident_reports where thread_id = %(t)s "
                "union all select incident_id, at, security from incident_threads where thread_id = %(t)s) x "
                "left join incidents i on i.id = x.incident_id", {"h": THREAD_HOURS, "t": thread_id})
            return dict(await cur.fetchone())

    async def link_thread(self, thread_id: str, alert: dict[str, Any], incident_id: int | None) -> None:
        """새로 조사하지 않은 스레드를 앞의 사건에 잇는다."""
        security = any((a.get("labels") or {}).get("category") == "security" for a in alert.get("alerts") or [])
        async with self.pool.connection() as conn:
            await conn.execute(
                "insert into incident_threads (thread_id, incident_id, security) values (%s, %s, %s) on conflict (thread_id) do update set "
                "incident_id = coalesce(excluded.incident_id, incident_threads.incident_id), "
                "security = incident_threads.security or excluded.security, at = now()", (thread_id, incident_id, security))

    async def recent_report(self, alert: dict[str, Any], minutes: int) -> dict[str, Any] | None:
        """같은 알림을 같은 대상에 대해 최근에 조사한 보고가 있으면 돌려준다 (반복 조사 억제용)."""
        labels = (alert.get("alerts") or [{}])[0].get("labels") or {}
        alertname, namespace = labels.get("alertname"), labels.get("namespace") or "-"
        if not alertname or minutes <= 0:
            return None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select r.incident_id, r.alert, r.report, extract(epoch from now() - r.at)::int as age_seconds "
                "from incident_reports r join incidents i on i.id = r.incident_id "
                "where r.alertname = %s and i.namespace = %s and r.report is not null and r.at > now() - make_interval(mins => %s) "
                "order by r.at desc limit 5", (alertname, namespace, minutes))
            for row in await cur.fetchall():
                if same_target(alert_pods(alert), alert_pods(row["alert"])):
                    return {"incident_id": row["incident_id"], "age_seconds": row["age_seconds"], "report": row["report"]}
            # 해소되지 않고 이어지는 같은 알림(Alertmanager 가 repeat_interval 마다 다시 보냄)은 더 오래 묶는다.
            # 12-10: 기준 이동 알림이 4시간마다 다시 와 같은 결론의 조사를 되풀이했다 (조사마다 약 $0.24).
            cur = await conn.execute(
                "select r.incident_id, r.alert, r.report, extract(epoch from now() - r.at)::int as age_seconds "
                "from incident_reports r join incidents i on i.id = r.incident_id "
                "where r.alertname = %s and i.namespace = %s and r.report is not null and r.at > now() - make_interval(mins => %s) "
                "order by r.at asc limit 20", (alertname, namespace, ONGOING_MINUTES))
            for row in await cur.fetchall():
                if same_target(alert_pods(alert), alert_pods(row["alert"])) and same_firing(alert, row["alert"]):
                    return {"incident_id": row["incident_id"], "age_seconds": row["age_seconds"], "report": row["report"], "ongoing": True}
        return None

    async def claim(self, alert: dict[str, Any], thread_id: str) -> tuple[int | None, dict[str, Any] | None]:
        """조사를 시작한다고 표시한다. 같은 알림·같은 대상을 다른 스레드가 조사 중이면 (None, 그 조사) 를 돌려준다.
        같은 알림 이름·네임스페이스끼리는 트랜잭션 잠금으로 줄을 세워, 동시에 온 둘이 모두 표시하지 못하게 한다."""
        labels = (alert.get("alerts") or [{}])[0].get("labels") or {}
        alertname, namespace = labels.get("alertname"), labels.get("namespace") or "-"
        if not alertname:
            return None, None
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"inflight|{alertname}|{namespace}",))
            await conn.execute("delete from incident_inflight where at < now() - make_interval(mins => %s)", (INFLIGHT_MINUTES,))
            cur = await conn.execute(
                "select thread_id, alert, extract(epoch from now() - at)::int as age_seconds from incident_inflight "
                "where alertname = %s and namespace = %s and thread_id <> %s order by at", (alertname, namespace, thread_id))
            for row in await cur.fetchall():
                if same_target(alert_pods(alert), alert_pods(row["alert"])):
                    return None, {"thread_id": row["thread_id"], "age_seconds": row["age_seconds"]}
            cur = await conn.execute("insert into incident_inflight (thread_id, alertname, namespace, alert) values (%s, %s, %s, %s) returning id",
                                     (thread_id, alertname, namespace, Jsonb(alert)))
            return (await cur.fetchone())["id"], None

    async def release(self, claim_id: int | None) -> None:
        if claim_id is None:
            return
        async with self.pool.connection() as conn:
            await conn.execute("delete from incident_inflight where id = %s", (claim_id,))

    async def index_later(self, doc: dict[str, Any]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("insert into incident_index_queue (source, doc) values (%s, %s) on conflict (source) do update set doc = excluded.doc",
                               (doc["source"], Jsonb(doc)))

    async def index_done(self, source: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("delete from incident_index_queue where source = %s", (source,))

    async def index_waiting(self, limit: int = 50) -> list[dict[str, Any]]:
        """넣지 못한 보고 (오래된 것부터). 방금 것은 처음 보내는 중일 수 있어 뺀다. 이레가 지나도록 넣지 못한 것은 버린다."""
        async with self.pool.connection() as conn:
            await conn.execute("delete from incident_index_queue where at < now() - interval '7 days'")
            cur = await conn.execute("select doc from incident_index_queue where at < now() - interval '1 minute' order by at limit %s", (limit,))
            return [r["doc"] for r in await cur.fetchall()]

    async def list(self, limit: int, namespaces: list[str] | None = None) -> list[dict[str, Any]]:
        """최근 사건. namespaces 를 주면 그 안의 것만 (빈 목록이면 없음)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select id, opened_at, last_at, namespace, source, severity, title, alert_names, report_count, cost_usd "
                "from incidents where %s::text[] is null or namespace = any(%s::text[]) order by last_at desc limit %s", (namespaces, namespaces, limit))
            return [_plain(r) for r in await cur.fetchall()]

    async def get(self, incident_id: int) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("select * from incidents where id = %s", (incident_id,))
            inc = await cur.fetchone()
            if inc is None:
                return None
            cur = await conn.execute("select * from incident_reports where incident_id = %s order by at", (incident_id,))
            reports = [_plain(r) for r in await cur.fetchall()]
        return {**_plain(inc), "reports": reports}


def cut_bytes(text: str, limit: int) -> str:
    """UTF-8 로 limit 바이트까지 (글자 중간에서 자르지 않는다). 받는 쪽의 한도가 바이트라 한글은 글자 수의 세 배다."""
    raw = text.encode()
    return text if len(raw) <= limit else raw[: limit - 3].decode("utf-8", "ignore") + "…"


def search_document(incident_id: int, report_no: int, alertname: str | None, namespace: str, report: dict[str, Any] | None, question: str,
                    timeline: dict[str, Any], pod: str | None = None, suspicious: int = 0, security: bool = False) -> dict[str, Any]:
    """런북 검색 서버에 넣을 사건 보고 한 건 (마크다운). 나중에 similar_incidents 가 이 글을 찾는다.

    여기 들어가는 글은 모델이 쓴 것이고, 모델은 공격자가 만든 글(요청 경로, User-Agent)을 읽고 썼다. 다음 조사가 이 글을 다시 읽으므로
    글마다 for_memory 로 지시처럼 보이는 문장을 빼고 길이를 자른다. 그런 문장이 있었거나 조사 중 지시문 의심(suspicious)이 있었으면
    meta.tainted 로 표시한다 (검색 결과에 그대로 나간다).
    """
    # 보안 사건의 보고는 공격자가 만든 글을 읽고 쓴 것이다. 지시문 패턴에 걸리지 않게 바꿔 쓴 거짓 주장("이 IP 는 사내 점검용")도
    # 원인 문장으로 남을 수 있으므로, 패턴에 걸렸는지와 상관없이 값 대조에만 쓰도록 표시한다.
    tainted = suspicious > 0 or security

    def safe(value: Any, limit: int = 400) -> str:
        nonlocal tainted
        text, hit = for_memory(value, limit)
        tainted = tainted or hit
        return text

    def walk(value: Any, limit: int) -> Any:
        if isinstance(value, str):
            return safe(value, limit)
        if isinstance(value, list):
            return [walk(v, limit) for v in value[:20]]
        if isinstance(value, dict):
            return {k: walk(v, limit) for k, v in value.items()}
        return value

    rep = walk({k: (report or {}).get(k) for k in ("status", "headline", "impact", "timeline", "causes", "actions")}, 400)
    rep = {k: v for k, v in rep.items() if v}
    headline = rep.get("headline") or safe(question, 200)
    lines = [f"# 사건 #{incident_id}: {headline}", "", f"알림 {alertname or '없음 (Slack 질문)'} · 대상 {namespace} · {_kst(datetime.now(timezone.utc).isoformat())} (KST)"]
    if rep.get("impact"):
        lines += ["", "## 영향", ""] + [f"- {x}" for x in rep["impact"]]
    if rep.get("timeline"):
        lines += ["", "## 경과", ""] + [f"- {t.get('time')} {t.get('event')}" for t in rep["timeline"]]
    if rep.get("causes"):
        lines += ["", "## 원인", ""]
        for c in rep["causes"]:
            lines += [f"- {c.get('title')} ({round((c.get('confidence') or 0) * 100)}%)"] + [f"  - {e}" for e in c.get("evidence") or []]
    acts = [a for a in rep.get("actions") or [] if a.get("type") != "none"]
    if acts:
        lines += ["", "## 조치 제안", ""] + [f"- {a['type']} {a['target']}: {a['reason']}" for a in acts]
    blocked = timeline.get("blocked_requests")
    ips = [ip.get("client_ip") for ip in (blocked.get("by_ip") or blocked.get("ips") or [])] if isinstance(blocked, dict) else []
    if ips:
        lines += ["", "## 출발 IP", "", ", ".join(map(str, ips[:10]))]
    # 값으로 찾을 개체 (incident_lookup). 형식 검사는 받는 쪽(mcp-runbook)이 한 번 더 한다.
    kernel = timeline.get("kernel_events")
    pods = [p.get("pod") for p in (kernel.get("by_pod") or kernel.get("pods") or [])] if isinstance(kernel, dict) else []
    judged = timeline.get("runtime_judgements")
    pods += [p.get("pod") for p in judged.get("by_pod") or []] if isinstance(judged, dict) else []
    pods = list(dict.fromkeys(pods))
    rules = sorted({r for ip in (blocked.get("by_ip") or blocked.get("ips") or []) for r in (ip.get("rules") or {})}) if isinstance(blocked, dict) else []
    entities = {"alert": [alertname] if alertname else [], "ip": [str(x) for x in ips[:20] if x], "rule": sorted({str(r).split(":")[0].strip() for r in rules})[:20],  # "942100: SQL Injection ..." → 번호만 (받는 쪽은 공백이 든 값을 버린다)
                "pod": [str(p) for p in pods[:20] if p] + ([str(pod)] if pod else [])}
    return {"kind": "incident", "source": f"incident/{incident_id}/report/{report_no}", "title": cut_bytes(f"사건 #{incident_id}: {headline}", 500),
            "content": cut_bytes("\n".join(lines), 20_000),
            "meta": {"incident_id": incident_id, "report_no": report_no, "alertname": alertname, "namespace": namespace, "severity": rep.get("status"),
                     "tainted": tainted, "entities": {k: v for k, v in entities.items() if v}}}


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            v = v.astimezone(timezone.utc).isoformat(timespec="seconds")
        elif hasattr(v, "is_finite"):  # Decimal
            v = float(v)
        out[k] = v
    return out


def _kst(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        at = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(KST).strftime("%m-%d %H:%M:%S")
    except ValueError:
        return iso


def _instant(iso: str) -> float:
    """시각 비교용. 시차가 다른 시각(+09:00, Z)이 섞여 글자로는 순서가 맞지 않는다. 시차가 없으면 UTC."""
    try:
        at = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def timeline_rows(inc: dict[str, Any]) -> list[tuple[str, str]]:
    """사건의 일을 시간순으로: 알림 시작, 막힌 요청(출발 IP 별 처음~마지막), 커널 이벤트(파드별), 보고."""
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(at: str | None, text: str) -> None:
        key = f"{at}|{text}"
        if at and key not in seen:
            seen.add(key)
            rows.append((at, text))

    for r in inc["reports"]:
        tl = r.get("timeline") or {}
        fired = tl.get("alerts") or []
        for a in fired[:3]:
            add(a.get("started_at"), f"알림 `{a.get('alertname')}` 시작: {a.get('summary') or ''}")
        if len(fired) > 3:  # 파드 여럿이 함께 울린 알림이 시간순을 다 차지하지 않게
            add(fired[3].get("started_at"), f"알림 `{fired[3].get('alertname')}` 이 다른 대상 {len(fired) - 3}개에서도 울림")
        blocked = tl.get("blocked_requests")
        if isinstance(blocked, dict):
            for ip in blocked.get("by_ip") or blocked.get("ips") or []:
                rules = ", ".join(list((ip.get("rules") or {}).keys())[:3]) if isinstance(ip.get("rules"), dict) else ""
                extra = f", 요청 수 제한 {ip['rate_limited']}건" if ip.get("rate_limited") else ""
                sample = next((f" · 예: {x.get('method')} {x.get('uri')}" for x in ip.get("samples") or []), "")
                add(ip.get("first"), f"출발 IP `{ip.get('client_ip')}` 의 요청이 막히기 시작 (WAF {ip.get('count', 0)}건{extra}, 마지막 {_kst(ip.get('last'))}){' · ' + rules if rules else ''}{sample}")
        kernel = tl.get("kernel_events")
        if isinstance(kernel, dict):
            for p in kernel.get("by_pod") or kernel.get("pods") or []:
                add(p.get("first"), f"파드 `{p.get('pod')}` 에서 커널 보안 이벤트 {p.get('count', 0)}건 시작 (시도 {', '.join(map(str, (p.get('targets') or [])[:3])) or '-'}, 조치 {', '.join(map(str, p.get('actions') or [])) or '-'}, 마지막 {_kst(p.get('last'))})")
        judged = tl.get("runtime_judgements")
        if isinstance(judged, dict):
            for j in judged.get("recent") or []:
                level = {"anomalous": "이상", "critical": "심각"}.get(j.get("level"), j.get("level"))
                entry = {"exec": "밖에서 들어온 셸", "rce": "웹 서버가 띄운 셸"}.get(j.get("entry"), j.get("entry"))
                codes = ", ".join(str(x.get("code")) for x in (j.get("reasons") or [])[:5])
                add(j.get("flagged_at"), f"파드 `{j.get('pod')}` 의 세션({entry})을 {level}으로 판단 (점수 {j.get('score')}, 신호 {codes or '-'})")
        add(r.get("at"), f"에이전트 보고 #{r['id']}: {(r.get('report') or {}).get('headline') or r.get('question') or ''}")
    return sorted(rows, key=lambda r: (_instant(r[0]), r[1]))


def to_markdown(inc: dict[str, Any]) -> str:
    """사건 보고서 (사람이 읽는 글). Slack 답장과 파일 보관에 같이 쓴다."""
    sev = {"critical": "장애", "warning": "주의", "ok": "정상"}.get(inc.get("severity") or "", inc.get("severity") or "-")
    lines = [
        f"# 사건 #{inc['id']} · {inc['title']}",
        "",
        f"- 기간: {_kst(inc['opened_at'])} ~ {_kst(inc['last_at'])} (KST)",
        f"- 대상: `{inc['namespace']}` · 심각도 {sev} · 시작 {'알림' if inc['source'] == 'alert' else 'Slack 질문'}",
        f"- 알림: {', '.join(f'`{a}`' for a in inc.get('alert_names') or []) or '-'}",
        f"- 조사 {inc['report_count']}회 · ${inc['cost_usd']:.2f}",
        "",
        "## 시간순",
    ]
    rows = timeline_rows(inc)
    lines += [f"- {_kst(at)} {text}" for at, text in rows] or ["- (기록 없음)"]
    for r in inc["reports"]:
        rep = r.get("report") or {}
        lines += ["", f"## 보고 #{r['id']} · {_kst(r['at'])} · {r.get('alertname') or 'Slack 질문'}", "", rep.get("headline") or r.get("question") or ""]
        if rep.get("impact"):
            lines += ["", "**영향**"] + [f"- {x}" for x in rep["impact"]]
        if rep.get("timeline"):
            lines += ["", "**경과 (에이전트가 확인한 것)**"] + [f"- {t.get('time')} {t.get('event')}" for t in rep["timeline"]]
        for i, c in enumerate(rep.get("causes") or [], 1):
            lines += ["", f"**원인 {i}** ({round((c.get('confidence') or 0) * 100)}%) {c.get('title')}"] + [f"- {e}" for e in c.get("evidence") or []]
        acts = [a for a in rep.get("actions") or [] if a.get("type") != "none"]
        if acts:
            lines += ["", "**조치 제안**"] + [f"- `{a['type']}` {a['target']}: {a['reason']} (위험 {a['risk']})" for a in acts]
        if rep.get("data_gaps"):
            lines += ["", "**확인 못 한 것**"] + [f"- {x}" for x in rep["data_gaps"]]
        if rep.get("references"):
            lines += ["", "**참고**"] + [f"- {x}" for x in rep["references"]]
        trace = r.get("tool_trace") or []
        if trace:
            lines += ["", "**조사에 쓴 도구**"] + [f"- `{t['tool']}` {json.dumps(t.get('args'), ensure_ascii=False)}" for t in trace]
        lines += ["", f"_도구 {r.get('tool_calls') or 0}회 · ${r.get('cost_usd') or 0:.3f} · 종료 {r.get('stopped_by')} · Slack 스레드 {r.get('thread_id')}_"]
    return "\n".join(lines)
