"""수정안 기록 (fix_runs). 진행기의 상태, 잠금, 진행 이벤트 전달.

- 한 사건에 진행 중인 수정안은 하나, 한 저장소·파일에도 하나 (부분 유일 색인이 정한다. 두 번째는 409).
- 상태 이동은 조건부 update 하나로: 지금 상태가 기대한 것일 때만 바뀐다. 연타나 두 곳(Slack·KubeScope)에서 동시에 눌러도 하나만 통한다.
- 이동마다 history 에 (시각, 전, 후, 메모) 를 남긴다. 누가 눌렀는지도 메모로.
- 진행 이벤트: 상태가 바뀌면 n8n 에 보낸다. notified_state 가 state 와 다르면 아직 안 보낸 것이라, 파드가 죽어도 다음 점검이 다시 보낸다
  (한 번 이상. n8n 은 같은 글을 마지막 상태로 고치므로 두 번 받아도 같다). 복제본 둘이 같은 행을 보내지 않게 잠그고 시도 시각을 먼저 적는다.
- 끝난 지 30일이 지난 행은 지운다 (패치와 진행 기록. 코드 전체는 처음부터 남기지 않는다).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from prometheus_client import Counter
from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import progress as pg
from . import retro, revise

log = logging.getLogger("agent.fixruns")

MOVES = Counter("agent_fix_runs_total", "수정안이 들어간 상태 (끝 상태는 결과별 수)", ["state"])
EVENT_FAILURES = Counter("agent_fix_event_failures_total", "진행 이벤트 전달 실패 (다시 보낸다)")
for _st in pg.STATES:
    MOVES.labels(_st)

RETENTION_DAYS = 30
_TERMINAL_SQL = "(" + ", ".join(f"'{s}'" for s in sorted(pg.TERMINAL)) + ")"
_TERMINAL_TAG = hashlib.sha256(_TERMINAL_SQL.encode()).hexdigest()[:8]
_ID = re.compile(r"^[0-9a-f]{12}$")
_CHANNEL = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TS = re.compile(r"^\d{1,12}\.\d{1,9}$")

SCHEMA = (
    """
    create table if not exists fix_runs (
      id text primary key,
      incident_id bigint,
      kind text not null,
      state text not null,
      state_at timestamptz not null default now(),
      handoff jsonb not null,
      place jsonb not null,
      created_by text not null,
      connection text,
      repo text,
      path text,
      base_sha text,
      branch text,
      attempts int not null default 0,
      patch text,
      content_hash text,
      ci_run_id bigint,
      pr_number int,
      error text,
      history jsonb not null default '[]',
      notified_state text,
      notified_at timestamptz,
      notify_attempts int not null default 0,
      created_at timestamptz not null default now(),
      updated_at timestamptz not null default now()
    )
    """,
    # 끝 상태가 늘면(12-17 reworked) 색인의 조건도 바뀌어야 한다: if not exists 는 옛 조건을 그대로 두므로 이름에 끝 상태 목록의 판을 붙인다
    "do $$ declare r record; begin for r in select indexname from pg_indexes where tablename = 'fix_runs' "
    "and indexname ~ '^fix_runs_(one_per_incident|one_per_file|open)' and indexname !~ '" + _TERMINAL_TAG + "$' "
    "loop execute format('drop index if exists %I', r.indexname); end loop; end $$",
    f"create unique index if not exists fix_runs_one_per_incident_{_TERMINAL_TAG} on fix_runs (incident_id) where incident_id is not null and state not in {_TERMINAL_SQL}",
    f"create unique index if not exists fix_runs_one_per_file_{_TERMINAL_TAG} on fix_runs (repo, path) where repo is not null and state not in {_TERMINAL_SQL}",
    f"create index if not exists fix_runs_open_{_TERMINAL_TAG} on fix_runs (state_at) where state not in {_TERMINAL_SQL}",
    "create index if not exists fix_runs_unnotified on fix_runs (id) where notified_state is distinct from state",
    # 수정안 만들기의 진행 정보 (앱·소스, 기준·수정 커밋, 이유, 바뀌는 칸, 영향, 비용)
    "alter table fix_runs add column if not exists work jsonb not null default '{}'",
    # 진행기가 마지막으로 제한 시간을 본 때 (한 줄). 아무도 보지 못한 사이는 제한 시간에 넣지 않는다 (skip_unwatched)
    "create table if not exists fix_watch (one boolean primary key default true check (one), at timestamptz not null default now())",
)
UNWATCHED_SECONDS = 120  # 이보다 오래 비었으면 멈춰 있던 것으로 본다 (점검은 15초마다, 배포 교체는 이보다 짧다)

COLUMNS = ("id, incident_id, kind, state, state_at, handoff, place, created_by, connection, repo, path, base_sha, branch, attempts, "
           "patch, content_hash, ci_run_id, pr_number, error, history, notified_state, created_at, work")
# 상태 이동 때 함께 바꿀 수 있는 칸
FIELDS = frozenset({"connection", "repo", "path", "base_sha", "branch", "attempts", "patch", "content_hash", "ci_run_id", "pr_number", "error", "work"})


class Invalid(ValueError):
    """요청 형식이 틀렸다 (400)."""


class Busy(Exception):
    """같은 사건이나 같은 파일에 진행 중인 수정안이 있다 (409)."""

    def __init__(self, what: str, other: str | None) -> None:
        super().__init__(what)
        self.what, self.other = what, other


def check_place(place: Any) -> dict[str, str]:
    """처음 버튼이 눌린 곳: Slack 글 {channel, ts} 또는 KubeScope 채널 {kubescope}."""
    if not isinstance(place, dict):
        raise Invalid("place 형식이 틀렸습니다")
    if place.get("kubescope"):
        ks = str(place["kubescope"])
        if not _CHANNEL.match(ks):
            raise Invalid("KubeScope 채널 형식이 틀렸습니다")
        return {"kubescope": ks}
    ch, ts = str(place.get("channel") or ""), str(place.get("ts") or "")
    if not _CHANNEL.match(ch) or not _TS.match(ts):
        raise Invalid("Slack 채널 또는 글 ts 형식이 틀렸습니다")
    thread = str(place.get("thread_ts") or "")  # 진행 글이 스레드 댓글이면 그 스레드 (diff 를 같은 스레드에 단다)
    if thread and not _TS.match(thread):
        raise Invalid("Slack 스레드 ts 형식이 틀렸습니다")
    return {"channel": ch, "ts": ts, **({"thread_ts": thread} if thread else {})}


def check_id(fix_id: Any) -> str:
    s = str(fix_id or "")
    if not _ID.match(s):
        raise Invalid("수정안 id 형식이 틀렸습니다")
    return s


Deliver = Callable[[dict[str, Any]], Awaitable[bool]]


class FixRuns:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool
        self._task: asyncio.Task | None = None

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            for stmt in SCHEMA:
                await conn.execute(stmt)

    async def spent_today(self, tz: str) -> float:
        """오늘 수정안 만들기에 쓴 LLM 비용 (work.cost_usd 합)."""
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "select coalesce(sum((work->>'cost_usd')::float8), 0) as c from fix_runs "
                "where created_at >= date_trunc('day', now() at time zone %(tz)s) at time zone %(tz)s", {"tz": tz})).fetchone()
        return float(row["c"] if isinstance(row, dict) else row[0])

    async def create(self, *, incident_id: int | None, kind: str, handoff: dict[str, Any], place: Any, user: str) -> dict[str, Any]:
        if kind not in ("config", "code"):
            raise Invalid("kind 는 config 또는 code 입니다")
        place = check_place(place)
        fid = secrets.token_hex(6)
        hist = [{"to": "queued", "by": user[:64]}]
        try:
            async with self.pool.connection() as conn:
                row = await (await conn.execute(
                    f"insert into fix_runs (id, incident_id, kind, state, handoff, place, created_by, history) values (%s, %s, %s, 'queued', %s, %s, %s, %s) returning {COLUMNS}",
                    (fid, incident_id, kind, Jsonb(handoff), Jsonb(place), user[:64], Jsonb(hist)))).fetchone()
        except errors.UniqueViolation:
            raise Busy("이 사건에 진행 중인 수정안이 있습니다", await self._open_for_incident(incident_id)) from None
        MOVES.labels("queued").inc()
        return row

    async def _open_for_incident(self, incident_id: int | None) -> str | None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(f"select id from fix_runs where incident_id = %s and state not in {_TERMINAL_SQL}", (incident_id,))).fetchone()
        return row["id"] if row else None

    async def get(self, fix_id: Any) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(f"select {COLUMNS} from fix_runs where id = %s", (check_id(fix_id),))).fetchone()

    async def update(self, fix_id: Any, *, expect: str, **fields: Any) -> dict[str, Any] | None:
        """상태는 그대로 두고 칸만 바꾼다 (지금 상태가 expect 일 때만). 진행 중의 시도 수·비용 기록용."""
        bad = set(fields) - FIELDS
        if bad or not fields:
            raise ValueError(f"바꿀 수 없는 칸: {sorted(bad)}")
        fields = {k: Jsonb(v) if isinstance(v, dict | list) else v for k, v in fields.items()}
        sets = ", ".join(f"{k} = %({k})s" for k in fields)
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                f"update fix_runs set {sets}, updated_at = now() where id = %(id)s and state = %(st)s returning {COLUMNS}",
                {"id": check_id(fix_id), "st": expect, **fields})).fetchone()

    async def move(self, fix_id: Any, dst: str, *, expect: str | frozenset[str] | set[str], note: str = "", by: str = "", **fields: Any) -> dict[str, Any] | None:
        """지금 상태가 expect 일 때만 dst 로 옮긴다. 옮겼으면 새 행, 아니면(이미 다른 곳으로 감) None.
        같은 저장소·파일의 다른 수정안이 진행 중이면 Busy."""
        srcs = {expect} if isinstance(expect, str) else set(expect)
        for s in srcs:
            pg.check(s, dst)
        fields.setdefault("error", None)  # 이유는 그 상태의 것만 (다음 상태로 가면 지운다)
        bad = set(fields) - FIELDS
        if bad:
            raise ValueError(f"바꿀 수 없는 칸: {sorted(bad)}")
        fields = {k: Jsonb(v) if isinstance(v, dict | list) else v for k, v in fields.items()}
        # 들렀다 돌아온 상태(준비됨 → 다시 쓰기 → 준비됨)도 새로 알린다: 그 사이를 알리기 전에 돌아올 수 있다
        sets = ", notified_state = nullif(notified_state, %(dst)s)" + "".join(f", {k} = %({k})s" for k in fields)
        entry = {"to": dst, **({"note": note[:300]} if note else {}), **({"by": by[:64]} if by else {})}
        params = {"id": check_id(fix_id), "dst": dst, "srcs": sorted(srcs), "entry": Jsonb([entry]), **fields}
        try:
            async with self.pool.connection() as conn:
                row = await (await conn.execute(
                    f"update fix_runs set state = %(dst)s, state_at = now(), updated_at = now(), "
                    f"history = history || jsonb_build_array(jsonb_build_object('at', now(), 'from', state) || (%(entry)s::jsonb -> 0)){sets} "
                    f"where id = %(id)s and state = any(%(srcs)s) returning {COLUMNS}", params)).fetchone()
        except errors.UniqueViolation:
            raise Busy("이 파일을 고치는 다른 수정안이 진행 중입니다", None) from None
        if row:
            MOVES.labels(dst).inc()
        return row

    async def press(self, fix_id: Any, action_id: str, user: str) -> tuple[int, dict[str, Any]]:
        """버튼 하나를 한 번 쓴다. (200, 새 행) 또는 (404 모름 · 409 지금 상태에서 안 됨, {error, state})."""
        if action_id not in pg.BUTTON_TO:
            raise Invalid("모르는 버튼입니다")
        if action_id == pg.REWORK:  # 새 진행 글을 먼저 올려야 한다
            raise Invalid("다시 고치기는 /fixes/{id}/rework 로 누릅니다")
        if action_id == pg.REVISE:  # 댓글이 함께 와야 한다
            raise Invalid("댓글로 다시 쓰기에는 고른 댓글이 있어야 합니다")
        row = await self.move(fix_id, pg.BUTTON_TO[action_id], expect=pg.BUTTON_FROM[action_id], by=user, note=pg.BUTTON_LABELS[action_id])
        if row:
            return 200, row
        cur = await self.get(fix_id)
        if cur is None:
            return 404, {"error": "없는 수정안입니다"}
        return 409, {"error": f"지금은 누를 수 없습니다 ({pg.STATES[cur['state']].label})", "state": cur["state"]}

    async def revise(self, fix_id: Any, user: str, comments: Any) -> tuple[int, dict[str, Any]]:
        """[댓글로 다시 쓰기]: 지금 초안을 두고(work.kept) 새 브랜치에 다시 쓴다. press 와 같은 모양으로 답한다."""
        picked = revise.comments(comments)
        if picked is None:
            raise Invalid("고른 댓글의 모양이 틀렸습니다")
        cur = await self.get(fix_id)
        if cur is None:
            return 404, {"error": "없는 수정안입니다"}
        if not revise.can(cur):
            why = f"다시 쓰기는 {revise.MAX_REVISIONS}번까지입니다" if cur["state"] == "ready" else pg.STATES[cur["state"]].label
            return 409, {"error": f"지금은 다시 쓸 수 없습니다 ({why})", "state": cur["state"]}
        n = len(picked)
        row = await self.move(fix_id, "writing", expect="ready", by=user, note=f"댓글 {n}개로 다시 쓰기", **revise.start(cur, picked))
        if row:  # 두 번 눌러도 한 번만: 둘째는 ready 가 아니라 옮기지 못한다
            return 200, row
        return 409, {"error": "그 사이 상태가 바뀌었습니다"}

    async def rework(self, fix_id: Any, user: str, place: Any) -> tuple[int, dict[str, Any]]:
        """[다시 고치기]: 나아지지 않은 수정안을 reworked(끝) 로 옮기고, 분석의 다음 인계서로 새 수정안을 만든다 (한 트랜잭션).
        (201, 새 수정안) 또는 (404 · 409, {error, state}). 같은 파일의 다른 수정안이 진행 중이면 Busy."""
        fid, place = check_id(fix_id), check_place(place)
        try:
            async with self.pool.connection() as conn, conn.transaction():
                cur = await (await conn.execute(f"select {COLUMNS} from fix_runs where id = %s for update", (fid,))).fetchone()
                if cur is None:
                    return 404, {"error": "없는 수정안입니다"}
                handoff = retro.child_handoff(cur) if cur["state"] == "not_improved" and pg.can_rework(cur) else None
                if handoff is None:
                    why = pg.STATES[cur["state"]].label if cur["state"] != "not_improved" else "다시 고칠 안이 없거나 다시 고치기를 다 썼습니다"
                    return 409, {"error": f"지금은 다시 고칠 수 없습니다 ({why})", "state": cur["state"]}
                child = secrets.token_hex(6)
                entry = Jsonb([{"to": "reworked", "by": user[:64], "note": f"다시 고치기 → 수정안 {child}"}])
                await conn.execute(
                    "update fix_runs set state = 'reworked', state_at = now(), updated_at = now(), error = null, work = work || %s, "
                    "history = history || jsonb_build_array(jsonb_build_object('at', now(), 'from', state) || (%s::jsonb -> 0)) where id = %s",
                    (Jsonb({"next": child}), entry, fid))
                hist = [{"to": "queued", "by": user[:64], "note": f"수정안 {fid} 을 다시 고침"}]
                row = await (await conn.execute(
                    f"insert into fix_runs (id, incident_id, kind, state, handoff, place, created_by, history) values (%s, %s, %s, 'queued', %s, %s, %s, %s) returning {COLUMNS}",
                    (child, cur["incident_id"], cur["kind"], Jsonb(handoff), Jsonb(place), user[:64], Jsonb(hist)))).fetchone()
        except errors.UniqueViolation:
            raise Busy("이 사건이나 파일에 진행 중인 다른 수정안이 있습니다", None) from None
        MOVES.labels("reworked").inc()
        MOVES.labels("queued").inc()
        return 201, row

    async def skip_unwatched(self) -> int:
        """에이전트가 내려가 있었거나 바깥 수단에 닿지 못해 보지 못한 시간만큼 머문 시간을 늦춘다. 늦춘 수정안 수.
        그대로 세면 클러스터를 껐다 켰을 때 반영을 기다리던 수정안이 모두 시간 초과로 끝난다."""
        async with self.pool.connection() as conn, conn.transaction():
            # 처음이면 마지막으로 바뀐 때부터 보지 못한 것으로 친다
            await conn.execute(f"insert into fix_watch (at) select coalesce(max(updated_at), now()) from fix_runs where state not in {_TERMINAL_SQL} on conflict do nothing")
            row = await (await conn.execute("select extract(epoch from now() - at)::float as gap from fix_watch for update")).fetchone()
            await conn.execute("update fix_watch set at = now()")
            if row["gap"] <= UNWATCHED_SECONDS:
                return 0
            cur = await conn.execute(f"update fix_runs set state_at = least(now(), state_at + make_interval(secs => %s)) where state not in {_TERMINAL_SQL}", (row["gap"],))
            return cur.rowcount

    async def overdue(self) -> list[dict[str, Any]]:
        """제한 시간을 넘긴 진행 중 수정안을 다음 상태(만료·실패)로 옮기고 옮긴 것을 돌려준다."""
        async with self.pool.connection() as conn:
            rows = await (await conn.execute(f"select id, state, state_at, now() as now from fix_runs where state not in {_TERMINAL_SQL}")).fetchall()
        out = []
        for r in rows:
            if not pg.overdue(r["state"], r["state_at"], r["now"]):
                continue
            dst = pg.on_overdue(r["state"])
            if dst is None:  # 멈추지 않고 한 번만 알린다 (PR 이 7일째 그대로): 이유를 적고 이벤트를 다시 보내게 한다
                async with self.pool.connection() as conn:
                    await conn.execute("update fix_runs set error = %s, notified_state = null, updated_at = now() where id = %s and state = %s and error is null",
                                       (f"{pg.STATES[r['state']].label} · 오래 그대로입니다", r["id"], r["state"]))
                continue
            why, fields = f"{pg.STATES[r['state']].label} 에서 제한 시간을 넘겼습니다", {}
            cur = await self.get(r["id"]) if r["state"] in revise.WRITING else None
            if cur and cur["state"] == r["state"] and revise.active(cur):  # 다시 쓰기가 늦으면 앞 초안으로
                dst, fields = "ready", revise.restore(cur, why)
            moved = await self.move(r["id"], dst, expect=r["state"], note=f"{pg.STATES[r['state']].label} 에서 제한 시간을 넘김", **{"error": why, **fields})
            if moved:
                out.append(moved)
        return out

    # ── 진행 이벤트 ──────────────────────────────────────────────────

    async def _unnotified(self, limit: int = 10) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"update fix_runs set notified_at = now(), notify_attempts = notify_attempts + 1 where id in ("
                f"select id from fix_runs where notified_state is distinct from state "
                f"and (notified_at is null or notified_at < now() - interval '10 seconds') "
                f"and (notify_attempts < 40 or notified_at < now() - interval '5 minutes') "
                f"order by updated_at limit %s for update skip locked) returning {COLUMNS}", (limit,))
            return await cur.fetchall()

    async def notify(self, deliver: Deliver) -> int:
        sent = 0
        for run in await self._unnotified():
            ok = False
            try:
                ok = await deliver(pg.event(run))
            except Exception as e:  # noqa: BLE001
                log.warning("진행 이벤트 전달 실패 fix=%s: %s", run["id"], type(e).__name__)
            if not ok:
                EVENT_FAILURES.inc()
                continue
            async with self.pool.connection() as conn:
                # 보내는 사이 상태가 또 바뀌었으면 그 상태는 다음 점검에서 보낸다
                await conn.execute("update fix_runs set notified_state = %s, notify_attempts = 0 where id = %s", (run["state"], run["id"]))
            sent += 1
        return sent

    async def recent(self, days: int = RETENTION_DAYS, limit: int = 500) -> list[dict[str, Any]]:
        """최근 days 일 안에 바뀐 수정안, 새것부터 (KubeScope 에 다시 보내 채울 때)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"select {COLUMNS} from fix_runs where updated_at > now() - make_interval(days => %s) order by updated_at desc limit %s", (days, limit))
            return await cur.fetchall()

    async def purge(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"delete from fix_runs where state in {_TERMINAL_SQL} and updated_at < now() - make_interval(days => %s)", (RETENTION_DAYS,))
            return cur.rowcount

    async def _loop(self, deliver: Deliver, every: float, paused: Callable[[], bool]) -> None:
        tick = 0
        while True:
            try:
                if not paused():
                    if n := await self.skip_unwatched():
                        log.info("보지 못한 시간을 제한 시간에서 뺌: 수정안 %d개", n)
                    await self.overdue()
                await self.notify(deliver)
                if tick % 240 == 0:
                    await self.purge()
            except Exception:  # noqa: BLE001
                log.exception("수정안 점검 실패")
            tick += 1
            await asyncio.sleep(every)

    def start(self, deliver: Deliver, every: float = 15, paused: Callable[[], bool] = lambda: False) -> None:
        """paused: 바깥 수단을 아직 확인하지 못해 수정 작업을 미루는 중인가. 그동안은 제한 시간을 보지 않는다."""
        self._task = asyncio.create_task(self._loop(deliver, every, paused))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
