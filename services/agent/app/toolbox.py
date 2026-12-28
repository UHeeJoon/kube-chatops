"""MCP 서버의 도구를 Claude 도구 정의로 바꾸고, 호출을 해당 서버로 보낸다.

- 도구 이름은 `<서버>__<도구>` (예: prometheus__query_instant). 서버 간 이름 충돌을 막고 메트릭 라벨로도 쓴다.
- 조사 요청 하나마다 서버별 MCP 세션을 열고 닫는다 (MCP 서버는 stateless 라 연결 비용이 작다).
- 도구 정의는 이름순으로 정렬한다 → 요청마다 같은 바이트 → 프롬프트 캐시가 맞는다.
- 도구 결과는 <tool_output> 으로 감싸 '데이터'임을 표시하고 길이를 자른다.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from opentelemetry import trace
from prometheus_client import Counter, Histogram

from .config import settings
from .safety import guard_tool_text
from .scope import INCIDENT, Delegation, bot_scope, check, configure, usable, with_default

TOOL_CALLS = Counter("agent_tool_calls_total", "에이전트가 부른 MCP 도구 수", ["server", "tool", "status"])
MCP_UNAVAILABLE = Counter("agent_mcp_unavailable_total", "연결하지 못해 요청에서 뺀 MCP 서버 수", ["server"])
INJECTION = Counter("agent_injection_suspected_total", "지시처럼 보이는 문장이 든 도구 결과 수", ["server", "tool"])
TOOL_SECONDS = Histogram("agent_tool_duration_seconds", "MCP 도구 호출 시간", ["server"], buckets=(0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30))
configure(settings.default_namespace, settings.waf_namespace, settings.anomaly_namespace)
tracer = trace.get_tracer("agent.toolbox")
log = logging.getLogger("agent.toolbox")


class Toolbox:
    def __init__(self, delegation: Delegation | None = None) -> None:
        # delegation 이 있으면 (KubeScope 에서 온 질문) 묻는 사람의 권한으로만 조회한다: KubeScope 는 그 사람의 토큰으로,
        # 나머지 도구는 scope 안에서만. KubeScope 토큰이 없으면 KubeScope 도구를 빼고 시작한다.
        self.delegation = delegation
        # 위임이 없으면 봇 권한 (BOT_NAMESPACES). 범위 검사는 어느 쪽이든 한다: mcp-observe 의 한도(라벨)는 이보다 넓을 수 있다.
        self.bot = delegation is None
        self.scope = bot_scope(settings.bot_namespaces) if delegation is None else delegation.scope
        self.denied: list[str] = []  # 범위 밖이라 부르지 않은 도구 (감사·보고용)
        # 이번 요청에서 부른 도구: 이름, 인자, 결과(ok|error|denied), 걸린 ms. 돌려받은 내용은 넣지 않는다 (감사 기록용)
        self.calls: list[dict[str, Any]] = []
        self._stack = AsyncExitStack()
        self._clients: dict[str, Client] = {}
        self.tools: list[dict[str, Any]] = []
        self.suspicious: list[str] = []  # 이번 요청에서 지시문 의심 문장이 나온 도구 (보고에 표시)

    async def __aenter__(self) -> Toolbox:
        await self._stack.__aenter__()
        for name, (url, token) in settings.mcp_targets().items():
            if self.delegation is not None and name == "kubescope":
                if self.delegation.token is None:
                    continue
                token = self.delegation.token.get_secret_value()
            # 서버 하나가 죽어도 나머지 도구로 조사한다 (그 서버의 도구만 빠진다)
            try:
                http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=httpx2.Timeout(30.0, connect=5.0))
                client = await self._stack.enter_async_context(Client(streamable_http_client(url, http_client=http)))
                listed = await client.list_tools()
            except Exception as e:  # noqa: BLE001 — 연결·인증·프로토콜 오류 모두 같은 처리
                log.warning("MCP 서버 연결 실패, 이번 요청에서 제외: %s (%s: %s)", name, type(e).__name__, e)
                MCP_UNAVAILABLE.labels(name).inc()
                continue
            self._clients[name] = client
            for t in listed.tools:
                if not usable(f"{name}__{t.name}", self.scope, self.bot):
                    continue
                self.tools.append({"name": f"{name}__{t.name}", "description": t.description or "", "input_schema": t.input_schema})
        self.tools.sort(key=lambda t: t["name"])
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._stack.__aexit__(*exc)

    async def call(self, full_name: str, args: dict[str, Any]) -> tuple[str, bool]:
        server, _, tool = full_name.partition("__")
        args = with_default(full_name, args)
        reason = check(full_name, args, self.scope, self.bot)
        if reason is not None:
            self.denied.append(full_name)
            self.calls.append({"tool": full_name, "args": args, "status": "denied", "ms": 0})
            TOOL_CALLS.labels(server, tool, "denied").inc()
            log.info("범위 밖 도구 호출을 막음: %s", full_name)
            return f"<tool_output>\n{reason}\n</tool_output>", True
        if full_name in INCIDENT and not self.bot:  # 사건 기록은 묻는 사람이 볼 수 있는 네임스페이스의 것만 (서버가 거른다)
            args = {**args, "namespaces": list(self.scope.namespaces)}
        client = self._clients.get(server)
        if client is None:
            return f"알 수 없는 도구: {full_name}", True
        start = time.perf_counter()
        status = "ok"
        with tracer.start_as_current_span(f"mcp {full_name}", attributes={"mcp.server": server, "mcp.tool": tool}):
            try:
                result = await asyncio.wait_for(client.call_tool(tool, args), timeout=40)
                text = "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")
                is_error = bool(result.is_error) or text.startswith(("입력 오류", "도구 실행 실패"))
                status = "error" if is_error else "ok"
            except Exception as e:  # noqa: BLE001 — 도구 실패는 모델에게 오류 결과로 알린다
                text, is_error, status = f"도구 호출 실패: {type(e).__name__}: {e}", True, "error"
        TOOL_CALLS.labels(server, tool, status).inc()
        TOOL_SECONDS.labels(server).observe(time.perf_counter() - start)
        self.calls.append({"tool": full_name, "args": args, "status": status, "ms": round((time.perf_counter() - start) * 1000)})
        limit = settings.max_tool_result_chars
        if len(text) > limit:
            text = text[:limit] + "\n...[잘림]"
        text, hits = guard_tool_text(text)
        if hits:
            self.suspicious.append(full_name)
            INJECTION.labels(server, tool).inc()
            log.warning("도구 결과에 지시문 의심 문장 %d건: %s", hits, full_name)
        return f"<tool_output>\n{text}\n</tool_output>", is_error
