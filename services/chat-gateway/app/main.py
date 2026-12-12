"""chat-gateway: Slack 과 n8n 사이의 얇은 연결층.

- 받기: Slack Socket Mode(웹소켓, 공개 엔드포인트 없음)로 멘션, DM, 버튼 클릭을 받아 바로 ack 하고
  공통 이벤트 JSON 으로 n8n 내부 webhook 에 넘긴다. 판단(권한, 의도 분류)은 n8n 과 agent 가 한다.
- 보내기: n8n 이 `/slack/post`, `/slack/update` 를 부르면 Slack 에 메시지를 쓴다.
  Slack 토큰은 이 서비스에만 있다 (n8n 에는 Slack 자격 증명이 없다).
- 저장소: n8n 이 `/repos/<연결>/github/...` 를 부르면 연결 목록이 허용한 호출만 GitHub 에 보낸다 (app/repos.py).
  GitHub 인증은 이 서비스에만 있다.
- 감사: n8n 이 흐름이 끝날 때 `/audit` 에 결과를 보내면 JSON 한 줄로 남긴다 → Alloy → Loki.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import sys
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter, start_http_server
from pydantic import BaseModel, Field
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from . import alerts, forward, kubescope, layout, repos
from .config import settings


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": self.formatTime(record), "level": record.levelname.lower(), "logger": record.name, "msg": record.getMessage()}
        out.update(getattr(record, "fields", {}))
        return json.dumps(out, ensure_ascii=False)


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(_JsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("gateway")
audit_log = logging.getLogger("audit")

EVENTS = Counter("gateway_slack_events_total", "Slack 에서 받은 이벤트", ["type"])
FORWARD_FAILURES = Counter("gateway_forward_failures_total", "n8n 전달 실패")
POSTS = Counter("gateway_slack_posts_total", "Slack 에 쓴 메시지", ["method", "status"])
AUDITS = Counter("gateway_audit_events_total", "감사 로그 수", ["flow", "result"])
MIRRORS = Counter("gateway_kubescope_posts_total", "KubeScope 채널로 함께 보낸 글", ["status"])
QUESTIONS = Counter("gateway_kubescope_questions_total", "KubeScope 채널에서 온 질문", ["status"])
ACTIONS = Counter("gateway_kubescope_actions_total", "KubeScope 채널에서 누른 버튼", ["status"])
REPO_CALLS = Counter("gateway_repo_calls_total", "저장소 연결로 들어온 GitHub 호출", ["connection", "method", "result"])
PLATFORM = Counter("gateway_platform_alerts_total", "Alertmanager 에서 받은 플랫폼 알림 묶음", ["status", "result"])
ANSWERS = Counter("gateway_kubescope_answers_total", "KubeScope 질문에 보낸 답", ["method", "status"])

bolt = AsyncApp(token=settings.slack_bot_token.get_secret_value())
state: dict[str, Any] = {"bot_user_id": None, "session": None, "socket": None}

# Slack 은 ack 가 늦으면 같은 이벤트를 다시 보낸다. 최근 이벤트 키를 기억해 두 번 처리하지 않는다.
_seen: OrderedDict[str, float] = OrderedDict()


def _first_time(key: str) -> bool:
    if key in _seen:
        return False
    _seen[key] = time.time()
    while len(_seen) > 500:
        _seen.popitem(last=False)
    return True


def _clean_text(text: str) -> str:
    """멘션(<@U...>)을 지우고 공백을 정리한다."""
    return re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()


class _Retry(Exception):
    """n8n 이 아직 받을 수 없다 (연결 안 됨, 503). 같은 요청을 다시 보내도 두 번 처리되지 않는 경우만."""


async def _forward(payload: dict[str, Any]) -> bool:
    """Slack 이벤트를 n8n 으로. n8n 이 재시작 중이라 닿지 않으면(연결 거절·경로 없음·502/503) 잠시 뒤 다시 보낸다.

    시간 초과는 다시 보내지 않는다: n8n 이 이미 받아 처리 중일 수 있어서 두 번 처리될 수 있다.
    끝내 못 넘긴 것만 실패로 센다 (알림 AiopsSlackForwardFailing). 배포로 n8n 이 잠깐 내려가는 것은 실패가 아니다.
    """
    headers = {"Authorization": f"Bearer {settings.n8n_webhook_token.get_secret_value()}"}
    what = {k: payload.get(k) for k in ("type", "source", "user_id", "channel_id", "thread_id")} | {"action": (payload.get("action") or {}).get("id")}
    delays = forward.delays(settings.forward_retry_seconds)
    for attempt in range(len(delays) + 1):
        try:
            async with state["session"].post(
                settings.n8n_webhook_url, json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=settings.forward_timeout_seconds),
            ) as resp:
                if resp.status in (502, 503, 504):
                    raise _Retry(f"n8n 응답 {resp.status}")
                if resp.status >= 300:
                    raise RuntimeError(f"n8n 응답 {resp.status}")
            log.info("forwarded", extra={"fields": what | {"attempts": attempt + 1}})
            return True
        except (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, _Retry) as e:
            if attempt < len(delays):
                log.warning("forward retry", extra={"fields": what | {"attempt": attempt + 1, "error": f"{type(e).__name__}: {e}"}})
                await asyncio.sleep(delays[attempt])
                continue
            err = e
        except Exception as e:  # noqa: BLE001 — 실패하면 사용자에게 알리고 계속 동작
            err = e
        FORWARD_FAILURES.inc()
        log.error("forward failed", extra={"fields": what | {"attempts": attempt + 1, "error": f"{type(err).__name__}: {err}"}})
        return False
    return False


async def _handle_message(event: dict[str, Any], client, kind: str) -> None:
    if event.get("bot_id") or event.get("subtype"):
        return
    if not _first_time(f"{event.get('channel')}:{event.get('ts')}"):
        return
    EVENTS.labels(kind).inc()
    thread_ts = event.get("thread_ts") or event["ts"]
    payload = {
        "platform": "slack",
        "type": "message",
        "source": kind,  # mention | dm
        "user_id": event.get("user"),
        "channel_id": event["channel"],
        "thread_id": thread_ts,
        "message_ts": event["ts"],
        "text": _clean_text(event.get("text", "")),
    }
    try:  # 받았다는 표시. 권한(reactions:write)이 없어도 흐름은 계속
        await client.reactions_add(channel=event["channel"], timestamp=event["ts"], name="eyes")
    except Exception:  # noqa: BLE001
        pass
    if not await _forward(payload):
        await client.chat_postMessage(channel=event["channel"], thread_ts=thread_ts,
                                      text="지금은 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.")


@bolt.event("app_mention")
async def on_mention(event, client):
    await _handle_message(event, client, "mention")


@bolt.event("message")
async def on_message(event, client):
    # 채널 메시지는 app_mention 으로 따로 오므로 DM 만 처리한다
    if event.get("channel_type") == "im":
        await _handle_message(event, client, "dm")


@bolt.action(re.compile(".*"))
async def on_action(ack, body, client):
    await ack()
    action = (body.get("actions") or [{}])[0]
    # 링크 버튼(대응 문서, KubeScope, Grafana, MLflow)은 Slack 이 주소를 열어 준다. 받았다는 응답만 하고 n8n 에 넘기지 않는다
    if action.get("url") or forward.is_link(str(action.get("action_id") or "")):
        EVENTS.labels("link_click").inc()
        return
    msg = body.get("message") or {}
    channel = (body.get("channel") or {}).get("id")
    EVENTS.labels("button_click").inc()
    payload = {
        "platform": "slack",
        "type": "button_click",
        "user_id": (body.get("user") or {}).get("id"),
        "channel_id": channel,
        "thread_id": msg.get("thread_ts") or msg.get("ts"),
        "message_ts": msg.get("ts"),
        # 버튼이 달린 글의 내용. n8n 이 버튼을 누른 뒤 그 글을 고칠 때(승격 진행·완료 표시) 원래 블록이 필요하다
        "message": {"text": msg.get("text"), "blocks": layout.from_slack(msg)},
        "action": {"id": action.get("action_id"), "value": action.get("value")},
    }
    if not await _forward(payload) and channel:
        await client.chat_postEphemeral(channel=channel, user=payload["user_id"], text="버튼 처리에 실패했습니다.")


# ---- n8n 이 부르는 내부 API ----

def require_token(authorization: str = Header(default="")) -> None:
    expected = f"Bearer {settings.api_token.get_secret_value()}"
    if not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


class PostIn(BaseModel):
    channel: str | None = None  # 없으면 ALERT_CHANNEL
    thread_ts: str | None = None
    text: str = Field(max_length=4000)  # 알림, 접근성용 대체 텍스트
    blocks: list[dict[str, Any]] | None = None
    # 있으면 KubeScope 채널에도. 형식이 틀려도 Slack 전송은 막지 않도록 여기서는 검사하지 않는다 (_mirror 에서)
    kubescope: dict[str, Any] | None = None


class UpdateIn(BaseModel):
    channel: str
    ts: str
    text: str = Field(max_length=4000)
    blocks: list[dict[str, Any]] | None = None
    kubescope: dict[str, Any] | None = None


def _hook_ready() -> bool:
    token = settings.kubescope_hook_token
    return token is not None and bool(token.get_secret_value())


async def _hook_post(body: dict[str, Any]) -> None:
    token = settings.kubescope_hook_token
    assert token is not None
    async with state["session"].post(
        settings.kubescope_hook_url, json=body, headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        timeout=aiohttp.ClientTimeout(total=settings.forward_timeout_seconds),
    ) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"KubeScope 응답 {resp.status}")


async def _mirror(raw: dict[str, Any] | None, text: str, blocks: list[dict[str, Any]] | None, thread: str,
                  channel: str = "", ts: str = "") -> None:
    """KubeScope 채널로 함께 보낸다. 실패해도 Slack 쪽은 그대로 두고 지표와 로그만 남긴다.
    원래 Slack 글(channel, ts)을 key 로 함께 보내 버튼을 누를 수 있게 하고, 카드가 바뀌면 같은 글을 고친다."""
    if raw is None or not _hook_ready():
        return
    try:
        meta = kubescope.Meta.model_validate(raw)
    except ValueError as e:
        MIRRORS.labels("invalid").inc()
        log.warning("kubescope meta invalid", extra={"fields": {"error": str(e)[:300]}})
        return
    if not meta.thread:
        meta = meta.model_copy(update={"thread": thread})
    where = kubescope.origin(channel, ts, thread, text, blocks) if channel and ts else None
    try:
        await _hook_post(kubescope.payload(meta, text, blocks, key=ts, where=where))
        MIRRORS.labels("ok").inc()
    except Exception as e:  # noqa: BLE001
        MIRRORS.labels("error").inc()
        log.warning("kubescope mirror failed", extra={"fields": {"error": f"{type(e).__name__}: {e}"}})


async def _mirror_update(channel: str, ts: str, text: str, blocks: list[dict[str, Any]] | None) -> None:
    """kubescope 정보 없이 고친 Slack 카드(버튼을 누른 뒤 등): KubeScope 에 같은 글이 있으면 고친다 (없으면 아무 일도 없다)."""
    if not _hook_ready():
        return
    try:
        # 스레드는 처음 보낼 때 정해졌으므로 여기서는 모른다. origin 의 thread 는 KubeScope 가 가진 값을 지키도록 ts 로 둔다.
        await _hook_post(kubescope.update(ts, text, blocks, kubescope.origin(channel, ts, "", text, blocks)))
        MIRRORS.labels("update_ok").inc()
    except Exception as e:  # noqa: BLE001
        MIRRORS.labels("update_error").inc()
        log.warning("kubescope update failed", extra={"fields": {"error": f"{type(e).__name__}: {e}"}})


async def _kubescope_answer(reply_to: int, key: str, text: str, blocks: list[dict[str, Any]] | None, run: dict[str, Any] | None = None) -> None:
    """KubeScope 질문의 스레드에 답을 넣는다 (같은 key 면 고친다). 실패하면 예외."""
    token = settings.kubescope_hook_token
    if token is None or not token.get_secret_value():
        raise RuntimeError("KUBESCOPE_HOOK_TOKEN 이 없습니다")
    async with state["session"].post(
        # run(실행 내역)은 KubeScope c694248 부터 받는다. 그 전 KubeScope 는 모르는 필드라 답 전체를 거절한다 (배포 순서: KubeScope 먼저).
        settings.kubescope_hook_url, json=kubescope.answer(reply_to, key, text, blocks, run),
        headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        timeout=aiohttp.ClientTimeout(total=settings.forward_timeout_seconds),
    ) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"KubeScope 응답 {resp.status}")


async def _ask(q: dict[str, Any]) -> None:
    """KubeScope 질문 하나를 Slack 메시지와 같은 모양으로 n8n 에 넘긴다. 역할은 n8n 이 질문만(viewer) 으로 정한다."""
    thread = str(q.get("thread") or q.get("id") or "")
    if not thread.isdigit():
        QUESTIONS.labels("invalid").inc()
        return
    payload = {
        "platform": "kubescope",
        "type": "message",
        "source": "kubescope",
        "user_id": f"kubescope:{str(q.get('user', ''))[:64]}",
        "channel_id": kubescope.CHANNEL,
        "thread_id": thread,
        "message_ts": str(q.get("id", "")),
        "text": str(q.get("text", ""))[:4000],
        # 챗봇은 묻는 사람의 권한을 넘지 않는다: KubeScope 가 준 질문 하나짜리 토큰과 조회 범위를 그대로 넘긴다.
        # KubeScope 가 범위를 주지 않으면 빈 범위 (에이전트는 KubeScope 질문에 범위가 없으면 아무것도 조회하지 않는다)
        "delegation": {"token": q.get("token") or None, "scope": q.get("scope") if isinstance(q.get("scope"), dict) else {}},
    }
    if await _forward(payload):
        QUESTIONS.labels("forwarded").inc()
        return
    QUESTIONS.labels("forward_failed").inc()
    try:
        await _kubescope_answer(int(thread), kubescope.new_key(thread), "지금은 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.", None)
    except Exception as e:  # noqa: BLE001
        log.warning("kubescope answer failed", extra={"fields": {"error": f"{type(e).__name__}: {e}"}})


# KubeScope 사용자 ID → 이름. 버튼을 누른 사람을 n8n 이 <@kubescope:ID> 로 쓰면 Slack 에는 이름으로 바꿔 보인다.
_ks_names: dict[str, str] = {}


def _named(text: str, blocks: list[dict[str, Any]] | None) -> tuple[str, list[dict[str, Any]] | None]:
    if not _ks_names:
        return text, blocks
    return kubescope.names(text, _ks_names), kubescope.rename(blocks, _ks_names)


async def _act(a: dict[str, Any]) -> None:
    """KubeScope 채널에서 누른 버튼을 Slack 에서 누른 것처럼 n8n 에 넘긴다.
    누른 사람의 권한(channel.act)은 KubeScope 가 확인했으므로 operator 로 보낸다. 제안 확인·허용 대상·승인 정책은 n8n·agent 가 그대로 한다."""
    o = a.get("origin") if isinstance(a.get("origin"), dict) else {}
    user = str(a.get("user", ""))[:64]
    if not o.get("channel") or not o.get("ts") or not user:
        ACTIONS.labels("invalid").inc()
        return
    if len(_ks_names) > 1000:
        _ks_names.clear()
    _ks_names[user] = str(a.get("userName") or "KubeScope 사용자")[:60]
    payload = {
        "platform": "kubescope",
        "type": "button_click",
        "user_id": f"kubescope:{user}",
        "kubescope_role": "operator",
        "channel_id": o["channel"],
        "thread_id": o.get("thread") or o["ts"],
        "message_ts": o["ts"],
        "message": {"text": o.get("text"), "blocks": o.get("blocks")},
        "action": {"id": str(a.get("action", "")), "value": str(a.get("value", ""))},
    }
    if await _forward(payload):
        ACTIONS.labels("forwarded").inc()
        return
    ACTIONS.labels("forward_failed").inc()
    try:
        await bolt.client.chat_postMessage(channel=o["channel"], thread_ts=payload["thread_id"],
                                           text=f"KubeScope 에서 {_ks_names[user]} 님이 누른 버튼을 처리하지 못했습니다. 잠시 후 다시 눌러 주세요.")
    except Exception:  # noqa: BLE001
        pass


async def _poll_questions() -> None:
    """KubeScope 가 질문을 기다렸다 준다 (최대 20초). 실패하면 점점 늦춰 다시 묻는다."""
    token = settings.kubescope_hook_token
    assert token is not None
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
    backoff = 1.0
    while True:
        try:
            async with state["session"].get(settings.kubescope_questions_url, params={"wait": "20"}, headers=headers,
                                             timeout=aiohttp.ClientTimeout(total=40)) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"KubeScope 응답 {resp.status}")
                got = await resp.json()
                items = got.get("items") or []
                acts = got.get("actions") or []
            backoff = 1.0
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — KubeScope 가 잠시 없어도 Slack 쪽은 계속
            QUESTIONS.labels("poll_error").inc()
            log.warning("kubescope questions failed", extra={"fields": {"error": f"{type(e).__name__}: {e}", "retry_in": backoff}})
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
            continue
        for q in items:
            if isinstance(q, dict):
                await _ask(q)
        for a in acts:
            if isinstance(a, dict):
                await _act(a)


_tasks: set[asyncio.Task] = set()


def _later(coro) -> None:
    t = asyncio.create_task(coro)  # Slack 응답을 기다리게 하지 않는다
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def _mirror_later(*args) -> None:
    _later(_mirror(*args))


@asynccontextmanager
async def lifespan(_: FastAPI):
    start_http_server(settings.metrics_port)
    state["session"] = aiohttp.ClientSession()
    auth = await bolt.client.auth_test()
    state["bot_user_id"] = auth["user_id"]
    log.info("slack auth ok", extra={"fields": {"team": auth.get("team"), "bot_user_id": auth["user_id"]}})
    handler = AsyncSocketModeHandler(bolt, settings.slack_app_token.get_secret_value())
    await handler.connect_async()
    state["socket"] = handler
    log.info("socket mode connected")
    probe = asyncio.create_task(_load_repos())
    poller = None
    token = settings.kubescope_hook_token
    if token is not None and token.get_secret_value():
        poller = asyncio.create_task(_poll_questions())
        log.info("kubescope questions on")
    yield
    probe.cancel()
    if poller is not None:
        poller.cancel()
    await handler.close_async()
    await state["session"].close()


api = FastAPI(title="chat-gateway", docs_url=None, redoc_url=None, lifespan=lifespan)
app = api  # uvicorn app.main:app


@api.get("/healthz")
async def healthz():
    return {"status": "ok"}


@api.get("/readyz")
async def readyz():
    handler = state.get("socket")
    connected = bool(handler) and await handler.client.is_connected()
    return JSONResponse({"socket": connected}, status_code=200 if connected else 503)


@api.post("/slack/post", dependencies=[Depends(require_token)])
async def slack_post(body: PostIn):
    text, blocks = _named(body.text, body.blocks)
    body = body.model_copy(update={"text": text, "blocks": blocks})
    if body.channel == kubescope.CHANNEL:  # KubeScope 채널의 질문에 대한 답
        thread = body.thread_ts or ""
        try:
            key = kubescope.new_key(thread)
            await _kubescope_answer(int(thread), key, body.text, body.blocks)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="kubescope: thread_ts 는 질문 ID") from e
        except Exception as e:  # noqa: BLE001
            ANSWERS.labels("post", "error").inc()
            raise HTTPException(status_code=502, detail=f"kubescope: {e}") from e
        ANSWERS.labels("post", "ok").inc()
        return {"ok": True, "channel": kubescope.CHANNEL, "ts": key}
    channel = body.channel or settings.alert_channel
    if not channel:
        raise HTTPException(status_code=400, detail="channel 이 없고 ALERT_CHANNEL 도 설정되지 않았습니다")
    try:
        blocks, attachments = layout.to_slack(body.blocks)
        resp = await bolt.client.chat_postMessage(channel=channel, thread_ts=body.thread_ts, text=body.text, blocks=blocks,
                                                  attachments=attachments or None, unfurl_links=False, unfurl_media=False)
    except Exception as e:  # noqa: BLE001
        POSTS.labels("post", "error").inc()
        raise HTTPException(status_code=502, detail=f"slack: {e}") from e
    POSTS.labels("post", "ok").inc()
    _mirror_later(body.kubescope, body.text, body.blocks, body.thread_ts or resp["ts"], resp["channel"], resp["ts"])
    return {"ok": True, "channel": resp["channel"], "ts": resp["ts"]}


@api.post("/slack/update", dependencies=[Depends(require_token)])
async def slack_update(body: UpdateIn):
    text, blocks = _named(body.text, body.blocks)
    body = body.model_copy(update={"text": text, "blocks": blocks})
    if body.channel == kubescope.CHANNEL:
        try:
            await _kubescope_answer(kubescope.key_thread(body.ts), body.ts, body.text, body.blocks, kubescope.run_of(body.kubescope))
        except ValueError as e:
            raise HTTPException(status_code=400, detail="kubescope: ts 가 답의 key 가 아닙니다") from e
        except Exception as e:  # noqa: BLE001
            ANSWERS.labels("update", "error").inc()
            raise HTTPException(status_code=502, detail=f"kubescope: {e}") from e
        ANSWERS.labels("update", "ok").inc()
        return {"ok": True, "channel": kubescope.CHANNEL, "ts": body.ts}
    try:
        blocks, attachments = layout.to_slack(body.blocks)
        resp = await bolt.client.chat_update(channel=body.channel, ts=body.ts, text=body.text, blocks=blocks, attachments=attachments)
    except Exception as e:  # noqa: BLE001
        POSTS.labels("update", "error").inc()
        raise HTTPException(status_code=502, detail=f"slack: {e}") from e
    POSTS.labels("update", "ok").inc()
    if body.kubescope is not None:
        _mirror_later(body.kubescope, body.text, body.blocks, body.ts, resp["channel"], body.ts)
    else:
        _later(_mirror_update(resp["channel"], body.ts, body.text, body.blocks))
    return {"ok": True, "channel": resp["channel"], "ts": resp["ts"]}


# ---- 플랫폼 알림 (Alertmanager webhook) ----
# 묶음(groupKey)마다 Slack 글 하나. 처음 울리면 새 글, 다시 오면 같은 글을 고치고, 해소되면 머리를 "해소" 로 고친다.
# 글 위치는 메모리에 두고, gateway 가 재시작해 잊었으면 채널의 최근 글에서 메타데이터(묶음 해시)로 찾는다.
# 그래도 못 찾으면 새 글을 올린다 (해소 알림이 사라지는 것보다 낫다).
_alert_posts: OrderedDict[str, dict[str, str]] = OrderedDict()


def _group_id(group: dict[str, Any]) -> str:
    import hashlib
    return hashlib.sha256(str(group.get("groupKey") or json.dumps(group.get("groupLabels") or {}, sort_keys=True)).encode()).hexdigest()[:24]


def require_alertmanager(authorization: str = Header(default="")) -> None:
    token = settings.alertmanager_token
    if token is None:
        return  # 네트워크 정책이 Alertmanager 만 들여보낸다
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token.get_secret_value()}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


async def _find_alert_post(channel: str, gid: str) -> dict[str, str] | None:
    try:
        resp = await bolt.client.conversations_history(channel=channel, limit=200, include_all_metadata=True)
    except Exception as e:  # noqa: BLE001 — 권한(channels:history)이 없으면 새 글로
        log.warning("alert post lookup failed", extra={"fields": {"error": f"{type(e).__name__}: {e}"}})
        return None
    for msg in resp.get("messages", []):
        md = msg.get("metadata") or {}
        if md.get("event_type") == "platform_alert" and (md.get("event_payload") or {}).get("group") == gid:
            return {"channel": channel, "ts": msg["ts"]}
    return None


@api.post("/alerts/platform", dependencies=[Depends(require_alertmanager)])
async def platform_alert(request: Request):
    group = await request.json()
    status = "resolved" if group.get("status") == "resolved" else "firing"
    channel = settings.platform_alert_channel or settings.alert_channel
    if not channel:
        raise HTTPException(status_code=400, detail="PLATFORM_ALERT_CHANNEL/ALERT_CHANNEL 이 없습니다")
    msg = alerts.render(group, grafana_url=settings.grafana_url, kubescope_url=settings.kubescope_url)
    gid = _group_id(group)
    where = _alert_posts.get(gid) or await _find_alert_post(channel, gid)
    metadata = {"event_type": "platform_alert", "event_payload": {"group": gid, "status": status}}
    blocks, attachments = layout.to_slack(msg["blocks"])
    try:
        if where:
            await bolt.client.chat_update(channel=where["channel"], ts=where["ts"], text=msg["text"], blocks=blocks, attachments=attachments, metadata=metadata)
            fired = [a.get("fingerprint") for a in group.get("alerts") or [] if a.get("status") == "firing"]
            if status == "resolved" or where.get("fired") != ",".join(sorted(map(str, fired))):
                await bolt.client.chat_postMessage(channel=where["channel"], thread_ts=where["ts"], text=alerts.thread_note(group))
            where = {**where, "fired": ",".join(sorted(map(str, fired)))}
            result = "updated"
        else:
            resp = await bolt.client.chat_postMessage(channel=channel, text=msg["text"], blocks=blocks, attachments=attachments or None, metadata=metadata,
                                                      unfurl_links=False, unfurl_media=False)
            fired = [a.get("fingerprint") for a in group.get("alerts") or [] if a.get("status") == "firing"]
            where = {"channel": resp["channel"], "ts": resp["ts"], "fired": ",".join(sorted(map(str, fired)))}
            result = "posted"
            more = alerts.details(group)
            if more:
                try:
                    await bolt.client.chat_postMessage(channel=resp["channel"], thread_ts=resp["ts"], text=more, unfurl_links=False)
                except Exception as e:  # noqa: BLE001 — 본 글은 이미 올라갔다
                    log.warning("alert details failed", extra={"fields": {"error": f"{type(e).__name__}: {e}"}})
    except Exception as e:  # noqa: BLE001
        PLATFORM.labels(status, "error").inc()
        raise HTTPException(status_code=502, detail=f"slack: {e}") from e
    if status == "resolved":
        _alert_posts.pop(gid, None)
    else:
        _alert_posts[gid] = where
        while len(_alert_posts) > 500:
            _alert_posts.popitem(last=False)
    PLATFORM.labels(status, result).inc()
    return {"ok": True, "result": result, "ts": where["ts"]}


# ---- 저장소 연결 ----

async def _load_repos() -> None:
    """연결 목록을 읽고 연결마다 한 번 읽어 본다. 설정이 틀려도 Slack 쪽은 떠 있어야 하므로 여기서 죽지 않는다."""
    try:
        conns = repos.load(settings.repo_connections_file)
    except (ValueError, OSError) as e:
        log.error("repo connections rejected", extra={"fields": {"error": str(e)[:300]}})
        conns = {}
    key, token = settings.github_app_private_key, settings.github_token
    broker = repos.Broker(connections=conns, token=token.get_secret_value() if token and token.get_secret_value() else None,
                          app_id=settings.github_app_id or None, app_key=key.get_secret_value() if key and key.get_secret_value() else None,
                          api=settings.github_api_url.rstrip("/"))
    state["repos"] = broker
    if conns and broker.mode != "none":
        state["repo_probe"] = await broker.probe(state["session"])
    log.info("repo connections", extra={"fields": {"auth": broker.mode, "connections": {n: c.repo for n, c in conns.items()},
                                                   "probe": state.get("repo_probe", {})}})


def _broker() -> repos.Broker:
    broker = state.get("repos")
    if broker is None:
        raise HTTPException(status_code=503, detail="저장소 연결을 아직 읽지 못했습니다")
    return broker


@api.get("/repos", dependencies=[Depends(require_token)])
async def repo_list():
    """연결 목록 (비밀 없음). probe 는 뜰 때 기본 브랜치를 읽어 본 응답 코드다 (200 이면 닿는다)."""
    broker = _broker()
    probe = state.get("repo_probe", {})
    return {"auth": broker.mode, "connections": {n: {**c.public(), "probe": probe.get(n)} for n, c in broker.connections.items()}}


@api.api_route("/repos/{name}/github/{rest:path}", methods=["GET", "PUT", "POST"], dependencies=[Depends(require_token)])
async def repo_call(name: str, rest: str, request: Request):
    """GitHub 응답 코드와 본문을 그대로 돌려준다. 연결이 허용하지 않는 호출은 403 과 이유."""
    broker = _broker()
    conn = broker.connections.get(name)
    if conn is None:
        REPO_CALLS.labels("unknown", request.method, "no_connection").inc()
        return JSONResponse({"message": f"저장소 연결 '{name[:40]}' 이 없습니다. 연결 목록(repos.json)에 더하세요."}, status_code=404)
    query = dict(request.query_params)
    body = None
    if request.method != "GET":
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"message": "본문은 JSON 객체여야 합니다"}, status_code=400)
    rest, query, body = repos.resolve(conn, rest, query, body)
    why = repos.check(conn, request.method, rest, query, body)
    if why:
        REPO_CALLS.labels(name, request.method, "denied").inc()
        audit_log.info("audit", extra={"fields": {"audit": True, "flow": "gateway-repos", "result": "denied", "connection": name,
                                                  "repo": conn.repo, "method": request.method, "path": rest[:200], "reason": why}})
        return JSONResponse({"message": f"저장소 연결 '{name}' 이 허용하지 않습니다: {why}"}, status_code=403)
    try:
        status, data = await broker.call(state["session"], conn, request.method, rest, query, body)
    except (aiohttp.ClientError, TimeoutError) as e:
        REPO_CALLS.labels(name, request.method, "error").inc()
        return JSONResponse({"message": f"GitHub 에 닿지 못했습니다: {type(e).__name__}"}, status_code=502)
    REPO_CALLS.labels(name, request.method, str(status)).inc()
    if request.method != "GET":  # 쓰기는 모두 남긴다
        audit_log.info("audit", extra={"fields": {"audit": True, "flow": "gateway-repos", "result": f"github:{status}", "connection": name,
                                                  "repo": conn.repo, "method": request.method, "path": rest[:200],
                                                  "branch": str(body.get("branch") or body.get("ref") or body.get("head") or conn.branch)[:100]}})
    return JSONResponse(data, status_code=status)


@api.post("/audit", dependencies=[Depends(require_token)])
async def audit(record: dict[str, Any]):
    flow = str(record.get("flow", "unknown"))[:40]
    result = str(record.get("result", "unknown"))[:40]
    AUDITS.labels(flow, result).inc()
    audit_log.info("audit", extra={"fields": {"audit": True, **record}})
    return {"ok": True}


if __name__ == "__main__":  # 로컬 실행용
    import uvicorn

    asyncio.run(uvicorn.Server(uvicorn.Config(api, host="0.0.0.0", port=8080)).serve())
