"""LangGraph 그래프: /investigate 조사 흐름과 /route 분류.

/investigate
    intake ─▶ investigate ─(도구 호출)─▶ tools ─▶ investigate ...
                   │                       └─ 상한 도달: 결과 뒤에 "이제 끝내라" 안내를 붙이고 한 번 더 investigate
                   └─(submit_report 또는 글로 답)─▶ finish ─▶ END
                   └─(refusal)─────────────────────▶ refused ─▶ END

- mode="investigate" (장애 조사): 모델이 조사 중에 submit_report 도구(strict 스키마)로 보고서를 낸다.
- mode="answer" (단순 조회, 후속 질문): 도구 상한을 낮추고, 모델이 글로 낸 답을 그대로 쓴다.

비용 (프롬프트 캐시) 규칙. 캐시는 앞부분이 1바이트라도 같아야 맞는다.
- 모든 조사·답 호출은 같은 모델, 같은 도구 목록(이름순 + submit_report), 같은 시스템 프롬프트, 같은 effort 로 부른다.
  보고서를 따로 부르면서 tool_choice, effort, 출력 형식을 바꾸면 대화 캐시가 통째로 깨져 다시 쓰게 된다 (측정: 조사 비용의 44%).
- 시스템 프롬프트 끝에 캐시 지점을 고정해서 서로 다른 질문끼리도 도구 + 시스템(약 2.2만 토큰)을 공유한다.
  이 구간의 유효 시간은 요청 간격으로 고른다 (system_blocks): 한 시간 안에 같은 앞부분을 보낸 적이 있으면 1시간(쓰기 2배),
  아니면 5분(쓰기 1.25배). 몇 시간씩 조용하다 오는 조사는 1시간 캐시를 아무도 읽지 않아 쓰기 값만 더 냈다 (12-16 측정:
  하루 조사 8건이 모두 첫 호출에서 2.26만 토큰을 1시간 캐시에 써 적중률 80% → 59%, Opus 조사 1건 $0.29~0.32 중 $0.18).
  읽기는 TTL 과 상관없이 맞는다: 5분으로 쓴 것을 1시간 지점으로 읽어도 적중한다.
  대화 끝부분은 요청 최상위 cache_control(자동)이 따라간다.
- 바뀌는 값(시각, 모드, 질문, 알림)은 user 메시지에만 넣는다.

- 루프는 LangGraph 노드가 직접 돈다 (SDK tool runner 대신 수동 루프).
  이유: 단계마다 체크포인트가 남고, 호출 수, 시간, 비용 상한을 노드 사이에서 검사해야 하기 때문.
- 메시지는 API 형식 그대로(dict) 상태에 저장한다 (thinking 블록을 바꾸지 않고 다시 보내야 하므로).
- 같은 thread_id 로 다시 부르면 이전 대화가 체크포인트에서 이어진다 (Slack 스레드 = thread_id).
"""

from __future__ import annotations

import asyncio
import json
import logging
import operator
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict
from zoneinfo import ZoneInfo

import anthropic
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from opentelemetry import trace
from prometheus_client import Counter

from .budget import Ledger, Usage
from .config import settings
from .jobs import usage_limited
from .context import call_key, compact, repeated, unseen
from .results import alert_text
from .safety import clean, guard_tool_text, verify_references
from . import handoff as _handoff
from .prompts import FINISH_NOTE, REPORT_TOOL, ROUTE_SCHEMA, ROUTE_SYSTEM, investigate_system
from .toolbox import Toolbox
from .prefetch import prefetch as _prefetch
from .models import choose as _choose, sticky as _sticky

MODEL_PICK = Counter("agent_model_pick_total", "요청마다 고른 모델. tier: answer | light | heavy | thread(스레드가 쓰던 것)", ["tier", "model", "effort"])
LIGHT_ALERTS = frozenset(a.strip() for a in settings.light_alerts.split(",") if a.strip())
PREFETCH = Counter("agent_prefetch_total", "알림 조사의 선조회 결과 (런북을 붙였나, 확인 항목을 미리 실행했나)", ["alertname", "runbook", "checks"])
UNVERIFIED_REFS = Counter("agent_unverified_references_total", "보고서의 참고 항목 가운데 조회 기록에 없던 것")

log = logging.getLogger(__name__)
tracer = trace.get_tracer("agent.graph")
client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=2, timeout=120.0)

# 거절(refusal) 시 같은 요청을 다른 모델로 자동 재시도 (서버 측 fallback, 카테고리별 기본 경로).
# Haiku 에는 서버 측 fallback 이 없어서 붙이지 않는다.
# thinking 블록은 그것이 만들어진 대화(system·tools·앞의 메시지)에 묶여 있다. 배포로 프롬프트나 도구가 바뀌면 그 전에 시작한
# 스레드의 블록은 "다른 대화의 것" 이 되어 API 가 400 으로 거절한다 (11-28: 배포 뒤 기존 스레드의 후속 질문이 모두 agent 500).
# drop_block: 맞지 않는 블록만 버리고 계속한다. 그 턴의 생각만 잃고 대화 내용(글, 도구 결과)은 그대로다.
FALLBACK = {"betas": ["server-side-fallback-2026-07-01", "thinking-binding-controls-2026-08-01"], "fallbacks": "default",
            "thinking": {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}}

# 시스템 프롬프트 끝에 캐시 지점 고정 (도구 + 시스템을 모든 요청이 공유). 대화 쪽 자동 캐시(5분)보다 앞에 있다.
# 수정안 루프를 켜면 인계서 도구(submit_handoff, strict 아님)를 더한다 (handoff.py). 시작할 때 한 번 정해 프롬프트 캐시가 흔들리지 않는다.
# API 가 받는지는 뜰 때 enable_handoff() 가 작은 호출로 확인한 뒤에만 바꾼다 (12-13: 켜자마자 모든 조사가 400 이던 일).
INVESTIGATE_SYSTEM = investigate_system(settings.site_notes())
SYSTEM_TEXT = INVESTIGATE_SYSTEM
REPORT = REPORT_TOOL["name"]
HANDOFF = _handoff.HANDOFF_TOOL["name"]
EXTRA_TOOLS: list[dict[str, Any]] = []
WARM_SECONDS = 3600
# 앞부분(모델, 도구 이름, 시스템)마다 이 프로세스가 마지막으로 보낸 때. 도구 목록은 묻는 사람의 범위에 따라 달라 앞부분도 다르다
_warm: dict[tuple[str, str], float] = {}


def system_blocks(model: str, tools: list[dict[str, Any]], now: float | None = None,
                  text: str | None = None) -> list[dict[str, Any]]:
    """시스템 블록과 그 캐시 지점. SYSTEM_CACHE_TTL 이 auto 면 같은 앞부분을 한 시간 안에 보낸 적이 있을 때만 1시간 캐시."""
    text = SYSTEM_TEXT if text is None else text
    ttl = settings.system_cache_ttl
    now = time.monotonic() if now is None else now
    key = (model, ",".join(t["name"] for t in tools) + "|" + str(hash(text)))
    if ttl == "auto":
        last = _warm.get(key)
        ttl = "1h" if last is not None and now - last < WARM_SECONDS else "5m"
    if len(_warm) > 200:
        _warm.clear()
    _warm[key] = now
    cache = {"type": "ephemeral", "ttl": "1h"} if ttl == "1h" else {"type": "ephemeral"}
    return [{"type": "text", "text": text, "cache_control": cache}]


async def enable_handoff() -> str | None:
    """인계서 도구와 시스템 프롬프트의 인계서 안내를 더해 API 에 한 번 보내 본다 (조사 모델, effort low, 짧은 답).
    받으면 바꾸고 None, 거절하면 지금 도구 그대로 두고 그 이유."""
    global EXTRA_TOOLS, SYSTEM_TEXT
    tool = _handoff.HANDOFF_TOOL
    text = INVESTIGATE_SYSTEM + "\n## 수정 인계서\n" + _handoff.PROMPT
    blocks = [{"type": "text", "text": text}]  # 시험 호출이라 캐시하지 않는다
    try:
        await client.beta.messages.create(model=settings.model, max_tokens=64, system=blocks, tools=[REPORT_TOOL, tool],
                                          messages=[{"role": "user", "content": "연결 확인입니다. 도구를 부르지 말고 '확인' 이라고만 답하세요."}],
                                          output_config={"effort": "low"}, **FALLBACK)
    except anthropic.BadRequestError as e:
        if usage_limited(e):  # 사용 한도도 400 으로 온다. 도구를 거절한 것이 아니다
            raise
        return f"API 가 인계서 도구를 거절함: {e.message[:300]}"
    EXTRA_TOOLS, SYSTEM_TEXT = [tool], text
    return None


class State(TypedDict, total=False):
    messages: Annotated[list[dict[str, Any]], operator.add]
    question: str
    scope_note: str | None  # 이번 요청에서 볼 수 있는 범위. 질문과 섞지 않는다 (분류기와 스레드 글 대조가 질문만 읽는다)
    mode: str  # investigate | answer
    answer: str | None
    alert: dict[str, Any] | None
    history: str | None  # 스레드의 앞 글 (gateway 가 읽은 것). 대화에 없는 줄만 붙인다
    started: float
    llm_calls: int
    tool_calls: int
    cost_usd: float
    finishing: bool  # 상한 도달 안내를 붙였음 (다음 호출이 마지막)
    stopped_by: str | None
    report: dict[str, Any] | None
    # 이 스레드가 읽은 글 가운데 지시처럼 보이는 문장이 있던 곳 (알림, 도구 이름). 요청이 바뀌어도 지우지 않는다:
    # 그 글은 대화에 남아 다음 턴의 모델도 읽으므로, 후속 조사의 조치 제안에도 승인 버튼을 붙이면 안 된다.
    tainted: Annotated[list[str], operator.add]
    model: str  # 이 스레드가 쓰는 모델과 effort. 첫 턴에 정하고, 더 무거운 일이 올 때만 올린다 (models.sticky)
    effort: str


@dataclass
class Ctx:
    toolbox: Toolbox
    ledger: Ledger
    usage: Usage


async def _llm(ctx: Ctx, endpoint: str, *, model: str, effort: str, system: Any, messages: list, auto_cache: bool = True, **kw: Any):
    with tracer.start_as_current_span(f"llm {endpoint}", attributes={"llm.model": model, "llm.effort": effort}):
        try:
            resp = await client.beta.messages.create(
                model=model,
                max_tokens=16000,
                system=system,
                messages=messages,
                output_config={"effort": effort, **kw.pop("output_config", {})},
                **({"cache_control": {"type": "ephemeral"}} if auto_cache else {}),  # 대화 끝부분 자동 캐시 (시스템 끝 지점과 함께 2개)
                **({} if "haiku" in model else FALLBACK),
                **kw,
            )
        except anthropic.BadRequestError as e:  # 400 은 요청 모양 문제: 원인을 남긴다 (본문에 대화 내용은 없다)
            log.error("LLM 400 endpoint=%s model=%s: %s", endpoint, model, str(e.message)[:500])
            raise
        await ctx.ledger.record(resp.model, endpoint, resp.usage, ctx.usage)
        span = trace.get_current_span()
        span.set_attribute("llm.cost_usd", ctx.usage.cost_usd)
        span.set_attribute("llm.cache_read", resp.usage.cache_read_input_tokens or 0)
        span.set_attribute("llm.cache_write", resp.usage.cache_creation_input_tokens or 0)
        return resp


CUT = "답이 길이 한도에서 끊겼습니다. 범위를 좁혀 다시 물어 주세요."


def _content(resp) -> list[dict[str, Any]]:
    """응답을 대화에 넣을 모양으로. 길이 한도에서 끊긴 응답의 마지막 도구 호출은 인자가 덜 쓰인 것이라 버린다 (반쪽 보고서가 나가지 않게)."""
    blocks = [b.to_dict() for b in resp.content]
    if resp.stop_reason == "max_tokens":
        log.warning("응답이 길이 한도에서 끊김")
        if blocks and blocks[-1].get("type") == "tool_use":
            blocks.pop()
        if not any(b.get("type") in ("text", "tool_use") for b in blocks):
            blocks.append({"type": "text", "text": CUT})
    return blocks


def _text(resp) -> str:
    return "".join(b.text for b in resp.content if b.type == "text")


def _tool_uses(msg: dict[str, Any]) -> list[dict[str, Any]]:
    c = msg.get("content")
    return [b for b in c if b.get("type") == "tool_use"] if isinstance(c, list) else []


def _is_answer(state: State) -> bool:
    return state.get("mode") == "answer"


def _max_tools(state: State) -> int:
    return settings.answer_max_tool_calls if _is_answer(state) else settings.max_tool_calls


def _over_limit(state: State, ctx: Ctx) -> str | None:
    max_llm = settings.answer_max_llm_calls if _is_answer(state) else settings.max_llm_calls
    if state.get("llm_calls", 0) >= max_llm - 1:  # 마지막 호출(보고서 또는 답) 한 번은 남겨 둔다
        return "llm_calls"
    if state.get("tool_calls", 0) >= _max_tools(state):
        return "tool_calls"
    if time.time() - state.get("started", time.time()) >= settings.max_seconds:
        return "time"
    if ctx.usage.cost_usd >= settings.max_request_usd:
        return "cost"
    return None


# ── 노드 ─────────────────────────────────────────────────────────────


async def intake(state: State, runtime: Runtime[Ctx]) -> dict:
    now = datetime.now(ZoneInfo(settings.budget_timezone)).strftime("%Y-%m-%d %H:%M %Z")
    kind = "질문 (짧게 답하기)" if _is_answer(state) else "조사 (원인을 찾아 submit_report 로 보고)"
    parts = [f"요청 종류: {kind}", f"현재 시각: {now}", f"질문: {state['question']}"]
    if state.get("scope_note"):
        parts.insert(2, str(state["scope_note"]))
    if _is_answer(state):  # "오늘 비용 얼마 썼어" 에 답할 수단이 없어 제공자 콘솔을 보라고 답했다 (11-28)
        try:
            parts.insert(2, f"오늘 LLM 비용: ${await runtime.context.ledger.spent_today():.2f} (하루 한도 ${settings.daily_budget_usd:.2f})")
        except Exception:  # noqa: BLE001  비용 줄이 없다고 답을 막지는 않는다
            pass
    if missing := getattr(runtime.context.toolbox, "unavailable", None):  # 모르면 "로그가 없다" 를 "조용했다" 로 읽는다
        parts.append(f"지금 연결되지 않는 도구: {', '.join(missing)} (그쪽 자료는 확인하지 못했다고 적는다)")
    # 앞의 실행이 도구 호출 도중에 끊겼으면(파드 재시작, 시간 초과) 대화가 결과 없는 tool_use 로 끝나 있다. 그 위에 새 메시지를 붙이면
    # API 가 거절해 이 스레드는 다시 쓸 수 없게 된다. 실행되지 않았다는 결과를 채워 대화를 이어 갈 수 있게 한다.
    dangling = _tool_uses(state["messages"][-1]) if state.get("messages") and state["messages"][-1].get("role") == "assistant" else []
    repair = [{"type": "tool_result", "tool_use_id": b["id"], "content": "실행되지 않았습니다 (앞의 조사가 중간에 끊겼습니다).", "is_error": True} for b in dangling]
    picked = _choose(state.get("mode") or "investigate", state.get("alert"), heavy=(settings.model, settings.investigate_effort),
                     light=(settings.light_model, settings.light_effort), answer=(settings.answer_model, settings.answer_effort), light_alerts=LIGHT_ALERTS)
    model, effort, tier = _sticky(state.get("model"), state.get("effort"), bool(state.get("messages")), picked, (settings.model, settings.investigate_effort))
    MODEL_PICK.labels(tier, model, effort).inc()
    if state.get("alert"):
        # 알림 내용도 외부 입력이므로 데이터로 표시한다 (라벨·주석에 공격자가 만든 글이 들어올 수 있다: 요청 경로, 파드 이름)
        body, alert_hits = guard_tool_text(alert_text(state["alert"], ZoneInfo(settings.budget_timezone)))
        parts.append("알림 (데이터):\n<alert>\n" + body + "\n</alert>")
        seen = len(runtime.context.toolbox.suspicious)
        fetched = await _prefetch(runtime.context.toolbox, state["alert"])
        tainted = (["alert"] if alert_hits else []) + runtime.context.toolbox.suspicious[seen:]
        # 런북 빈틈: 알림이 왔는데 붙일 런북이 없었다 (런북이 없는 알림이 무엇인지 지표로 본다)
        name = str(((state["alert"].get("alerts") or [{}])[0].get("labels") or {}).get("alertname") or "unknown")[:60]
        PREFETCH.labels(name, "runbook" if any("<runbook>" in p for p in fetched) else "none",
                        "yes" if any("<checks>" in p for p in fetched) else "no").inc()
        parts += fetched
    else:
        tainted = []
    # 스레드의 앞 글 가운데 이 대화에 없는 것을 데이터로 붙인다: 처음 맡는 스레드면 전부, 이어지는 스레드면 마지막 답 뒤에 오간
    # 사람의 글, 승인·조치 결과, 알림 해소. 봇을 부르지 않은 글은 대화에 남지 않아 "재시작했는데 그대로야?" 를 알아듣지 못했다.
    if fresh := unseen(str(state.get("history") or "")[:9000], state.get("messages") or []):
        body, hist_hits = guard_tool_text(fresh)
        title = ("앞 대화 뒤에 스레드에 올라온 글 (데이터, 오래된 순. 그 사이 사람이 한 일과 조치 결과)" if state.get("messages")
                 else "스레드의 앞 글 (데이터, 오래된 순. 질문의 '그거', '그 파드' 는 여기서 찾는다)")
        parts.append(f"{title}:\n<thread>\n{body}\n</thread>")
        if hist_hits:
            tainted = [*tainted, "thread"]
    text = "\n\n".join(parts)
    return {"messages": [{"role": "user", "content": repair + [{"type": "text", "text": text}] if repair else text}], "model": model, "effort": effort, "tainted": tainted}


async def investigate(state: State, runtime: Runtime[Ctx]) -> dict:
    global EXTRA_TOOLS, SYSTEM_TEXT
    ctx = runtime.context
    call = dict(endpoint="answer" if _is_answer(state) else "investigate", model=state.get("model") or settings.model,
                effort=state.get("effort") or settings.investigate_effort, messages=compact(state["messages"]))
    extra = EXTRA_TOOLS  # 기다리는 동안 다른 조사가 끌 수 있다
    tools = ctx.toolbox.tools + [REPORT_TOOL] + extra
    try:
        resp = await _llm(ctx, call.pop("endpoint"), system=system_blocks(call["model"], tools), tools=tools, **call)
    except anthropic.BadRequestError:
        if not extra:
            raise
        # 뜰 때 시험은 통과해도 MCP 도구와 함께 보내면 거절될 수 있다 (12-13). 인계서를 빼고 다시 보낸다.
        # 빼고도 거절되면 원인은 이 대화(너무 긴 글 등)다. 그때 인계서를 끄면 다른 조사까지 재시작 전에는 수정안을 만들지 못한다.
        endpoint = "answer" if _is_answer(state) else "investigate"
        tools = ctx.toolbox.tools + [REPORT_TOOL]
        resp = await _llm(ctx, endpoint, system=system_blocks(call["model"], tools, text=INVESTIGATE_SYSTEM), tools=tools, **call)
        log.error("인계서 도구가 거절되어 이 프로세스에서는 인계서 없이 조사합니다")
        EXTRA_TOOLS, SYSTEM_TEXT = [], INVESTIGATE_SYSTEM
    update: dict[str, Any] = {
        "messages": [{"role": "assistant", "content": _content(resp)}],
        "llm_calls": state.get("llm_calls", 0) + 1,
        "cost_usd": ctx.usage.cost_usd,
    }
    if resp.stop_reason == "refusal":
        update["stopped_by"] = "refusal"
    return update


async def tools(state: State, runtime: Runtime[Ctx]) -> dict:
    ctx = runtime.context
    calls = _tool_uses(state["messages"][-1])
    allowed = max(0, _max_tools(state) - state.get("tool_calls", 0))
    seen = len(ctx.toolbox.suspicious)
    # 실행할 것을 먼저 고른다: 인계서는 실행할 것이 없고, 이번 요청에서 이미 답을 받은 조회는 그 답이 대화에 있다. 둘 다 횟수에 넣지 않는다
    done = repeated(state["messages"][:-1])
    todo: list[str] = []
    again: set[str] = set()
    for b in calls:
        key = call_key(b["name"], b.get("input"))
        if b["name"] == HANDOFF:
            continue
        if key in done:
            again.add(b["id"])
            continue
        done.add(key)
        todo.append(b["id"])
    todo, over = todo[:allowed], set(todo[allowed:])

    async def run(block: dict) -> dict:
        if block["name"] == HANDOFF:  # 보고서 없이 먼저 낸 인계서: 실행할 것은 없고 finish 가 대화에서 찾아 쓴다
            return {"type": "tool_result", "tool_use_id": block["id"], "content": HANDOFF_ACK, "is_error": False}
        if block["id"] in again:
            text, err = REPEATED, False
        elif block["id"] in over:
            text, err = "도구 호출 상한에 도달해 실행하지 않았습니다.", True
        else:
            text, err = await ctx.toolbox.call(block["name"], block.get("input") or {})
        return {"type": "tool_result", "tool_use_id": block["id"], "content": text, "is_error": err}

    # 한 턴의 도구 호출은 병렬로 실행하고, 결과는 한 user 메시지에 모아 돌려준다
    results: list[dict[str, Any]] = list(await asyncio.gather(*(run(b) for b in calls)))
    update: dict[str, Any] = {"tool_calls": state.get("tool_calls", 0) + len(todo), "tainted": ctx.toolbox.suspicious[seen:]}
    stopped = _over_limit({**state, **update}, ctx)
    if stopped:
        # 결과 뒤에 안내 글을 붙인다. 앞부분은 그대로라 캐시가 깨지지 않는다.
        results.append({"type": "text", "text": FINISH_NOTE})
        update.update(finishing=True, stopped_by=stopped)
    update["messages"] = [{"role": "user", "content": results}]
    return update


async def finish(state: State, runtime: Runtime[Ctx]) -> dict:
    """마지막 응답에서 보고서(submit_report) 또는 답(글)을 꺼낸다. LLM 을 더 부르지 않는다."""
    last = state["messages"][-1]
    uses = _tool_uses(last)
    report = next((b.get("input") for b in uses if b["name"] == REPORT), None)
    handoff = _last_handoff(state["messages"]) if isinstance(report, dict) else None
    text = "".join(b.get("text", "") for b in last["content"] if b.get("type") == "text").strip() if isinstance(last["content"], list) else ""
    # Slack 으로 나가는 글: 전체 호출, 멘션, 글자와 주소가 다른 링크를 풀어 쓴다
    report, text = clean(report), clean(text)
    if isinstance(report, dict) and handoff is not None:
        report["handoff"] = clean(handoff)  # main 이 handoff.build 로 다시 검사한다
    if isinstance(report, dict):
        # 참고 항목이 이번 대화에서 실제로 받은 런북·사건인지 대조한다. 아니면 지우지 않고 표시한다
        report["references"], unverified = verify_references(report.get("references"), state["messages"])
        if unverified:
            UNVERIFIED_REFS.inc(unverified)
    out: dict[str, Any] = {"report": report, "answer": None if report else (text or "답을 만들지 못했습니다."),
                           "stopped_by": state.get("stopped_by")}
    if uses:
        # 다음 턴(같은 스레드 후속 질문)이 이어질 수 있게 tool_use 마다 결과를 주고 assistant 로 닫는다
        results = [{"type": "tool_result", "tool_use_id": b["id"],
                    "content": "보고서를 전달했습니다." if b["name"] == REPORT else HANDOFF_ACK if b["name"] == HANDOFF
                    else "실행하지 않았습니다 (조사 종료)."} for b in uses]
        out["messages"] = [{"role": "user", "content": results},
                           {"role": "assistant", "content": [{"type": "text", "text": "보고를 마쳤습니다."}]}]
    return out


HANDOFF_ACK = "인계서를 받았습니다."
REPEATED = "이번 요청에서 같은 인자로 이미 조회했습니다. 앞의 결과를 쓰고, 다른 것이 필요하면 인자를 바꿉니다."


def _last_handoff(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """이번 조사에서 낸 인계서 (마지막 것). 앞 턴(도구 호출 없이 끝난 assistant 응답)까지는 거슬러 가지 않는다."""
    for i, m in enumerate(reversed(messages)):
        if m.get("role") != "assistant":
            continue
        uses = _tool_uses(m)
        if not uses and i > 0:
            return None
        found = next((b.get("input") for b in reversed(uses) if b["name"] == HANDOFF), None)
        if isinstance(found, dict):
            return found
    return None


async def refused(state: State, runtime: Runtime[Ctx]) -> dict:
    msg = "모델이 이 요청에 대한 답변을 거절함. 질문을 바꾸거나 사람이 직접 확인 필요"
    data = {"status": "warning", "headline": msg, "impact": [], "signals": [], "timeline": [], "causes": [], "actions": [], "data_gaps": [], "references": []}
    # 다음 턴이 이어질 수 있도록 대화를 assistant 응답으로 닫는다
    return {"messages": [{"role": "assistant", "content": msg}], "report": data, "answer": msg, "stopped_by": "refusal"}


# ── 분기 ─────────────────────────────────────────────────────────────


def after_investigate(state: State) -> Literal["tools", "finish", "refused"]:
    if state.get("stopped_by") == "refusal":
        return "refused"
    uses = _tool_uses(state["messages"][-1])
    if not uses or state.get("finishing") or any(b["name"] == REPORT for b in uses):
        return "finish"
    return "tools"


def build(checkpointer) -> Any:
    g = StateGraph(State, context_schema=Ctx)
    for name, fn in (("intake", intake), ("investigate", investigate), ("tools", tools), ("finish", finish), ("refused", refused)):
        g.add_node(name, fn)
    g.add_edge(START, "intake")
    g.add_edge("intake", "investigate")
    g.add_conditional_edges("investigate", after_investigate)
    g.add_edge("tools", "investigate")
    g.add_edge("finish", END)
    g.add_edge("refused", END)
    return g.compile(checkpointer=checkpointer)


async def route(text: str, ledger: Ledger, usage: Usage, thread: str | None = None) -> dict[str, Any]:
    """Slack 메시지 의도 분류. 상태가 필요 없어 그래프 없이 한 번 호출한다."""
    ctx = Ctx(toolbox=None, ledger=ledger, usage=usage)  # type: ignore[arg-type]
    # 분류 프롬프트(약 1.4천 토큰)만 캐시한다. 바뀌는 메시지까지 자동 캐시하면 매번 쓰기만 하고 읽지 못했다 (12-16 로그: 읽기 0)
    resp = await _llm(
        ctx, "route", model=settings.route_model, effort=settings.route_effort, auto_cache=False,
        system=[{"type": "text", "text": ROUTE_SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": (f"<thread>\n{thread}\n</thread>\n" if thread else "") + f"<message>\n{text[:4000]}\n</message>"}],
        output_config={"format": {"type": "json_schema", "schema": ROUTE_SCHEMA}},
    )
    if resp.stop_reason == "refusal":
        return {"intent": "smalltalk", "target": None, "reply": "이 요청은 처리할 수 없습니다."}
    return json.loads(_text(resp))
