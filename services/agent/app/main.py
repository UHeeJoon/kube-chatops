"""agent — LangGraph 조사 에이전트 HTTP API (n8n 이 호출).

POST /route        {text}                               → {intent, target, reply, usage}
POST /investigate  {thread_id, question, alert?}        → {thread_id, report, usage, stopped_by}  (끝날 때까지 기다린다. 평가 스크립트용)
POST /jobs         {thread_id, question, alert?, context?, key?} → 202 {job_id, ahead}  (대기열에 넣는다. 결과는 n8n webhook 으로 간다)
GET  /jobs/{id}                                         → 작업 상태와 결과
GET  /incidents    ?limit=                              → 최근 사건 목록 (조사 보고서를 사건 단위로 묶은 기록)
GET  /incidents/{id}                                    → 사건 하나 (보고 전부 + 마크다운)
POST /fixes        {incident_id | handoff, place, user_id} → 201 {fix_run}  (수정안 만들기. 꺼져 있으면 503, 인계서가 없거나 틀리면 422, 진행 중이면 409. handoff 는 KubeScope 화면에서 시작한 것)
GET  /fixes/{id}                                        → 수정안 상태와 진행 기록
POST /fixes/{id}/use {action_id, user_id}               → 버튼 한 번 (PR 올리기·버리기·다시 만들기·되돌리기)
GET  /healthz      인증 없음
메트릭은 별도 포트 :9090/metrics (prometheus_client).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
import weakref
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from typing import Any, Literal

from .telemetry import setup_tracing

_provider = setup_tracing()  # graph/toolbox 가 tracer 를 잡기 전에 전역 프로바이더를 등록

import anthropic  # noqa: E402
import httpx2  # noqa: E402
from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver  # noqa: E402
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor  # noqa: E402
from prometheus_client import Counter, Histogram, start_http_server  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from psycopg_pool import AsyncConnectionPool  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from . import graph as g  # noqa: E402
from . import handoff as fixhandoff  # noqa: E402
from . import aftermerge, codecheck, codefix, fixwork, newfile, progress, retro, revise  # noqa: E402
from .budget import Ledger, Usage  # noqa: E402
from .config import settings  # noqa: E402
from .fixruns import Busy, FixRuns  # noqa: E402
from .fixruns import Invalid as FixInvalid  # noqa: E402
from .argocd import ArgoCD, Owner, Source  # noqa: E402
from .argocd import Unavailable as ArgoUnavailable  # noqa: E402
from .dryrun import DryRun  # noqa: E402
from .dryrun import Unavailable as ApiUnavailable  # noqa: E402
from .gateway import Gateway  # noqa: E402
from .gateway import Denied as GatewayDenied  # noqa: E402
from .gateway import Unavailable as GatewayUnavailable  # noqa: E402
from .jobs import Defer, Jobs  # noqa: E402
from .locate import NotTarget, locate  # noqa: E402
from .incidents import Incidents, busy_answer, repeat_answer, search_document, snapshot, to_markdown, tool_trace  # noqa: E402
from .models import alert_name, job_priority, thread_block, thread_context  # noqa: E402
from .proposals import Invalid, Proposals  # noqa: E402
from .safety import clean_text, guard_tool_text  # noqa: E402
from .scope import AgentScope, Delegation, note, note_bot  # noqa: E402
from .toolbox import Toolbox  # noqa: E402

logging.basicConfig(level=logging.INFO, format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}')
log = logging.getLogger("agent")

REQUESTS = Counter("agent_requests_total", "API 요청 수", ["api", "status"])
DURATION = Histogram("agent_request_duration_seconds", "API 처리 시간", ["api"], buckets=(1, 2.5, 5, 10, 20, 40, 60, 120, 180, 300))
STOPS = Counter("agent_investigation_stops_total", "조사 종료 이유", ["reason"])
REQUESTS.labels("jobs", "202")
for _api in ("route", "investigate"):  # 0 으로 미리 생성 (budget.py 주석 참고)
    DURATION.labels(_api)
    for _status in ("200", "401", "429", "500"):
        REQUESTS.labels(_api, _status)
for _reason in ("done", "llm_calls", "tool_calls", "time", "cost", "refusal", "repeat"):
    STOPS.labels(_reason)


class InvestigateIn(BaseModel):
    thread_id: str = Field(min_length=1, max_length=200, description="Slack thread_ts 등. 같은 값이면 대화가 이어진다")
    question: str = Field(min_length=1, max_length=4000)
    alert: dict[str, Any] | None = None
    mode: Literal["investigate", "answer"] = Field("investigate", description="answer: 단순 조회. 짧은 답, 보고서 없음")
    delegation: Delegation | None = Field(default=None, description="KubeScope 질문: 묻는 사람의 토큰과 조회 범위. 있으면 그 권한 밖은 조회하지 않는다")
    history: str | None = Field(default=None, max_length=9000, description="스레드의 앞 글 (gateway 가 읽은 것). 대화에 없는 줄만 붙인다")


class JobIn(InvestigateIn):
    context: dict[str, Any] | None = Field(default=None, description="결과와 함께 그대로 돌려받을 값 (어느 Slack 글을 고칠지 등)")
    key: str | None = Field(default=None, max_length=200, description="같은 key 로 다시 넣으면 처음 작업을 돌려준다 (넣는 쪽의 재시도 대비)")


class RouteIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    thread_id: str | None = Field(default=None, max_length=200, description="있으면 그 스레드의 바로 앞 질문과 답을 함께 보고 분류한다")
    history: str | None = Field(default=None, max_length=9000, description="Slack 스레드의 앞 글. 있으면 함께 보고 분류한다")


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = AsyncConnectionPool(
        settings.pg_conninfo(), min_size=1, max_size=5, open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await pool.open(wait=True, timeout=30)
    saver = AsyncPostgresSaver(pool)
    await saver.setup()
    ledger = Ledger(pool)
    await ledger.setup()
    incidents = Incidents(pool)
    await incidents.setup()
    proposals = Proposals(pool)
    await proposals.setup()
    fixes = FixRuns(pool)
    await fixes.setup()
    app.state.pool, app.state.ledger, app.state.incidents, app.state.proposals, app.state.fixes = pool, ledger, incidents, proposals, fixes
    app.state.graph = g.build(saver)
    app.state.sem = asyncio.Semaphore(settings.max_concurrent)
    app.state.thread_locks = weakref.WeakValueDictionary()  # thread_id → Lock. 쓰는 요청이 없으면 사라진다
    jobs = Jobs(pool, stale_seconds=settings.job_stale_seconds, max_attempts=settings.job_max_attempts, retention_days=settings.job_retention_days,
                timeout_seconds=settings.job_timeout_seconds, aging_seconds=settings.job_aging_seconds, redeliver_hours=settings.job_redeliver_hours)
    await jobs.setup()
    app.state.jobs = jobs
    # 워커보다 먼저 정해 둔다: 워커는 시작하자마자 미뤄 둔 수정 작업을 꺼낸다
    app.state.fix_tools, app.state.fix_blocked, app.state.fix_pending = None, "바깥 수단을 아직 확인하지 못했습니다", True
    jobs.start(lambda req: _run_job(app.state, req), _deliver_result, workers=settings.max_concurrent)
    fixes.start(_deliver_fix_event, paused=lambda: settings.fix_enabled and app.state.fix_pending)
    # 바깥 수단(Argo CD·gateway 토큰, dry-run 계정)은 꺼져 있어도 확인해 로그로 남긴다 (켜기 전에 연결을 확인할 수 있게)
    first = asyncio.Event()
    fix_setup = asyncio.create_task(_fix_setup_loop(app.state, first))
    try:  # 보통은 몇 초 안에 끝난다. 늦으면 기다리지 않고 뜬다 (클러스터를 켤 때 Argo CD 가 더 늦게 뜬다)
        await asyncio.wait_for(first.wait(), timeout=20)
    except TimeoutError:
        log.warning("수정안 바깥 수단 확인이 길어져 먼저 뜹니다")
    # KubeScope 의 수정안 화면 채우기: 그 화면이 생기기 전에 만든 것과, KubeScope 가 꺼져 있던 사이에 바뀐 것을 다시 보낸다.
    # 같은 id 면 KubeScope 가 고치므로 뜰 때마다 보내도 된다. 기다리지 않는다 (뜨는 것을 늦추지 않게)
    backfill = asyncio.create_task(_kubescope_backfill(fixes)) if settings.agent_repo_token else None
    indexing = asyncio.create_task(_index_loop(incidents)) if settings.runbook_ingest_url and settings.mcp_token_runbook else None
    start_http_server(settings.metrics_port)
    log.info("agent ready")
    yield
    if backfill and not backfill.done():
        backfill.cancel()
    fix_setup.cancel()
    if indexing:
        indexing.cancel()
    await fixes.stop()
    await jobs.stop()  # 풀을 닫기 전에: 남은 작업을 대기 상태로 돌려놓는 데 DB 가 필요하다
    if _background:
        await asyncio.wait(_background, timeout=10)
    await pool.close()
    if _provider:
        _provider.shutdown()


app = FastAPI(title="kube-chatops agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz")
def _api(request: Request) -> str:
    """지표 라벨용 API 이름. 경로의 첫 마디만 쓴다 (jobs/12, incidents/7 처럼 번호가 라벨이 되면 시계열이 끝없이 늘어난다)."""
    return request.url.path.strip("/").split("/")[0] or "root"


EXPECTED = f"Bearer {settings.api_token.get_secret_value()}".encode()


def require_token(request: Request) -> None:
    got = request.headers.get("authorization", "").encode()
    if not hmac.compare_digest(got, EXPECTED):
        REQUESTS.labels(_api(request), "401").inc()
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})


async def check_budget(request: Request) -> None:
    await _check_budget(request.app.state, _api(request))


async def _check_budget(state: Any, api: str) -> None:
    spent = await state.ledger.spent_today()
    if spent >= settings.daily_budget_usd:
        REQUESTS.labels(api, "429").inc()
        raise HTTPException(429, f"오늘 LLM 예산(${settings.daily_budget_usd:.2f})을 다 썼습니다. 사용: ${spent:.2f}")


def _usage(u: Usage) -> dict[str, Any]:
    return {"cost_usd": round(u.cost_usd, 4), "llm_calls": u.llm_calls, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens}


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.post("/route", dependencies=[Depends(require_token), Depends(check_budget)])
async def route(body: RouteIn, request: Request) -> dict:
    usage = Usage()
    with DURATION.labels("route").time():
        saved = None
        if body.thread_id:
            try:  # 앞 대화를 읽지 못하면 메시지만으로 분류한다
                snap = await request.app.state.graph.aget_state({"configurable": {"thread_id": body.thread_id}})
                saved = thread_context(snap.values)
            except Exception:  # noqa: BLE001
                log.exception("스레드 기록 읽기 실패 thread=%s", body.thread_id)
        history = guard_tool_text(body.history)[0] if body.history else None
        result = await g.route(body.text, request.app.state.ledger, usage, thread_block(saved, history))
    REQUESTS.labels("route", "200").inc()
    return {**result, "usage": _usage(usage)}


@app.post("/investigate", dependencies=[Depends(require_token), Depends(check_budget)])
async def investigate(body: InvestigateIn, request: Request) -> dict:
    return await _investigate(request.app.state, body)


@app.post("/jobs", status_code=202, dependencies=[Depends(require_token), Depends(check_budget)])
async def jobs_enqueue(body: JobIn, request: Request) -> dict:
    req = body.model_dump(include={"thread_id", "question", "alert", "mode", "history"})
    if body.delegation is not None:  # 토큰은 작업이 끝날 때까지 작업 표에 있다 (15분짜리. 끝나면 jobs.finish 가 지운다)
        req["delegation"] = {"token": body.delegation.token.get_secret_value() if body.delegation.token else None, "scope": body.delegation.scope.model_dump()}
    out = await request.app.state.jobs.enqueue(thread_id=body.thread_id, priority=job_priority(body.alert), request=req, context=body.context, key=body.key)
    REQUESTS.labels("jobs", "202").inc()
    return out


@app.get("/jobs/{job_id}", dependencies=[Depends(require_token)])
async def jobs_get(job_id: int, request: Request) -> dict:
    job = await request.app.state.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, f"작업 #{job_id} 이 없습니다")
    return job


async def _run_job(state: Any, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """워커가 부른다. /investigate 와 같은 일을 하고 (HTTP 상태, 본문) 으로 돌려준다. 수정 작업은 _run_fix 로."""
    if "fix_run" in req:
        return await _run_fix(state, str(req["fix_run"]))
    try:
        return 200, await _investigate(state, InvestigateIn(**req))
    except HTTPException as e:  # 예산 소진(429) 은 실패가 아니라 결과다 (횟수는 _check_budget 이 셌다)
        return e.status_code, {"error": str(e.detail)}
    except Exception:
        REQUESTS.labels("investigate", "500").inc()
        raise


async def _kubescope_backfill(fixes: FixRuns) -> int:
    """최근 30일의 수정안을 KubeScope 로 보낸다. 넘긴 수. 하나가 실패해도 나머지는 보내고, gateway 에 못 닿으면 그만둔다."""
    gw = Gateway(settings.gateway_url, settings.agent_repo_token.get_secret_value()) if settings.agent_repo_token else None
    if gw is None:
        return 0
    sent = 0
    try:
        for run in await fixes.recent():
            snap = progress.kubescope(run)
            if snap is None:
                continue
            try:
                sent += await gw.kubescope_fix(snap)
            except GatewayDenied as e:
                log.warning("KubeScope 수정안 다시 보내기 거절 id=%s: %s", run["id"], e)
    except GatewayUnavailable as e:
        log.warning("KubeScope 수정안 다시 보내기 멈춤: %s", e)
    except Exception:  # noqa: BLE001 — 뜨는 것과 상관없는 일이라 남기고 넘어간다
        log.exception("KubeScope 수정안 다시 보내기 실패")
    log.info("KubeScope 수정안 다시 보냄 %d개", sent)
    return sent


async def _fix_tools() -> tuple[tuple[ArgoCD, Gateway, DryRun] | None, str | None, bool]:
    """수정 모드가 쓸 바깥 수단, 못 쓰면 그 이유, 다시 확인하면 나아질 수 있는지(지금 닿지 못할 뿐인지). dry-run 계정이 dry-run 만 되는지, Argo CD·gateway 에 닿는지 본다."""
    if not settings.argocd_token or not settings.agent_repo_token:
        return None, "ARGOCD_TOKEN·AGENT_REPO_TOKEN 이 없습니다", False
    dry = DryRun()
    argo = ArgoCD(settings.argocd_url, settings.argocd_token.get_secret_value())
    gw = Gateway(settings.gateway_url, settings.agent_repo_token.get_secret_value())
    try:
        problem = await dry.self_check(settings.fix_dryrun_check_namespace)
        if not problem:
            apps, conns = len(await argo.apps()), await gw.connections()
            log.info("수정안 바깥 수단: Argo CD 앱 %d개, agent 가 쓸 수 있는 연결 %s", apps, sorted(conns))
    except (ApiUnavailable, ArgoUnavailable, GatewayUnavailable, GatewayDenied) as e:
        return None, str(e), True
    if problem:
        return None, problem, False
    return (argo, gw, dry), None, False


async def _fix_setup(state: Any) -> None:
    """바깥 수단과 인계서 도구를 확인해 state 에 둔다. 지금 닿지 못할 뿐이면 fix_pending 으로 남겨 다시 확인하게 한다."""
    try:
        tools, problem, again = await _fix_tools()
        if settings.fix_enabled and not problem:
            # 인계서 도구를 API 가 받는지 먼저 본다. 거절하면 조사는 원래 도구로 계속하고 수정안만 막는다.
            try:
                problem = await g.enable_handoff()
            except anthropic.APIError as e:  # API 에 닿지 못함·사용 한도: 에이전트는 떠야 하고, 거절이 아니므로 다시 본다
                problem, again = f"Anthropic API 확인 실패: {type(e).__name__}", True
    except Exception as e:  # noqa: BLE001
        log.exception("수정안 바깥 수단 확인 중 오류")
        tools, problem, again = None, f"확인 중 오류: {type(e).__name__}", True
    state.fix_tools, state.fix_blocked, state.fix_pending = tools, problem, again


async def _fix_setup_loop(state: Any, first: asyncio.Event, delay: float = 15) -> None:
    """될 때까지 확인한다. 전에는 뜰 때 한 번만 봐서, 그때 Argo CD 가 없으면 재시작 전까지 수정안이 막혔다."""
    while True:
        await _fix_setup(state)
        log.info("수정안 루프 %s, 바깥 수단 %s", "켜짐" if settings.fix_enabled else "꺼짐",
                 ("못 씀: " + state.fix_blocked + (f" ({delay:.0f}초 뒤 다시 확인)" if state.fix_pending else "")) if state.fix_blocked else "준비됨")
        first.set()
        if not state.fix_pending:
            return
        await asyncio.sleep(delay)
        delay = min(delay * 2, 300)


def _source(w: dict[str, Any]) -> Source:
    return Source(**w["source"])


async def _fix_fail(state: Any, run: dict[str, Any], error: str, **fields: Any) -> None:
    """끝내고 fix/ 브랜치를 지운다 (만들었으면). 댓글로 다시 쓰던 중이면 끝내지 않고 앞 초안으로 돌아간다."""
    if revise.active(run):
        w = fields.get("work") or run["work"]
        moved = await state.fixes.move(run["id"], "ready", expect=run["state"], note="앞 초안으로 돌아감", **revise.restore(run, error, w))
        if moved and state.fix_tools:
            for b in revise.branches(run, old=False):
                await fixwork.discard_branch(state.fix_tools[1], run["connection"], b)
        return
    await state.fixes.move(run["id"], "failed", expect=run["state"], error=error[:1000], **fields)
    w = fields.get("work") or run.get("work") or {}
    if w.get("commit") and state.fix_tools:
        await fixwork.discard_branch(state.fix_tools[1], run["connection"], run["branch"])
        if w.get("repro_commit"):
            await fixwork.discard_branch(state.fix_tools[1], run["connection"], f"{run['branch']}-repro")


async def _fix_ready(state: Any, run: dict[str, Any], note: str) -> dict[str, Any] | None:
    """검사를 모두 통과했다 → ready. 댓글로 다시 쓴 것이면 앞 초안의 브랜치를 지운다."""
    if not revise.active(run):
        return await state.fixes.move(run["id"], "ready", expect="waiting_ci", note=note)
    moved = await state.fixes.move(run["id"], "ready", expect="waiting_ci", note=f"댓글로 다시 씀 · {note}", **revise.finish(run))
    if moved:
        for b in revise.branches(run, new=False):
            await fixwork.discard_branch(state.fix_tools[1], run["connection"], b)
    return moved


async def _fix_write_new(state: Any, run: dict[str, Any]) -> dict[str, Any] | None:
    """writing (새 리소스): 화면에서 쓴 YAML 을 새 파일로, kustomization 이 있으면 resources 에 한 줄 더해 커밋 → checking.
    모델은 쓰지 않는다 (LLM 비용 없음)."""
    _, gw, _ = state.fix_tools
    w = dict(run.get("work") or {})
    t = run["handoff"]["targets"][0]
    text = run["handoff"]["create"]["manifest"]
    if newfile.parse(text, t)[0] is None:
        await _fix_fail(state, run, "YAML 이 요청과 다릅니다")
        return None
    if await gw.read(run["connection"], run["path"], w["base_branch"]):
        await _fix_fail(state, run, f"{run['path']} 가 그새 생겼습니다")
        return None
    diff = newfile.file_diff(run["path"], "", text)
    kust = None
    if w.get("kustomization"):
        got = await gw.read(run["connection"], w["kustomization"], w["base_branch"])
        try:
            if not got:
                raise ValueError(f"{w['kustomization']} 를 읽지 못했습니다")
            kust = newfile.add_to_kustomization(got[0], run["path"].rsplit("/", 1)[-1])
        except ValueError as e:
            await _fix_fail(state, run, str(e))
            return None
        diff += newfile.file_diff(w["kustomization"], got[0], kust)
    title = f"새 {t['kind']} {t['namespace']}/{t['name']}"
    msg = f"{title} (kube-chatops 수정안 {run['id']})"
    base_commit, commit = await fixwork.commit(gw, run["connection"], w["base_branch"], run["branch"], run["path"], text, msg)
    if kust is not None:
        _, commit = await fixwork.commit(gw, run["connection"], w["base_branch"], run["branch"], w["kustomization"], kust, msg)
    w.update(reason="KubeScope 만들기 화면에서 쓴 YAML 을 새 파일로 넣습니다" + (" (kustomization 에 더함)" if kust is not None else ""),
             title=title, changes=[f"{run['path']}: 새 파일"] + ([f"{w['kustomization']}: resources 에 한 줄"] if kust is not None else []),
             impact=[f"{t['kind']} {t['namespace']}/{t['name']} 를 새로 만듭니다"], base_commit=base_commit, commit=commit)
    return await state.fixes.move(run["id"], "checking", expect="writing", note="새 파일", attempts=run["attempts"] + 1, base_sha="",
                                  patch=diff[:60000], content_hash=hashlib.sha256(text.encode()).hexdigest(), work=w)


async def _fix_write(state: Any, run: dict[str, Any]) -> dict[str, Any] | None:
    """writing: 모델이 바꿀 부분을 내고, 코드가 적용·파일 검사, 통과하면 fix/ 브랜치에 커밋 → checking.
    검사에 걸리면 이유를 돌려 다시 쓴다 (attempts 까지)."""
    fixes: FixRuns = state.fixes
    _, gw, _ = state.fix_tools
    w = dict(run.get("work") or {})
    if w.get("create"):
        return await _fix_write_new(state, run)
    budget = settings.daily_budget_usd
    if await state.ledger.spent_today() >= budget or await fixes.spent_today(settings.budget_timezone) >= budget * settings.fix_budget_share:
        await _fix_fail(state, run, "오늘 수정안에 쓸 LLM 예산을 다 썼습니다")
        return None
    got = await gw.read(run["connection"], run["path"], w["base_branch"])
    if not got:
        await _fix_fail(state, run, f"{run['path']} 를 읽지 못했습니다 (지워졌거나 옮겨짐)")
        return None
    text, sha = got
    ctx = g.Ctx(toolbox=None, ledger=state.ledger, usage=Usage())  # type: ignore[arg-type]
    feedback, attempts = run.get("error"), run["attempts"]
    try:
        while attempts < settings.fix_max_attempts:
            attempts += 1
            resp = await g._llm(ctx, "fix_write", model=settings.fix_model, effort=settings.fix_effort, system=revise.system(fixwork.WRITE_SYSTEM, run),
                                messages=[{"role": "user", "content": revise.prompt(fixwork.prompt(run["handoff"], run["path"], w["source"]["kind"],
                                                                                                   w.get("app", ""), text, feedback), run, fixwork.mask)}],
                                output_config={"format": {"type": "json_schema", "schema": revise.schema(fixwork.WRITE_SCHEMA, run)}})
            if resp.stop_reason == "refusal":
                feedback = "모델이 이 수정안을 쓰지 않았습니다"
                break
            out = json.loads(g._text(resp))
            if out.get("not_fixable"):
                feedback = f"이 파일로는 고칠 수 없습니다: {out['not_fixable']}"
                break
            try:
                proposed = fixwork.apply_edits(text, out.get("edits") or [])
            except fixwork.EditError as e:
                feedback = str(e)
                continue
            r = fixwork.check_file(w["source"]["kind"], text, proposed)
            if not r.ok:
                feedback = r.feedback()
                continue
            reason = " ".join(str(out.get("reason") or "").split())[:200]
            base_commit, commit = await fixwork.commit(gw, run["connection"], w["base_branch"], run["branch"], run["path"], proposed,
                                                       f"{' '.join(str(out.get('title') or '').split())[:80] or reason} (kube-chatops 수정안 {run['id']})")
            w.update(revise.replies(out, run, fixwork.mask))
            w.update(reason=reason, title=" ".join(str(out.get("title") or "").split())[:80], changes=[c.text() for c in r.changes], impact=r.impact, base_commit=base_commit, commit=commit,
                     cost_usd=round(float(w.get("cost_usd") or 0) + ctx.usage.cost_usd, 6))
            return await fixes.move(run["id"], "checking", expect="writing", note=f"시도 {attempts}", attempts=attempts, base_sha=sha,
                                    patch=r.diff[:60000], content_hash=hashlib.sha256(proposed.encode()).hexdigest(), work=w)
    finally:
        if ctx.usage.cost_usd and "commit" not in w:
            w["cost_usd"] = round(float(w.get("cost_usd") or 0) + ctx.usage.cost_usd, 6)
            await fixes.update(run["id"], expect="writing", work=w, attempts=attempts)
    await _fix_fail(state, run, feedback or "수정안을 쓰지 못했습니다", attempts=attempts, work=w)
    return None


async def _fix_write_code(state: Any, run: dict[str, Any]) -> dict[str, Any] | None:
    """writing (코드): 경로 안의 코드를 읽어 모델이 고친 파일과 재현 테스트를 내고, codecheck 를 통과하면
    테스트만 fix/<id>-repro 에, 전부 fix/<id> 에 커밋 → checking. 검사에 걸리면 이유를 돌려 다시 쓴다."""
    fixes: FixRuns = state.fixes
    _, gw, _ = state.fix_tools
    conn, w = run["connection"], dict(run.get("work") or {})
    budget = settings.daily_budget_usd
    if await state.ledger.spent_today() >= budget or await fixes.spent_today(settings.budget_timezone) >= budget * settings.fix_budget_share:
        await _fix_fail(state, run, "오늘 수정안에 쓸 LLM 예산을 다 썼습니다")
        return None
    base = await fixwork.head(gw, conn, w["base_branch"])
    if not base:
        await _fix_fail(state, run, f"기본 브랜치 {w['base_branch']} 를 읽지 못했습니다")
        return None
    files = await codefix.tree(gw, conn, run["path"], base)
    listing = [f["path"] for f in files]
    shas = {f["path"]: f["sha"] for f in files}
    contents: dict[str, str] = {}
    for p in codefix.pick(files, run["handoff"].get("frames") or []):
        got = await gw.read(conn, p, base)
        if got:
            contents[p] = got[0]
    if not contents:
        await _fix_fail(state, run, f"{run['path']} 에서 읽을 코드를 찾지 못했습니다")
        return None
    policy = codecheck.Policy(paths=(f"{run['path']}/**",))
    ctx = g.Ctx(toolbox=None, ledger=state.ledger, usage=Usage())  # type: ignore[arg-type]
    feedback, attempts = run.get("error"), run["attempts"]
    try:
        while attempts < settings.fix_max_attempts:
            attempts += 1
            resp = await g._llm(ctx, "fix_write", model=settings.fix_model, effort=settings.fix_effort, system=revise.system(codefix.WRITE_SYSTEM, run),
                                messages=[{"role": "user", "content": revise.prompt(codefix.prompt(run["handoff"], run["path"], listing, contents, feedback), run, fixwork.mask)}],
                                output_config={"format": {"type": "json_schema", "schema": revise.schema(codefix.WRITE_SCHEMA, run)}})
            if resp.stop_reason == "refusal":
                feedback = "모델이 이 수정안을 쓰지 않았습니다"
                break
            out = json.loads(g._text(resp))
            if out.get("not_fixable"):
                feedback = f"이 코드로는 고칠 수 없습니다: {out['not_fixable']}"
                break
            try:
                changed = codefix.apply(out, contents, listing)
            except fixwork.EditError as e:
                feedback = str(e)
                continue
            r = codecheck.check_code(changed, policy)  # type: ignore[arg-type]
            if not r.ok:
                feedback = r.feedback()
                continue
            names = codefix.new_tests(r.diff)
            if not names:
                feedback = "새로 넣은 테스트 함수를 찾지 못했습니다. 재현 테스트를 이름이 있는 테스트 함수(test_…)로 내세요."
                continue
            reason = " ".join(str(out.get("reason") or "").split())[:200]
            msg = f"{' '.join(str(out.get('title') or '').split())[:80] or reason} (kube-chatops 수정안 {run['id']})"
            repro = f"{run['branch']}-repro"
            for b in (run["branch"], repro):  # 다시 쓰기면 지난 시도의 브랜치를 지우고 기본 브랜치 끝에서 새로
                await fixwork.discard_branch(gw, conn, b)
            repro_commit = ""
            for path, (_, new) in sorted(codecheck.split_tests(changed, policy).items()):  # type: ignore[arg-type]
                _, repro_commit = await fixwork.commit(gw, conn, w["base_branch"], repro, path, new, f"test: 재현 테스트 (kube-chatops 수정안 {run['id']})")
            base_commit, commit = "", ""
            for path, (_, new) in sorted(changed.items()):
                b0, commit = await fixwork.commit(gw, conn, w["base_branch"], run["branch"], path, new, msg)
                base_commit = base_commit or b0
            w.update(revise.replies(out, run, fixwork.mask))
            w.update(reason=reason, title=" ".join(str(out.get("title") or "").split())[:80], changes=sorted(changed), tests=names, repro_commit=repro_commit, commit=commit, base_commit=base_commit,
                     phase="repro", file_shas={p: shas.get(p) for p, (old, _) in changed.items()},
                     impact=[f"반영: 이미지 빌드 → 배포 저장소 digest 갱신 → {w.get('app')} 롤아웃"],
                     cost_usd=round(float(w.get("cost_usd") or 0) + ctx.usage.cost_usd, 6))
            joined = "".join(f"{p}\0{new}" for p, (_, new) in sorted(changed.items()))
            return await fixes.move(run["id"], "checking", expect="writing", note=f"시도 {attempts} · 재현 테스트 {', '.join(names)}",
                                    attempts=attempts, base_sha=base, patch=r.diff[:60000],
                                    content_hash=hashlib.sha256(joined.encode()).hexdigest(), work=w)
    finally:
        if ctx.usage.cost_usd and "commit" not in w:
            w["cost_usd"] = round(float(w.get("cost_usd") or 0) + ctx.usage.cost_usd, 6)
            await fixes.update(run["id"], expect="writing", work=w, attempts=attempts)
    await _fix_fail(state, run, feedback or "수정안을 쓰지 못했습니다", attempts=attempts, work=w)
    return None


async def _fix_retry(state: Any, run: dict[str, Any], why: str) -> dict[str, Any] | None:
    """검사·CI 실패: 시도가 남았으면 이유를 들고 writing 으로, 아니면 끝. 새 리소스는 다시 써도 같은 내용이라 바로 끝."""
    if run["attempts"] >= settings.fix_max_attempts or (run.get("work") or {}).get("create"):
        await _fix_fail(state, run, why)
        return None
    return await state.fixes.move(run["id"], "writing", expect=run["state"], error=why[:4000], note="검사 실패 → 다시 쓰기")


async def _fix_open_pr(state: Any, gw: Gateway, run: dict[str, Any], user: str) -> dict[str, Any]:
    """pr_open 을 잡은 뒤: 쓰는 브랜치의 그 파일이 수정안의 기준과 같을 때만 PR (다르면 file_changed → 다시 만들기).
    PR 을 만들기 전에 저장소에 닿지 못했으면 ready 로 돌려놓는다 (검사를 통과한 수정안을 버리지 않고 다시 누르게)."""
    fixes: FixRuns = state.fixes
    w = run.get("work") or {}
    asked = False
    try:
        if run["kind"] == "config":
            cur = await gw.read(run["connection"], run["path"], w.get("base_branch"))
            changed = not cur or cur[1] != run["base_sha"]
        else:  # 코드: 고친 파일마다 기본 브랜치의 것이 수정안을 만들 때와 같은지 (새 파일은 아직 없어야 함)
            changed = False
            for p, sha in (w.get("file_shas") or {}).items():
                cur = await gw.read(run["connection"], p, w.get("base_branch"))
                if (cur[1] if cur else None) != sha:
                    changed = True
                    break
        if changed:
            return await fixes.move(run["id"], "file_changed", expect="pr_open", error="수정안을 만든 뒤 그 파일이 바뀌었습니다") or run
        asked = True
        pr = await gw.github("POST", run["connection"], "pulls", body={
            "title": fixwork.pr_title(run), "head": run["branch"], "base": w.get("base_branch"), "body": fixwork.pr_body(run, user)})
    except (GatewayUnavailable, GatewayDenied) as e:
        if isinstance(e, GatewayUnavailable) and not asked:
            return await fixes.move(run["id"], "ready", expect="pr_open", note=f"저장소에 닿지 못해 PR 을 올리지 않음: {e}") or run
        await _fix_fail(state, run, f"PR 을 올리지 못했습니다: {e}")
        return await fixes.get(run["id"]) or run
    return await fixes.update(run["id"], expect="pr_open", pr_number=int((pr or {}).get("number") or 0)) or run


async def _fix_open_revert(state: Any, gw: Gateway, run: dict[str, Any], user: str) -> dict[str, Any]:
    """reverting 을 잡은 뒤: 병합한 파일이 그대로일 때만 수정 전 내용으로 되돌리는 PR (fix/<id>-revert → 기본 브랜치).
    PR 을 만들기 전에 저장소에 닿지 못했으면 not_improved 로 돌려놓는다 (커밋은 다시 해도 같은 브랜치에 같은 내용이다)."""
    fixes: FixRuns = state.fixes
    w = run.get("work") or {}
    branch = f"{run['branch']}-revert"
    if run["kind"] != "config" or w.get("create"):
        what = "새 리소스" if w.get("create") else "코드 수정"
        await _fix_fail(state, run, f"{what}는 자동으로 되돌리지 않습니다. GitHub 에서 PR #{run.get('pr_number')} 를 Revert 해 주세요")
        return await fixes.get(run["id"]) or run
    asked = False
    try:
        cur = await gw.read(run["connection"], run["path"], w.get("base_branch"))
        if not cur or hashlib.sha256(cur[0].encode()).hexdigest() != run.get("content_hash"):
            await _fix_fail(state, run, "병합 뒤 그 파일이 또 바뀌어 되돌리기 PR 을 만들지 않았습니다. 사람이 되돌려 주세요")
            return await fixes.get(run["id"]) or run
        old = await gw.read(run["connection"], run["path"], w.get("base_commit"))
        if not old:
            await _fix_fail(state, run, "수정 전 파일을 읽지 못해 되돌리기 PR 을 만들지 않았습니다")
            return await fixes.get(run["id"]) or run
        await fixwork.commit(gw, run["connection"], w["base_branch"], branch, run["path"], old[0], f"revert: kube-chatops 수정안 {run['id']} 되돌리기")
        asked = True
        pr = await gw.github("POST", run["connection"], "pulls", body={
            "title": f"되돌리기: {fixwork.pr_title(run)}"[:120], "head": branch, "base": w.get("base_branch"),
            "body": f"kube-chatops 수정안 `{run['id']}` (PR #{run.get('pr_number')}) 를 되돌립니다.\n\n"
                    f"반영 확인: {w.get('verify_result') or '-'}\n\n승인: {user or '-'}"})
    except (GatewayUnavailable, GatewayDenied) as e:
        if isinstance(e, GatewayUnavailable) and not asked:
            return await fixes.move(run["id"], "not_improved", expect="reverting", note=f"저장소에 닿지 못해 되돌리기 PR 을 올리지 않음: {e}") or run
        await _fix_fail(state, run, f"되돌리기 PR 을 올리지 못했습니다: {e}")
        return await fixes.get(run["id"]) or run
    return await fixes.update(run["id"], expect="reverting", work={**w, "revert_branch": branch,
                                                                   "revert_pr": int((pr or {}).get("number") or 0)}) or run


async def _fix_verify(run: dict[str, Any]) -> tuple[str, str]:
    """반영 확인 질의를 인계서 대상 네임스페이스 범위로 조회한다 ("ok" | "bad" | "none", 한 줄)."""
    dw = run["handoff"]["done_when"]
    ns = sorted({t["namespace"] for t in run["handoff"].get("targets") or [] if t.get("namespace")})
    async with Toolbox(Delegation(scope=AgentScope(namespaces=ns, logs=ns, metrics=ns))) as tb:
        text, err = await tb.call("prometheus__query_instant", {"query": aftermerge.verify_query(dw)})
    if err:
        return "none", text[:300]
    return aftermerge.judge(text, dw)


async def _fix_before(run: dict[str, Any]) -> str:
    """수정안을 만들 때 같은 판정 질의의 값 (화면에 수정 전 → 반영 뒤로 보인다). 읽지 못하면 빈 글."""
    h = run["handoff"]
    dw = h["done_when"]
    ns = sorted({t["namespace"] for t in h.get("targets") or [] if t.get("namespace")})
    created = run.get("created_at")
    ago = int((time.time() - created.timestamp()) / 60) if hasattr(created, "timestamp") else 60
    try:
        async with Toolbox(Delegation(scope=AgentScope(namespaces=ns, logs=ns, metrics=ns))) as tb:
            text, err = await tb.call("prometheus__query_instant", {"query": retro.before_query(dw, ago)})
    except Exception:  # noqa: BLE001 — 수정 전 값은 보여 주기용이라 판정을 막지 않는다
        log.warning("수정 전 값을 읽지 못함", exc_info=True)
        return ""
    if err:
        return ""
    verdict, line = aftermerge.judge(text, dw)
    return "" if verdict == "none" else line


async def _fix_retro(state: Any, run: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """나아지지 않은 수정안의 원인 분석: 사실은 코드가 모으고(대상 네임스페이스 범위의 위임), 판단은 LLM 한 번 (도구 없음).
    (work.retro 또는 None, 한 줄 메모). 예산이 없거나 실패하면 None 이고, 진행은 분석 없이 not_improved 로 간다."""
    budget = settings.daily_budget_usd
    if await state.ledger.spent_today() >= budget or await state.fixes.spent_today(settings.budget_timezone) >= budget * settings.fix_budget_share:
        return None, "오늘 수정안에 쓸 LLM 예산을 다 써서 원인을 분석하지 않았습니다"
    h, w = run["handoff"], run.get("work") or {}
    dw = h["done_when"]
    ns = sorted({t["namespace"] for t in h.get("targets") or [] if t.get("namespace")})[:2]
    created = run.get("created_at")
    ago = int((time.time() - created.timestamp()) / 60) if hasattr(created, "timestamp") else 60
    since = max(5, min(int((time.time() - float(w.get("verify_from") or time.time() - 1800)) / 60) + 5, 360))
    facts: list[str] = []
    async with Toolbox(Delegation(scope=AgentScope(namespaces=ns, logs=ns, metrics=ns))) as tb:
        text, err = await tb.call("prometheus__query_instant", {"query": retro.before_query(dw, ago)})
        before = text[:300] if err else aftermerge.judge(text, dw)[1]
        for n in ns:
            for tool, args in (("k8s__get_pod_status", {"namespace": n}), ("k8s__get_events", {"namespace": n, "minutes": since}),
                               ("loki__error_summary", {"namespace": n, "minutes": since})):
                text, _ = await tb.call(tool, args)
                facts.append(retro.fact(f"{tool} {n}", text))
    after = w.get("verify_result") or ""
    ctx = g.Ctx(toolbox=None, ledger=state.ledger, usage=Usage())  # type: ignore[arg-type]
    try:
        resp = await g._llm(ctx, "fix_retro", model=settings.fix_model, effort=settings.fix_effort, system=retro.SYSTEM,
                            messages=[{"role": "user", "content": retro.prompt(run, before, after, facts, fixwork.mask)}],
                            output_config={"format": {"type": "json_schema", "schema": retro.SCHEMA}})
        if resp.stop_reason == "refusal":
            return None, "모델이 원인 분석을 쓰지 않았습니다"
        out = retro.build(json.loads(g._text(resp)), run, before=before, after=after)
    except (json.JSONDecodeError, anthropic.APIError) as e:
        log.warning("원인 분석 실패 fix=%s: %s", run["id"], e)
        return None, "원인을 분석하지 못했습니다"
    if out is None:
        return None, "원인 분석의 모양이 틀려 버렸습니다"
    out["cost_usd"] = round(ctx.usage.cost_usd, 4)
    return out, f"원인: {progress.CAUSES.get(out['cause'], out['cause'])}"


async def _app_has(gw: Gateway, conn: str, app: dict[str, Any] | None, commit: str) -> str | None:
    """Argo CD 앱이 맞춘 커밋 가운데 commit 을 포함하는 것 (승격 브랜치는 main 을 따라가므로 같거나 앞선다)."""
    for rev in aftermerge.app_revisions(app):
        if rev == commit:
            return rev
        try:
            cmp = await gw.github("GET", conn, f"compare/{commit}...{rev}", {"per_page": "1"})
        except GatewayDenied:  # 다른 저장소의 커밋 (여러 소스 앱)
            continue
        if aftermerge.contains(cmp):
            return rev
    return None


async def _run_fix(state: Any, fix_id: str) -> tuple[int, dict[str, Any]]:
    """수정 작업 하나를 진행할 수 있는 데까지 진행한다 (설정 수정: 대상 찾기 → 쓰기 → 렌더·dry-run → CI → 준비됨).
    바깥 수단에 닿지 못하거나 CI 를 기다리면 미뤘다 다시 (단계 제한 시간을 넘으면 진행기가 끝낸다).
    결과는 진행 이벤트로 나가므로 작업 결과는 전달하지 않는다."""
    fixes: FixRuns = state.fixes
    run = await fixes.get(fix_id)
    if run is None or run["state"] in progress.TERMINAL:
        return 200, {"fix_run": fix_id, "skipped": True}
    if settings.fix_enabled and state.fix_pending:  # 아직 모른다: 병합·반영을 기다리던 수정안을 끝내지 않는다
        raise Defer(30)
    if not settings.fix_enabled or state.fix_blocked or state.fix_tools is None:
        if revise.active(run):  # 통과한 앞 초안까지 버리지 않는다
            await _fix_fail(state, run, state.fix_blocked or "수정 기능이 꺼져 있습니다")
            return 200, {"fix_run": fix_id, "state": "ready"}
        await fixes.move(fix_id, "stopped", expect=run["state"], note=state.fix_blocked or "수정 기능이 꺼짐")
        return 200, {"fix_run": fix_id, "state": "stopped"}
    argo, gw, dry = state.fix_tools
    try:
        for _ in range(4 * settings.fix_max_attempts + 4):  # 한 작업에서 갈 수 있는 상태 수의 상한
            if run is None or run["state"] in progress.TERMINAL or run["state"] == "ready":
                break
            st = run["state"]
            if st == "queued":
                run = await fixes.move(fix_id, "locating", expect="queued")
            elif st == "locating" and run["kind"] != "config":
                try:
                    cf = await codefix.locate_code(run["handoff"], argo, gw)
                except NotTarget as e:
                    await fixes.move(fix_id, "not_target", expect="locating", error=str(e))
                    break
                o = cf.owner
                work = {"app": o.app, "base_branch": cf.branch, "prefix": cf.prefix, "image": cf.image, "checks": list(cf.checks),
                        "owner": {"kind": o.kind, "namespace": o.namespace, "name": o.name}, **revise.carry(run)}
                try:
                    run = await fixes.move(fix_id, "writing", expect="locating", note=f"{o.app} → {cf.repo}/{cf.prefix}",
                                           connection=cf.connection, repo=cf.repo, path=cf.prefix,
                                           base_sha=await fixwork.head(gw, cf.connection, cf.branch) or "", branch=f"fix/{fix_id}", work=work)
                except Busy:
                    await fixes.move(fix_id, "failed", expect="locating", error=f"{cf.repo}/{cf.prefix} 에 진행 중인 다른 수정안이 있습니다")
                    break
            elif st == "locating":
                create = bool(run["handoff"].get("create"))
                try:
                    if create:
                        place = await newfile.locate_new(run["handoff"], argo, gw)
                        found = place.found
                    else:
                        found = await locate(run["handoff"], argo, gw)
                except NotTarget as e:
                    await fixes.move(fix_id, "not_target", expect="locating", error=str(e))
                    break
                s = found.source
                work = {"app": found.owner.app, "base_branch": found.branch,
                        "source": {"kind": s.kind, "repo": s.repo, "path": s.path, "revision": s.revision, "position": s.position}, **revise.carry(run)}
                if create:
                    work.update(create=True, kustomization=place.kustomization)
                try:
                    run = await fixes.move(fix_id, "writing", expect="locating", note=f"{found.owner.app} → {found.repo}/{found.path}",
                                           connection=found.connection, repo=found.repo, path=found.path, base_sha=found.base_sha,
                                           branch=f"fix/{fix_id}", work=work)
                except Busy:
                    await fixes.move(fix_id, "failed", expect="locating", error=f"{found.repo}/{found.path} 에 진행 중인 다른 수정안이 있습니다")
                    break
            elif st == "writing":
                run = await (_fix_write(state, run) if run["kind"] == "config" else _fix_write_code(state, run))
            elif st == "checking" and run["kind"] != "config":  # 코드는 렌더할 것이 없다: 판정은 CI (재현 → 수정)
                run = await fixes.move(fix_id, "waiting_ci", expect="checking", note="재현 커밋의 CI 를 기다림")
            elif st == "checking":
                w = run["work"]
                if w.get("create"):
                    r = await newfile.render_check(argo, dry, w["app"], _source(w), w["base_commit"], w["commit"], run["handoff"]["targets"][0])
                else:
                    r = await fixwork.render_check(argo, dry, w["app"], _source(w), w["base_commit"], w["commit"])
                if not r.ok:
                    run = await _fix_retry(state, run, r.feedback())
                    continue
                w = {**w, "changes": [c.text() for c in r.changes] or w.get("changes"), "impact": r.impact or w.get("impact")}
                run = await fixes.move(fix_id, "waiting_ci", expect="checking", work=w)
            elif st == "waiting_ci" and run["kind"] != "config":
                w = run["work"]
                phase = w.get("phase") or "repro"
                result, why = await fixwork.ci_result(gw, run["connection"], w["repro_commit" if phase == "repro" else "commit"], w.get("checks") or [])
                if result == "pending":
                    raise Defer(progress.next_poll("waiting_ci") or 60)
                if phase == "repro":
                    ok, reason = codefix.repro_ok(result, why, w.get("tests") or [])
                    if not ok:
                        run = await _fix_retry(state, run, reason)
                        continue
                    await fixwork.discard_branch(gw, run["connection"], f"{run['branch']}-repro")
                    run = await fixes.update(fix_id, expect="waiting_ci", work={**w, "phase": "fix", "repro": "실패 (재현됨)"})
                    continue
                if result == "failure":
                    run = await _fix_retry(state, run, why)
                    continue
                run = await _fix_ready(state, run, "재현 테스트: 고치기 전 실패 → 고친 뒤 통과")
            elif st == "waiting_ci":
                checks = ((await gw.connections()).get(run["connection"]) or {}).get("checks") or []
                result, why = await fixwork.ci_result(gw, run["connection"], run["work"]["commit"], checks)
                if result == "pending":
                    raise Defer(progress.next_poll("waiting_ci") or 60)
                if result == "failure":
                    run = await _fix_retry(state, run, why)
                    continue
                run = await _fix_ready(state, run, "판정 검사 통과")
            elif st in ("pr_open", "reverting"):
                n = run.get("pr_number") if st == "pr_open" else (run.get("work") or {}).get("revert_pr")
                if not n:
                    break
                outcome, merge = aftermerge.pr_outcome(await gw.github("GET", run["connection"], f"pulls/{n}"))
                if outcome == "open":
                    raise Defer(progress.next_poll(st) or 600)
                if st == "reverting":
                    if outcome == "merged":
                        await fixes.move(fix_id, "reverted", expect="reverting", note=f"되돌리기 PR #{n} 병합")
                    else:
                        await fixes.move(fix_id, "failed", expect="reverting", error=f"되돌리기 PR #{n} 이 병합 없이 닫혔습니다")
                    await fixwork.discard_branch(gw, run["connection"], f"{run['branch']}-revert")
                    break
                if outcome == "closed":
                    await fixes.move(fix_id, "discarded", expect="pr_open", note=f"PR #{n} 이 병합 없이 닫힘")
                    for b in (run["branch"], *revise.leftovers(run)):
                        await fixwork.discard_branch(gw, run["connection"], b)
                    break
                for b in (run["branch"], *revise.leftovers(run)):
                    await fixwork.discard_branch(gw, run["connection"], b)
                run = await fixes.move(fix_id, "merged", expect="pr_open", note=f"PR #{n} 병합", work={**run["work"], "merge_commit": merge})
            elif st == "merged":
                # 설정 수정은 이미지를 만들지 않는다. 코드는 main 의 빌드(시험 → 이미지 → 배포 저장소 digest)를 기다린다
                if run["kind"] == "config":
                    run = await fixes.move(fix_id, "deploying", expect="merged", note="Argo CD 반영을 기다림")
                else:
                    run = await fixes.move(fix_id, "building", expect="merged", note="이미지 빌드를 기다림")
            elif st == "building":
                result, why = await fixwork.ci_result(gw, run["connection"], run["work"].get("merge_commit") or "", [])
                if result == "pending":
                    raise Defer(progress.next_poll("building") or 120)
                if result == "failure":
                    await fixes.move(fix_id, "failed", expect="building", error=f"병합 뒤 빌드가 실패했습니다: {why[:500]}")
                    break
                run = await fixes.move(fix_id, "deploying", expect="building", note="이미지 빌드 끝 · 배포 저장소 반영을 기다림")
            elif st == "deploying" and run["kind"] != "config":
                w = run["work"]
                o = w.get("owner") or {}
                images = codefix.workload_images(await argo.manifests(w["app"]), Owner(w["app"], o.get("kind", ""), o.get("namespace", ""), o.get("name", "")))
                new = [i for i in images if codefix.image_name(i) == codefix.image_name(w.get("image") or "") and i != w.get("image")]
                if not new:
                    raise Defer(progress.next_poll("deploying") or 60)
                run = await fixes.move(fix_id, "rolling_out", expect="deploying", note=f"새 이미지 {new[0].rsplit('@', 1)[-1][:19]}")
            elif st == "deploying":
                w = run["work"]
                rev = await _app_has(gw, run["connection"], await argo.app(w["app"]), w.get("merge_commit") or "") if w.get("merge_commit") else None
                if rev is None:
                    raise Defer(progress.next_poll("deploying") or 60)
                run = await fixes.move(fix_id, "rolling_out", expect="deploying", note=f"Argo CD {w['app']} 가 {rev[:7]} 에 맞춤")
            elif st == "rolling_out":
                done, line = aftermerge.app_settled(await argo.app(run["work"]["app"]))
                if not done:
                    raise Defer(progress.next_poll("rolling_out") or 30)
                run = await fixes.move(fix_id, "verifying", expect="rolling_out", note=line, work={**run["work"], "verify_from": time.time()})
            elif st == "verifying":
                w, dw = run["work"], run["handoff"]["done_when"]
                # 반영 뒤 창 하나가 다 찰 때까지, 그리고 질의 안의 범위(rate(x[5m]) 등)만큼 더 기다린다.
                # 범위만큼 더 기다리지 않으면 창의 첫 지점이 반영 전을 보고, 고치기 전의 재시작·오류로 "나아지지 않음" 이 된다
                span = aftermerge.window_minutes(dw["window"]) + aftermerge.lookback_minutes(dw["query"])
                wait = float(w.get("verify_from") or 0) + span * 60 - time.time()
                if wait > 0:
                    raise Defer(wait + 5)
                verdict, line = await _fix_verify(run)
                if verdict == "none":
                    raise Defer(progress.next_poll("verifying") or 120)
                before = w.get("verify_before") or await _fix_before(run)
                run = await fixes.move(fix_id, "verified" if verdict == "ok" else "analyzing", expect="verifying", note=line,
                                       work={**w, "verify_result": line, "verify_before": before})
            elif st == "analyzing":
                w = run["work"]
                if w.get("retro"):  # [다시 확인] 으로 다시 봤는데도 그대로: 지난 분석을 두고 LLM 을 다시 부르지 않는다
                    run = await fixes.move(fix_id, "not_improved", expect="analyzing", note=f"다시 확인했지만 그대로: {w.get('verify_result') or ''}"[:300])
                    continue
                out, note_ = await _fix_retro(state, run)
                cost = round(float(w.get("cost_usd") or 0) + float((out or {}).get("cost_usd") or 0), 4)
                run = await fixes.move(fix_id, "not_improved", expect="analyzing", note=note_,
                                       work={**w, "cost_usd": cost, **({"retro": out} if out else {})})
            else:
                break
    except (ArgoUnavailable, GatewayUnavailable, ApiUnavailable) as e:
        log.warning("수정안 미룸 fix=%s: %s", fix_id, e)
        raise Defer(60) from e
    except GatewayDenied as e:
        cur = await fixes.get(fix_id)
        if cur and cur["state"] not in progress.TERMINAL:
            await _fix_fail(state, cur, f"저장소 연결이 거절했습니다: {e}")
    return 200, {"fix_run": fix_id}


async def _deliver_fix_event(body: dict[str, Any]) -> bool:
    if not settings.fix_event_url:
        return True
    async with httpx2.AsyncClient(timeout=8) as client:
        r = await client.post(settings.fix_event_url, json=body, headers={"Authorization": EXPECTED.decode()})
    if r.status_code >= 300:
        log.warning("진행 이벤트 거절 fix=%s status=%s", body.get("fix_run"), r.status_code)
    return r.status_code < 300


async def _deliver_result(body: dict[str, Any]) -> bool:
    if not settings.job_callback_url:
        return True
    async with httpx2.AsyncClient(timeout=8) as client:
        r = await client.post(settings.job_callback_url, json=body, headers={"Authorization": EXPECTED.decode()})
    if r.status_code >= 300:
        log.warning("결과 전달 거절 job=%s status=%s", body["job_id"], r.status_code)
    return r.status_code < 300


async def _investigate(state: Any, body: InvestigateIn) -> dict:
    usage = Usage()
    # 같은 스레드의 조사는 한 번에 하나만. 조사 중인 스레드에 질문이 오면 진행 중 대화(도구 호출로 끝난 상태) 위에
    # 새 메시지가 붙어 API 가 거절하거나 대화가 섞인다. 뒤에 온 요청은 앞의 것이 끝난 뒤 그 결과를 이어받아 시작한다.
    # 같은 알림이 같은 대상에 대해 금방 다시 오면 (해소됐다 다시 울림, 그룹에 같은 파드가 다시 들어옴) 새로 조사하지 않는다.
    # 알림마다 유료 조사를 하면 되풀이되는 알림 하나가 하루 예산을 다 쓰고, 그 뒤의 진짜 알림은 "예산 소진" 만 받는다.
    # Slack 에서 사람이 요청한 조사(alert 없음)는 막지 않는다.
    if body.alert and body.mode == "investigate":
        try:
            prior = await state.incidents.recent_report(body.alert, settings.repeat_alert_minutes)
        except Exception:  # noqa: BLE001 — 확인하지 못하면 평소대로 조사한다
            log.exception("반복 알림 확인 실패 thread=%s", body.thread_id)
            prior = None
        if prior:
            name = alert_name(body.alert)
            STOPS.labels("repeat").inc()
            REQUESTS.labels("investigate", "200").inc()
            log.info("investigate thread=%s repeat of incident=%s alert=%s age=%ss", body.thread_id, prior["incident_id"], name, prior["age_seconds"])
            await _link_thread(state, body, prior["incident_id"])
            return {"thread_id": body.thread_id, "mode": body.mode, "answer": repeat_answer(name, prior, settings.repeat_alert_minutes), "report": None,
                    "stopped_by": "repeat", "tool_calls": 0, "usage": _usage(usage), "model": None, "effort": None,
                    "incident": {"incident_id": prior["incident_id"], "report_no": None}, "injection_suspected": []}
    # 보고서가 아직 없어도 같은 알림·같은 대상을 다른 스레드가 조사 중이면 새로 조사하지 않는다 (동시에 온 알림 묶음 둘).
    claim = None
    if body.alert and body.mode == "investigate":
        try:
            claim, busy = await state.incidents.claim(body.alert, body.thread_id)
        except Exception:  # noqa: BLE001 — 확인하지 못하면 평소대로 조사한다
            log.exception("조사 중 표시 실패 thread=%s", body.thread_id)
            busy = None
        if busy:
            STOPS.labels("repeat").inc()
            REQUESTS.labels("investigate", "200").inc()
            log.info("investigate thread=%s busy in thread=%s age=%ss", body.thread_id, busy["thread_id"], busy["age_seconds"])
            await _link_thread(state, body, None)
            return {"thread_id": body.thread_id, "mode": body.mode, "answer": busy_answer(alert_name(body.alert), busy["age_seconds"]), "report": None,
                    "stopped_by": "repeat", "tool_calls": 0, "usage": _usage(usage), "model": None, "effort": None,
                    "incident": None, "injection_suspected": []}
    try:
        return await _investigate_claimed(state, body, usage)
    finally:
        try:
            await state.incidents.release(claim)
        except Exception:  # noqa: BLE001 — 남은 표시는 15분 뒤 무시된다
            log.exception("조사 중 표시 지우기 실패 thread=%s", body.thread_id)


async def _link_thread(state: Any, body: InvestigateIn, incident_id: int | None) -> None:
    """새로 조사하지 않은 스레드에서 이어 물을 때 앞의 사건으로 이어지게 한다. 실패해도 답은 그대로 나간다."""
    try:
        await state.incidents.link_thread(body.thread_id, body.alert or {}, incident_id)
    except Exception:  # noqa: BLE001
        log.exception("스레드를 사건에 잇기 실패 thread=%s", body.thread_id)


async def _investigate_claimed(state: Any, body: InvestigateIn, usage: Usage) -> dict:
    lock = state.thread_locks.get(body.thread_id)
    if lock is None:
        lock = state.thread_locks[body.thread_id] = asyncio.Lock()
    async with lock, state.sem:
        # 기다리는 동안 다른 요청이 예산을 다 썼을 수 있다. 실행 직전에 다시 본다 (들어올 때의 검사는 대기열 앞에서 한 것)
        await _check_budget(state, "investigate")
        with DURATION.labels("investigate").time():
            async with Toolbox(body.delegation) as toolbox:
                ctx = g.Ctx(toolbox=toolbox, ledger=state.ledger, usage=usage)
                # 실행마다 상한 카운터와 결과를 초기화한다 (messages 는 체크포인트에서 이어 붙는다)
                # 범위 안내: 위임이면 묻는 사람의 권한, Slack 질문이면 봇 권한 (알림 조사는 묻는 사람이 없으므로 붙이지 않는다)
                scope_note = note(body.delegation.scope) if body.delegation is not None else (None if body.alert else note_bot(toolbox.scope, kubescope="kubescope" in settings.mcp_targets()))
                inp = {"question": body.question, "scope_note": scope_note, "mode": body.mode, "answer": None, "alert": body.alert, "history": body.history, "started": time.time(), "llm_calls": 0, "tool_calls": 0, "cost_usd": 0.0, "stopped_by": None, "report": None, "finishing": False}
                out = await state.graph.ainvoke(inp, config={"configurable": {"thread_id": body.thread_id}, "recursion_limit": 60}, context=ctx)
                stopped = out.get("stopped_by") or "done"
                # 이번 요청만이 아니라 이 스레드가 지금까지 읽은 것 전부 (대화에 남아 있으므로)
                suspicious = sorted(set(out.get("tainted") or []) | set(toolbox.suspicious))
                # 사건 기록: 조사(보고서가 나온 것)만. 저장이 실패해도 보고는 그대로 돌려준다.
                incident = None
                # Slack 질문으로 시작해 "문제 없음" 으로 끝난 조사는 사건이 아니다 (과거를 묻는 질문이 사건 #22 로 기록돼 사건 목록에 섞였다, 11-28)
                # 사건이 있는 스레드에서 다시 확인해 "문제 없음" 이면 그 사건이 끝났다는 기록이므로 남긴다
                try:
                    thread = await state.incidents.thread_state(body.thread_id)
                except Exception:  # noqa: BLE001
                    log.exception("스레드의 사건 조회 실패 thread=%s", body.thread_id)
                    thread = {"recent": False, "security": True}  # 모르면 승인 버튼을 붙이지 않는 쪽으로
                # 보안 사건을 조사한 스레드에서 이어 묻는 것도 보안 조사다: 공격자가 만든 글을 읽은 대화가 그대로 이어진다
                security = job_priority(body.alert) == 0 or thread["security"]
                asked_and_fine = not body.alert and not thread["recent"] and (out.get("report") or {}).get("status") == "ok"
                # 인계서: 모델이 쓴 것을 검사·가림 뒤 보고서에 둔다. 보안 사건이거나 주입이 의심되면 만들지 않는다
                rep = out.get("report")
                if isinstance(rep, dict) and "handoff" in rep:
                    rep["handoff"] = fixhandoff.build(rep.get("handoff"), security=security or bool(suspicious))
                if body.mode == "investigate" and (out.get("report") or body.alert) and not asked_and_fine:
                    try:
                        incident = await state.incidents.record(
                            thread_id=body.thread_id, question=body.question, alert=body.alert, report=out.get("report"),
                            trace=tool_trace(out.get("messages") or []),
                            timeline=(timeline := await snapshot(toolbox, body.alert)), stopped_by=stopped,
                            tool_calls=out.get("tool_calls", 0), cost_usd=usage.cost_usd)
                        # 색인(임베딩)은 다음 조사를 위한 것이라 이 보고가 기다리지 않는다
                        _later(_index_incident(state.incidents, incident, body, out.get("report"), timeline, suspicious=len(suspicious)))
                    except Exception:  # noqa: BLE001
                        log.exception("사건 기록 실패 thread=%s", body.thread_id)
    STOPS.labels(stopped).inc()
    REQUESTS.labels("investigate", "200").inc()
    log.info("investigate thread=%s mode=%s model=%s/%s stopped_by=%s tools=%s cost=%.4f", body.thread_id, body.mode, out.get("model"), out.get("effort"), stopped, out.get("tool_calls"), usage.cost_usd)
    return {"thread_id": body.thread_id, "mode": body.mode, "answer": out.get("answer"), "report": out.get("report"), "stopped_by": stopped, "tool_calls": out.get("tool_calls", 0), "usage": _usage(usage), "model": out.get("model"), "effort": out.get("effort"),
            "incident": incident, "security": security, "injection_suspected": suspicious, "denied_tools": toolbox.denied,
            "trace": toolbox.calls[-50:], "seconds": round(time.time() - inp["started"], 1)}


_background: set[asyncio.Task[None]] = set()


def _later(work: Coroutine[Any, Any, None]) -> None:
    """답을 보낸 뒤 이어서 할 일. 참조를 쥐고 있어야 도중에 사라지지 않는다. 내려갈 때 lifespan 이 잠깐 기다린다."""
    task = asyncio.create_task(work)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _index_incident(incidents: Incidents, incident: dict[str, Any], body: InvestigateIn, report: dict[str, Any] | None, timeline: dict[str, Any], suspicious: int = 0) -> None:
    """사건 보고를 런북 검색 서버에 넣는다 (다음 조사의 similar_incidents 가 찾을 수 있게). 실패해도 조사 결과에는 영향이 없다.
    넣을 글을 먼저 DB 에 두고 성공하면 지운다: 그 서버가 내려가 있으면 _index_loop 가 나중에 넣는다."""
    if not settings.runbook_ingest_url or settings.mcp_token_runbook is None:
        return
    labels = ((body.alert or {}).get("alerts") or [{}])[0].get("labels") or {}
    doc = search_document(incident["incident_id"], incident["report_no"], labels.get("alertname"), incident["namespace"], report, body.question, timeline,
                          pod=labels.get("pod"), suspicious=suspicious, security=incident["category"] == "security")
    try:
        await incidents.index_later(doc)
    except Exception:  # noqa: BLE001 — 적어 두지 못해도 지금 한 번은 보낸다
        log.exception("색인할 사건을 적어 두지 못함 incident=%s", incident["incident_id"])
    await _index(incidents, doc)


async def _index(incidents: Incidents, doc: dict[str, Any]) -> bool:
    """한 건을 보낸다. 끝난 일(넣음, 받지 않는 모양이라 거절됨)이면 True, 나중에 다시 보낼 것이면 False."""
    try:
        async with httpx2.AsyncClient(timeout=20) as client:
            r = await client.post(settings.runbook_ingest_url, json=doc, headers={"Authorization": f"Bearer {settings.mcp_token_runbook.get_secret_value()}"})
        if r.status_code == 400:
            log.error("사건 색인 거절 %s: %s", doc["source"], r.text[:200])
        else:
            r.raise_for_status()
        await incidents.index_done(doc["source"])
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("사건 색인 실패, 나중에 다시 %s: %s: %s", doc["source"], type(e).__name__, e)
        return False


async def _index_loop(incidents: Incidents, every: float = 300) -> None:
    """넣지 못한 사건 보고를 다시 넣는다. 하나가 실패하면 서버가 아직 없는 것이니 다음 번에."""
    while True:
        try:
            for doc in await incidents.index_waiting():
                if not await _index(incidents, doc):
                    break
        except Exception:  # noqa: BLE001
            log.exception("사건 색인 다시 보내기 실패")
        await asyncio.sleep(every)


def split_namespaces(value: str | None) -> list[str] | None:
    """사건 조회의 범위. 묻는 사람의 권한을 아는 쪽(n8n)이 쉼표로 이어 보낸다. 없으면 거르지 않고, 빈 값이면 아무것도 보이지 않는다."""
    return None if value is None else [n.strip() for n in value.split(",") if n.strip()]


@app.get("/incidents", dependencies=[Depends(require_token)])
async def incidents_list(request: Request, limit: int = 10, namespaces: str | None = None) -> dict:
    rows = await request.app.state.incidents.list(max(1, min(limit, 50)), split_namespaces(namespaces))
    return {"incidents": [{**r, "title": clean_text(r["title"])} for r in rows]}


@app.get("/incidents/{incident_id}", dependencies=[Depends(require_token)])
async def incidents_get(incident_id: int, request: Request, namespaces: str | None = None) -> dict:
    inc = await request.app.state.incidents.get(incident_id)
    allowed = split_namespaces(namespaces)
    if inc is None or (allowed is not None and inc["namespace"] not in allowed):  # 범위 밖은 있다는 것도 알리지 않는다
        raise HTTPException(404, f"사건 #{incident_id} 이 없습니다")
    # Slack 으로 나가는 글이다. 사건 기록에는 요청 주소 같은 공격자가 만든 글이 원문으로 들어 있으므로 조사 보고와 같은 정리를 거친다
    return {"incident": inc, "markdown": clean_text(to_markdown(inc))}


# 승인 버튼의 제안 (proposals.py). n8n 만 부른다: WF-02 가 보고서를 그릴 때 등록, WF-03 이 버튼을 누른 시점에 한 번 쓴다.
@app.post("/proposals", dependencies=[Depends(require_token)])
async def proposals_register(request: Request) -> dict:
    body = await request.json()
    try:
        return {"proposals": await request.app.state.proposals.register(body.get("channel"), body.get("message_ts"), body.get("items"))}
    except Invalid as e:
        raise HTTPException(400, str(e)) from None


@app.post("/proposals/use", dependencies=[Depends(require_token)])
async def proposals_use(request: Request) -> JSONResponse:
    body = await request.json()
    try:
        code, out = await request.app.state.proposals.use(body.get("id"), body.get("action"), body.get("user_id"), body.get("channel"), body.get("message_ts"))
    except Invalid as e:
        raise HTTPException(400, str(e)) from None
    REQUESTS.labels("proposals", str(code)).inc()
    return JSONResponse(out, status_code=code)


# 수정안 (fixruns.py). n8n 만 부른다: 보고서의 [수정안 만들기] 와 진행 글의 버튼.
@app.post("/fixes", status_code=201, dependencies=[Depends(require_token)])
async def fixes_create(request: Request) -> JSONResponse:
    if not settings.fix_enabled:
        raise HTTPException(503, "수정안 기능이 꺼져 있습니다")
    body = await request.json()
    incident_id: int | None
    if body.get("incident_id") is None and body.get("handoff") is not None:
        # KubeScope 화면에서 시작 (비용의 요청 낮추기, 네트워크 정책 바꾸기): 사건 없이 KubeScope 가 만든 인계서.
        # 보고서의 인계서와 같은 검사를 지나고, 설정 수정만 받는다
        incident_id = None
        handoff = fixhandoff.from_page(body.get("handoff"))
        if handoff is None:
            raise HTTPException(422, "화면에서 보낸 인계서가 올바르지 않습니다")
    else:
        try:
            incident_id = int(body.get("incident_id"))
        except (TypeError, ValueError):
            raise HTTPException(400, "incident_id 가 필요합니다") from None
        inc = await request.app.state.incidents.get(incident_id)
        if inc is None:
            raise HTTPException(404, f"사건 #{incident_id} 이 없습니다")
        # 가장 최근 보고의 인계서. 인계서가 없으면(보안 사건, 원인 모름, 끈 채로 조사함) 만들 수 없다
        handoff = next((r["report"]["handoff"] for r in reversed(inc.get("reports") or []) if isinstance(r.get("report"), dict) and r["report"].get("handoff")), None)
        if not handoff:
            raise HTTPException(422, "이 사건의 보고서에 수정 인계서가 없습니다")
    user = str(body.get("user_id") or "")[:64]
    try:
        run = await request.app.state.fixes.create(incident_id=incident_id, kind="config" if handoff["category"] == "config" else "code",
                                                   handoff=handoff, place=body.get("place"), user=user)
    except FixInvalid as e:
        raise HTTPException(400, str(e)) from None
    except Busy as e:
        return JSONResponse({"error": str(e), "fix_run": e.other}, status_code=409)
    await request.app.state.jobs.enqueue(thread_id=f"fix:{run['id']}", priority=settings.fix_job_priority, request={"fix_run": run["id"]},
                                         context={}, key=f"fix:{run['id']}", kind="fix")
    REQUESTS.labels("fixes", "201").inc()
    return JSONResponse({"fix_run": progress.event(run)}, status_code=201)


@app.post("/fixes/{fix_id}/rework", status_code=201, dependencies=[Depends(require_token)])
async def fixes_rework(fix_id: str, request: Request) -> JSONResponse:
    """[다시 고치기]: n8n 이 새 진행 글을 먼저 올리고 그 글을 place 로 보낸다. 나아지지 않은 수정안은 끝나고(reworked),
    분석의 다음 인계서와 지난 시도로 새 수정안이 줄 선다. 새 수정안도 [PR 올리기] 를 사람이 눌러야 PR 이 된다."""
    if not settings.fix_enabled:
        raise HTTPException(503, "수정안 기능이 꺼져 있습니다")
    body = await request.json()
    try:
        code, out = await request.app.state.fixes.rework(fix_id, str(body.get("user_id") or "")[:64], body.get("place"))
    except FixInvalid as e:
        raise HTTPException(400, str(e)) from None
    except Busy as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    REQUESTS.labels("fixes", str(code)).inc()
    if code != 201:
        return JSONResponse(out, status_code=code)
    await request.app.state.jobs.enqueue(thread_id=f"fix:{out['id']}", priority=settings.fix_job_priority, request={"fix_run": out["id"]},
                                         context={}, key=f"fix:{out['id']}", kind="fix")
    return JSONResponse({"fix_run": progress.event(out)}, status_code=201)


@app.get("/fixes/{fix_id}", dependencies=[Depends(require_token)])
async def fixes_get(fix_id: str, request: Request) -> dict:
    try:
        run = await request.app.state.fixes.get(fix_id)
    except FixInvalid as e:
        raise HTTPException(400, str(e)) from None
    if run is None:
        raise HTTPException(404, "없는 수정안입니다")
    return {"fix_run": progress.event(run), "history": run["history"]}


@app.post("/fixes/{fix_id}/use", dependencies=[Depends(require_token)])
async def fixes_use(fix_id: str, request: Request) -> JSONResponse:
    body = await request.json()
    if request.app.state.fix_tools is None:  # 상태부터 바꾸면 PR 없이 "PR 을 올림" 이 되고, 버린 PR 은 열린 채 남는다
        return JSONResponse({"error": f"지금은 저장소를 쓸 수 없습니다 ({request.app.state.fix_blocked}). 잠시 뒤 다시 눌러 주세요"}, status_code=503)
    try:
        fixes, action, user = request.app.state.fixes, str(body.get("action_id") or ""), str(body.get("user_id") or "")
        code, out = await (fixes.revise(fix_id, user, body.get("comments")) if action == progress.REVISE else fixes.press(fix_id, action, user))
    except FixInvalid as e:
        raise HTTPException(400, str(e)) from None
    except Busy as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    REQUESTS.labels("fixes", str(code)).inc()
    if code != 200:
        return JSONResponse(out, status_code=code)
    tools = request.app.state.fix_tools
    if tools and out.get("connection") and out.get("branch"):
        gw = tools[1]
        if out["state"] == "pr_open":  # 버튼을 먼저 잡고(두 번 눌러도 PR 하나) 파일이 그대로인지 본 뒤 PR
            out = await _fix_open_pr(request.app.state, gw, out, str(body.get("user_id") or ""))
            if out["state"] == "ready":
                return JSONResponse({"error": "저장소에 닿지 못해 PR 을 올리지 않았습니다. 잠시 뒤 다시 눌러 주세요", "state": "ready"}, status_code=503)
        elif out["state"] == "reverting":
            out = await _fix_open_revert(request.app.state, gw, out, str(body.get("user_id") or ""))
            if out["state"] == "not_improved":
                return JSONResponse({"error": "저장소에 닿지 못해 되돌리기 PR 을 올리지 않았습니다. 잠시 뒤 다시 눌러 주세요", "state": "not_improved"}, status_code=503)
        elif out["state"] in ("discarded", "queued"):  # 버리기 · 다시 만들기(기본 브랜치 끝에서 새로): 지난 fix/ 브랜치를 지운다
            await fixwork.discard_branch(gw, out["connection"], out["branch"])
            for b in revise.leftovers(out):  # 다시 쓴 적이 있으면 앞 초안의 브랜치도
                await fixwork.discard_branch(gw, out["connection"], b)
            if (out.get("work") or {}).get("repro_commit"):  # 코드 수정의 재현 브랜치 (검사 중에 버려도)
                await fixwork.discard_branch(gw, out["connection"], f"{out['branch']}-repro")
    # 다시 만들기는 처음부터, PR·되돌리기 PR 은 병합을 기다리는 진행기로: 같은 수정안을 대기열에 다시 넣는다
    if out["state"] in ("queued", "writing", "verifying") or (out["state"] == "pr_open" and out.get("pr_number")) or \
            (out["state"] == "reverting" and (out.get("work") or {}).get("revert_pr")):
        await request.app.state.jobs.enqueue(thread_id=f"fix:{out['id']}:{len(out['history'])}", priority=settings.fix_job_priority,
                                             request={"fix_run": out["id"]}, context={}, key=None, kind="fix")
    return JSONResponse({"fix_run": progress.event(out)})


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error")
    REQUESTS.labels(_api(request), "500").inc()
    return JSONResponse({"error": type(exc).__name__}, status_code=500)
