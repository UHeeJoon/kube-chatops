"""조치 제안 (12-03, 보안 검토 16·17).

보고서의 승인 버튼은 제안 하나를 가리킨다. 버튼 값은 임의의 id 뿐이고, 무엇을(조치, 네임스페이스, 이름) 할지는 여기 저장된 것을 쓴다.
- 버튼 값을 바꿔 보내도 다른 대상을 건드릴 수 없다 (id 를 모르면 아무것도 못 한다).
- 제안은 그 Slack 글(채널, 글 ts) 에 묶인다. 다른 글에서 같은 id 를 보내면 거절한다.
- 한 번만 쓴다. 연타나 두 명이 동시에 눌러도 하나만 통과한다 (조건부 update 하나로 정한다).
- 만료(1시간)는 서버 시각으로 본다. 이벤트 안의 글 ts 는 보낸 쪽이 바꿀 수 있다.
결과가 다시 전달돼 같은 보고서를 다시 그릴 때는 같은 제안을 돌려준다. 이미 쓴 것은 used 로 알려 버튼 대신 "승인됨" 을 그린다.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

from psycopg_pool import AsyncConnectionPool

ACTIONS = frozenset({"restart", "scale", "rollback"})
TTL_MINUTES = 60
MAX_ITEMS = 5
_NS = re.compile(r"^[a-z0-9-]{1,63}$")
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_TS = re.compile(r"^\d{1,12}\.\d{1,9}$")
_CHANNEL = re.compile(r"^[A-Z0-9]{1,32}$")
_ID = re.compile(r"^[0-9a-f]{32}$")

SCHEMA = (
    """
    create table if not exists action_proposals (
      id text primary key,
      action text not null,
      namespace text not null,
      name text not null,
      channel text not null,
      message_ts text not null,
      created_at timestamptz not null default now(),
      expires_at timestamptz not null,
      used_at timestamptz,
      used_by text,
      unique (channel, message_ts, action, namespace, name)
    )
    """,
    "create index if not exists action_proposals_expires on action_proposals (expires_at)",
)


class Invalid(ValueError):
    """요청 형식이 틀렸다 (400)."""


def check_place(channel: Any, message_ts: Any) -> tuple[str, str]:
    channel, message_ts = str(channel or ""), str(message_ts or "")
    if not _CHANNEL.match(channel) or not _TS.match(message_ts):
        raise Invalid("채널 또는 글 ts 형식이 틀렸습니다")
    return channel, message_ts


def check_item(item: Any) -> tuple[str, str, str]:
    if not isinstance(item, dict):
        raise Invalid("제안 형식이 틀렸습니다")
    action, ns, name = str(item.get("action") or ""), str(item.get("namespace") or ""), str(item.get("name") or "")
    if action not in ACTIONS or not _NS.match(ns) or not _NAME.match(name):
        raise Invalid("조치 또는 대상 형식이 틀렸습니다")
    return action, ns, name


class Proposals:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            for stmt in SCHEMA:
                await conn.execute(stmt)

    async def register(self, channel: Any, message_ts: Any, items: Any) -> list[dict[str, Any]]:
        """제안을 저장하고 [{id, used}] 를 같은 순서로 돌려준다. 같은 글의 같은 제안은 처음 것을 그대로 쓴다."""
        channel, message_ts = check_place(channel, message_ts)
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise Invalid(f"제안은 최대 {MAX_ITEMS}개입니다")
        parsed = [check_item(i) for i in items]
        out = []
        async with self.pool.connection() as conn:
            for action, ns, name in parsed:
                await conn.execute(
                    "insert into action_proposals (id, action, namespace, name, channel, message_ts, expires_at) "
                    "values (%s, %s, %s, %s, %s, %s, now() + make_interval(mins => %s)) "
                    "on conflict (channel, message_ts, action, namespace, name) do nothing",
                    (secrets.token_hex(16), action, ns, name, channel, message_ts, TTL_MINUTES))
                row = await (await conn.execute(
                    "select id, used_at is not null as used, used_by from action_proposals "
                    "where channel = %s and message_ts = %s and action = %s and namespace = %s and name = %s",
                    (channel, message_ts, action, ns, name))).fetchone()
                out.append({"id": row["id"], "used": row["used"], "used_by": row["used_by"]})
            await conn.execute("delete from action_proposals where expires_at < now() - interval '7 days'")
        return out

    async def use(self, proposal_id: Any, action: Any, user_id: Any, channel: Any, message_ts: Any) -> tuple[int, dict[str, Any]]:
        """제안을 한 번 쓴다. (200, {namespace, name}) 또는 (404 모름 · 409 이미 씀 · 410 만료, {error})."""
        proposal_id = str(proposal_id or "")
        if not _ID.match(proposal_id):
            raise Invalid("제안 id 형식이 틀렸습니다")
        channel, message_ts = check_place(channel, message_ts)
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "update action_proposals set used_at = now(), used_by = %s "
                "where id = %s and action = %s and channel = %s and message_ts = %s and used_at is null and expires_at > now() "
                "returning namespace, name",
                (str(user_id or "")[:64], proposal_id, str(action or ""), channel, message_ts))).fetchone()
            if row:
                return 200, {"namespace": row["namespace"], "name": row["name"]}
            why = await (await conn.execute(
                "select used_at is not null as used, expires_at <= now() as expired, used_by from action_proposals "
                "where id = %s and action = %s and channel = %s and message_ts = %s",
                (proposal_id, str(action or ""), channel, message_ts))).fetchone()
        if why is None:
            return 404, {"error": "이 글의 제안이 아닙니다"}
        if why["used"]:
            return 409, {"error": "이미 실행한 제안입니다", "used_by": why["used_by"]}
        return 410, {"error": f"제안이 만료됐습니다 ({TTL_MINUTES}분)"}
