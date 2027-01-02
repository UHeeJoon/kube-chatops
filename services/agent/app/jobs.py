"""조사 작업 대기열 (Postgres 테이블).

받는 것과 처리하는 것을 나눈다. n8n 은 POST /jobs 로 작업을 넣고 바로 접수 번호를 받는다. 워커가 테이블에서 하나씩 꺼내 조사하고,
끝나면 결과를 n8n webhook 으로 보낸다.

전에는 n8n 이 /investigate 를 부르고 끝날 때까지 기다렸다. 대기열은 파드 메모리의 세마포어뿐이라 에이전트가 재시작하면
진행 중이던 조사와 줄 서 있던 요청이 모두 사라졌고, 보안 알림과 단순 질문이 들어온 순서대로 섰다.

- 꺼내기: `FOR UPDATE SKIP LOCKED` 로 한 작업은 한 워커만 가져간다. 우선순위(작을수록 먼저) → 들어온 순서.
  aging_seconds 넘게 기다린 작업은 우선순위와 상관없이 맨 앞으로 온다 (알림이 계속 와도 사람의 요청이 끝없이 밀리지 않게).
- 시간 제한: 조사 하나가 timeout_seconds 를 넘으면 끊고 실패로 알린다. 전에는 n8n 의 연결 시간 제한(240초)이 이 일을 했다.
- 스레드 순서: 한 스레드에서는 가장 오래된 미완료 작업만 꺼낼 수 있다. 같은 대화 위에 조사 둘이 동시에 돌지 않는다.
- 재시도: 처리 중인 워커는 주기적으로 살아 있다는 표시(heartbeat)를 남긴다. 표시가 끊긴 작업(파드가 죽음)은 다른 워커가 다시 가져간다.
  같은 스레드로 다시 조사하므로 앞의 시도가 저장한 대화(체크포인트) 위에서 이어 간다. 시도 횟수를 넘으면 실패로 끝낸다.
- 정상 종료(배포): 처리 중이던 작업을 대기 상태로 돌려놓아 새 파드가 바로 이어받는다. 이때는 시도 횟수를 쓰지 않는다.
- 결과 전달: 한 작업의 결과는 한 번만 전달된 것으로 표시한다. n8n 이 내려가 있으면 다시 보낸다
  (처음 10분은 15초마다, 그 뒤로는 5분마다, redeliver_hours 까지. 그 뒤에는 포기하고 지표에 남긴다).
- 정리: 끝난 지 retention_days 가 지난 작업 행은 한 시간에 한 번 지운다. 대기 중이거나 처리 중인 작업은 지우지 않는다.
  (결과와 보고서는 사건 기록과 감사 로그에 따로 남는다. 이 테이블은 전달이 끝나면 다시 읽지 않는다.)

- 미루기 (수정 작업): 처리 중 CI 같은 바깥 결과를 기다려야 하면 실행 함수가 Defer(초)를 던진다. 작업은 대기 상태로 돌아가 run_after 까지
  꺼내지지 않고, 그동안 워커를 쓰지 않는다. 미룬 것은 시도로 세지 않는다. 다시 꺼낸 워커(다른 파드일 수 있음)는 같은 요청으로 처음부터 부르고,
  실행 함수가 자기 기록(fix_runs)을 보고 이어 간다.
- 종류: kind 'investigate'(조사, 기본) | 'fix'(수정). 수정 작업은 한 프로세스(파드)에 하나만 돌고, 오래 기다려도 앞으로 당기지 않는다 (조사가 늘 먼저).

한 번 이상 처리(at-least-once)다. 조사가 끝난 뒤 완료 표시 전에 파드가 죽으면 조사를 한 번 더 한다 (LLM 비용이 한 번 더 들고
사건에 보고가 하나 더 붙는다). Slack 글은 작업마다 한 번만 나간다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from collections.abc import Awaitable, Callable
from typing import Any

from prometheus_client import Counter, Gauge, Histogram
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger("agent.jobs")


def usage_limited(e: BaseException) -> bool:
    """Anthropic API 사용 한도(콘솔에서 정한 월 한도)에 걸린 실패인지. 묶인 예외(TaskGroup)와 원인 사슬까지 본다.

    이 실패는 다시 요청해도 한도를 올리기 전까지 계속 같으므로 보통 실패(500)와 나눠 알린다.
    """
    seen: set[int] = set()
    todo: list[BaseException] = [e]
    while todo:
        x = todo.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if getattr(x, "status_code", None) == 400 and "usage limits" in str(getattr(x, "message", x)):
            return True
        todo += [c for c in (x.__cause__, x.__context__) if c is not None]
        todo += list(getattr(x, "exceptions", ()))
    return False

DEPTH = Gauge("agent_jobs", "대기열의 작업 수. state: queued | running | undelivered(끝났지만 결과를 전달하지 못함)", ["state"])
OLDEST = Gauge("agent_job_oldest_queued_seconds", "가장 오래 기다린 작업의 대기 시간 (없으면 0)")
WAIT = Histogram("agent_job_wait_seconds", "작업이 들어와서 처리를 시작하기까지", ["priority"], buckets=(0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600))
OUTCOME = Counter("agent_job_outcomes_total", "작업 처리 결과. done | failed(시도 한도) | retried(끊긴 작업을 다시 가져감) | requeued(종료하며 돌려놓음) | deferred(바깥 결과를 기다리려 미룸)", ["outcome"])
DELIVERY_FAILURES = Counter("agent_job_delivery_failures_total", "결과 전달 실패 (다시 보낸다)")
ABANDONED = Gauge("agent_job_results_abandoned", "재전송 기간이 지나도록 전달하지 못한 결과 수 (보관 기간 안)")
PURGED = Counter("agent_jobs_purged_total", "보관 기간이 지나 지운 작업 행")
for _s in ("queued", "running", "undelivered"):
    DEPTH.labels(_s)
for _o in ("done", "failed", "retried", "requeued", "deferred"):
    OUTCOME.labels(_o)

SCHEMA = (
    """
    create table if not exists agent_jobs (
      id bigserial primary key,
      key text unique,
      thread_id text not null,
      priority smallint not null,
      request jsonb not null,
      context jsonb,
      status text not null default 'queued',
      attempts int not null default 0,
      worker text,
      created_at timestamptz not null default now(),
      started_at timestamptz,
      heartbeat_at timestamptz,
      finished_at timestamptz,
      status_code int,
      result jsonb,
      delivered_at timestamptz,
      delivery_attempts int not null default 0,
      delivery_tried_at timestamptz
    )
    """,
    "alter table agent_jobs add column if not exists delivery_tried_at timestamptz",
    # 종료하며 돌려놓은 횟수. requeue 는 attempts 를 되돌리므로 따로 세어 상한을 둔다 (종료가 되풀이돼도 끝없이 다시 하지 않게).
    "alter table agent_jobs add column if not exists requeues int not null default 0",
    "alter table agent_jobs add column if not exists kind text not null default 'investigate'",
    "alter table agent_jobs add column if not exists run_after timestamptz",
    "create index if not exists agent_jobs_open on agent_jobs (priority, id) where status in ('queued', 'running')",
    "create index if not exists agent_jobs_undelivered on agent_jobs (id) where delivered_at is null and status in ('done', 'failed')",
)

CLAIM = """
update agent_jobs set status = 'running', attempts = attempts + 1, worker = %(worker)s, started_at = now(), heartbeat_at = now()
where id = (
  select j.id from agent_jobs j
  where ((j.status = 'queued' and (j.run_after is null or j.run_after <= now()))
         or (j.status = 'running' and j.heartbeat_at < now() - make_interval(secs => %(stale)s)))
    and not exists (select 1 from agent_jobs o where o.thread_id = j.thread_id and o.status in ('queued', 'running') and o.id < j.id)
    and (j.kind <> 'fix' or not exists (select 1 from agent_jobs r where r.kind = 'fix' and r.status = 'running' and r.worker = %(worker)s
                                         and r.heartbeat_at >= now() - make_interval(secs => %(stale)s)))
  order by case when j.kind <> 'fix' and j.created_at < now() - make_interval(secs => %(aging)s) then -1 else j.priority end, j.id
  for update of j skip locked
  limit 1)
returning id, thread_id, priority, kind, request, context, attempts, requeues,
  extract(epoch from now() - greatest(created_at, coalesce(run_after, created_at)))::float as waited
"""

class Defer(Exception):  # noqa: N818 — 오류가 아니라 "나중에 다시" 신호
    """실행 함수가 던지면 작업을 seconds 뒤로 미룬다 (CI 기다리기 등)."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"{seconds}초 뒤 다시")
        self.seconds = max(1.0, float(seconds))


Run = Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]
Deliver = Callable[[dict[str, Any]], Awaitable[bool]]


def envelope(job: dict[str, Any]) -> dict[str, Any]:
    """결과 전달 본문. context 는 넣은 쪽(n8n)이 맡긴 것을 그대로 돌려준다 (어느 Slack 글을 고칠지 등)."""
    return {"job_id": job["id"], "status_code": job["status_code"], "result": job.get("result") or {}, "context": job.get("context") or {},
            "attempts": job.get("attempts", 1)}


class Jobs:
    def __init__(self, pool: AsyncConnectionPool, *, stale_seconds: int = 60, heartbeat_seconds: int = 10, max_attempts: int = 2, max_requeues: int = 5,
                 retention_days: int = 7, timeout_seconds: float = 300, aging_seconds: int = 120, redeliver_hours: int = 24) -> None:
        self.pool = pool
        self.retention_days, self.timeout_seconds, self.aging_seconds, self.redeliver_hours = retention_days, timeout_seconds, aging_seconds, redeliver_hours
        self.stale_seconds, self.heartbeat_seconds, self.max_attempts, self.max_requeues = stale_seconds, heartbeat_seconds, max_attempts, max_requeues
        self.worker = f"{socket.gethostname()}-{os.getpid()}"
        self.wake = asyncio.Event()
        self.stopping = False
        self._tasks: list[asyncio.Task] = []

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            for stmt in SCHEMA:
                await conn.execute(stmt)

    # ── 넣기, 읽기 ───────────────────────────────────────────────────

    async def enqueue(self, *, thread_id: str, priority: int, request: dict[str, Any], context: dict[str, Any] | None, key: str | None,
                      kind: str = "investigate") -> dict[str, Any]:
        """작업을 넣는다. 같은 key 로 두 번 넣으면(넣는 쪽의 재시도) 처음 것을 돌려준다."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "insert into agent_jobs (key, thread_id, priority, request, context, kind) values (%s, %s, %s, %s, %s, %s) on conflict (key) do nothing returning id",
                (key, thread_id, priority, Jsonb(request), Jsonb(context or {}), kind))
            row = await cur.fetchone()
            created = row is not None
            if row is None:
                row = await (await conn.execute("select id from agent_jobs where key = %s", (key,))).fetchone()
            ahead = await (await conn.execute("select count(*) as n from agent_jobs where status in ('queued', 'running') and id < %s", (row["id"],))).fetchone()
        self.wake.set()
        return {"job_id": row["id"], "created": created, "ahead": ahead["n"]}

    async def get(self, job_id: int) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select id, thread_id, priority, status, attempts, created_at, started_at, finished_at, status_code, result, delivered_at from agent_jobs where id = %s",
                (job_id,))
            return await cur.fetchone()

    # ── 꺼내기, 끝내기 ───────────────────────────────────────────────

    async def claim(self) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(CLAIM, {"worker": self.worker, "stale": self.stale_seconds, "aging": self.aging_seconds})).fetchone()

    async def _beat(self, job_id: int) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            try:
                async with self.pool.connection() as conn:
                    await conn.execute("update agent_jobs set heartbeat_at = now() where id = %s and status = 'running' and worker = %s", (job_id, self.worker))
            except Exception:  # noqa: BLE001 — 한 번 놓쳐도 다음에 다시 남긴다
                log.warning("heartbeat 실패 job=%s", job_id)

    async def finish(self, job_id: int, status_code: int, result: dict[str, Any]) -> dict[str, Any] | None:
        """내가 처리하던 작업만 끝낸다. heartbeat 가 끊겨 다른 워커가 가져간 작업이면 None (그 워커의 결과가 전달된다)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                # 수정 작업의 결과는 진행 이벤트(fix_runs)로 나가므로 전달한 것으로 친다
                # 묻는 사람의 토큰은 일이 끝나면 지운다 (행은 retention_days 동안 남고 백업에도 들어간다)
                "update agent_jobs set status = %s, status_code = %s, result = %s, finished_at = now(), request = request #- '{delegation,token}', "
                "delivered_at = case when kind = 'fix' then now() else delivered_at end where id = %s and status = 'running' and worker = %s "
                "returning id, kind, status_code, result, context, attempts",
                ("done" if status_code < 500 else "failed", status_code, Jsonb(result), job_id, self.worker))
            return await cur.fetchone()

    async def defer(self, job_id: int, seconds: float) -> None:
        """내가 처리하던 작업을 seconds 뒤로 미룬다. 시도로 세지 않는다."""
        async with self.pool.connection() as conn:
            await conn.execute("update agent_jobs set status = 'queued', attempts = greatest(attempts - 1, 0), worker = null, "
                               "run_after = now() + make_interval(secs => %s) where id = %s and status = 'running' and worker = %s",
                               (seconds, job_id, self.worker))
        OUTCOME.labels("deferred").inc()

    async def requeue(self, job_id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("update agent_jobs set status = 'queued', attempts = greatest(attempts - 1, 0), requeues = requeues + 1, worker = null where id = %s and status = 'running' and worker = %s",
                               (job_id, self.worker))
        OUTCOME.labels("requeued").inc()

    # ── 결과 전달 ────────────────────────────────────────────────────

    async def _deliver(self, job: dict[str, Any], deliver: Deliver) -> None:
        ok = False
        try:
            ok = await deliver(envelope(job))
        except Exception as e:  # noqa: BLE001
            log.warning("결과 전달 실패 job=%s: %s: %s", job["id"], type(e).__name__, e)
        if not ok:
            DELIVERY_FAILURES.inc()
        async with self.pool.connection() as conn:
            # 실패한 시도가 다른 복제본의 성공 기록을 지우지 않게, 성공일 때만 delivered_at 을 쓴다.
            await conn.execute("update agent_jobs set delivery_attempts = delivery_attempts + 1, delivery_tried_at = now(), delivered_at = case when %s then coalesce(delivered_at, now()) else delivered_at end where id = %s",
                               (ok, job["id"]))

    async def _redeliver(self, deliver: Deliver, fast_attempts: int = 40) -> None:
        """전달하지 못한 결과를 다시 보낸다. 방금 끝난 것(20초 안)은 워커가 보내는 중일 수 있어 건너뛴다.
        복제본이 여럿이라 같은 행을 둘이 보내지 않게, 행을 잠그고(SKIP LOCKED) 시도 시각을 먼저 적어 잡아 둔다."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "update agent_jobs set delivery_tried_at = now() where id in ("
                "select id from agent_jobs where delivered_at is null and status in ('done', 'failed') "
                "and finished_at between now() - make_interval(hours => %s) and now() - interval '20 seconds' "
                "and (delivery_tried_at is null or delivery_tried_at < now() - interval '10 seconds') "
                "and (delivery_attempts < %s or delivery_tried_at < now() - interval '5 minutes') order by id limit 10 for update skip locked) "
                "returning id, status_code, result, context, attempts", (self.redeliver_hours, fast_attempts))
            rows = sorted(await cur.fetchall(), key=lambda j: j["id"])
        for job in rows:
            await self._deliver(job, deliver)

    async def purge(self) -> int:
        """끝난 지 오래된 작업을 지운다. retention_days 가 0 이하면 지우지 않는다."""
        if self.retention_days <= 0:
            return 0
        async with self.pool.connection() as conn:
            cur = await conn.execute("delete from agent_jobs where status in ('done', 'failed') and finished_at < now() - make_interval(days => %s)", (self.retention_days,))
            n = cur.rowcount
        if n:
            PURGED.inc(n)
            log.info("지난 작업 %s건 정리 (보관 %s일)", n, self.retention_days)
        return n

    async def _gauges(self) -> None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "select count(*) filter (where status = 'queued') as queued, count(*) filter (where status = 'running') as running, "
                "count(*) filter (where status in ('done', 'failed') and delivered_at is null and finished_at > now() - make_interval(hours => %(h)s)) as undelivered, "
                "count(*) filter (where status in ('done', 'failed') and delivered_at is null and finished_at <= now() - make_interval(hours => %(h)s)) as abandoned, "
                "coalesce(extract(epoch from now() - min(created_at) filter (where status = 'queued')), 0)::float as oldest from agent_jobs "
                "where status in ('queued', 'running') or delivered_at is null", {"h": self.redeliver_hours})).fetchone()
        for s in ("queued", "running", "undelivered"):
            DEPTH.labels(s).set(row[s])
        OLDEST.set(row["oldest"])
        ABANDONED.set(row["abandoned"])

    # ── 워커 ─────────────────────────────────────────────────────────

    async def _work(self, run: Run, deliver: Deliver) -> None:
        while not self.stopping:
            try:
                job = await self.claim()
                if job is not None:
                    await self._handle(job, run, deliver)
                    continue
            except Exception:  # noqa: BLE001 — DB 가 잠시 끊겨도 워커는 계속 돈다. 처리 중이던 작업은 표시가 끊겨 다시 꺼내진다
                log.exception("워커 오류 (계속 돈다)")
                await asyncio.sleep(1)  # DB 가 내려가 있을 때 빠르게 헛돌지 않게
                continue
            self.wake.clear()
            try:  # 새 작업이 들어오면 바로, 아니면 주기적으로 (끊긴 작업 확인)
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except TimeoutError:
                pass

    async def _handle(self, job: dict[str, Any], run: Run, deliver: Deliver) -> None:
        WAIT.labels(str(job["priority"])).observe(job["waited"])
        if job["attempts"] > 1:
            OUTCOME.labels("retried").inc()
            log.warning("끊긴 작업을 다시 처리 job=%s attempts=%s thread=%s", job["id"], job["attempts"], job["thread_id"])
        beat = asyncio.create_task(self._beat(job["id"]))
        try:
            if job["attempts"] > self.max_attempts:
                code, result = 500, {"error": f"조사가 {self.max_attempts}번 중간에 끊겼습니다"}
            elif job.get("requeues", 0) > self.max_requeues:
                code, result = 500, {"error": f"조사가 종료로 {job['requeues']}번 미뤄졌습니다"}
            else:
                code, result = await asyncio.wait_for(run(job["request"]), timeout=self.timeout_seconds)
        except asyncio.CancelledError:
            beat.cancel()
            await asyncio.shield(self.requeue(job["id"]))
            raise
        except Defer as d:
            beat.cancel()
            await asyncio.shield(self.defer(job["id"], d.seconds))
            return
        except TimeoutError:
            log.error("작업 시간 초과 job=%s thread=%s (%ss)", job["id"], job["thread_id"], self.timeout_seconds)
            code, result = 504, {"error": f"조사가 {int(self.timeout_seconds)}초 안에 끝나지 않았습니다"}
        except Exception as e:  # noqa: BLE001
            if usage_limited(e):
                log.error("작업 실패: Anthropic API 사용 한도 job=%s", job["id"])
                code, result = 503, {"error": "api_usage_limit"}
            else:
                log.exception("작업 처리 실패 job=%s", job["id"])
                code, result = 500, {"error": type(e).__name__}
        finally:
            beat.cancel()
        # 결과 기록은 종료 신호로 끊기지 않게 한다. 끊기면 작업이 running 으로 남아 같은 조사를 처음부터 다시 한다.
        done = await asyncio.shield(self.finish(job["id"], code, result))
        if done is None:
            log.warning("작업을 다른 워커가 가져감 job=%s (결과를 버린다)", job["id"])
            return
        OUTCOME.labels("done" if code < 500 else "failed").inc()
        if done.get("kind") != "fix":
            await self._deliver(done, deliver)

    async def _housekeep(self, deliver: Deliver) -> None:
        tick = 0
        while True:
            try:
                await self._redeliver(deliver)
                await self._gauges()
                if tick % 240 == 0:  # 시작할 때 한 번, 그 뒤 한 시간마다
                    await self.purge()
            except Exception:  # noqa: BLE001
                log.exception("대기열 점검 실패")
            tick += 1
            await asyncio.sleep(15)

    def start(self, run: Run, deliver: Deliver, workers: int) -> None:
        self._tasks = [asyncio.create_task(self._work(run, deliver)) for _ in range(workers)] + [asyncio.create_task(self._housekeep(deliver))]

    async def stop(self, grace: float = 40) -> None:
        """새 작업은 꺼내지 않고, 처리 중인 조사가 끝나기를 grace 초까지 기다린다. 그래도 남은 것은 대기 상태로 돌려놓는다."""
        self.stopping = True
        self.wake.set()
        workers = self._tasks[:-1]
        if workers:
            await asyncio.wait(workers, timeout=grace)
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
