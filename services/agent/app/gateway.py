"""chat-gateway 의 저장소 연결 (agent 토큰, /repos 만). 범위는 gateway 가 정한다: fix/ 브랜치 쓰기, 읽기."""
from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

import httpx2


class Unavailable(Exception):
    """gateway·GitHub 에 닿지 못함 (검사 못 함: 시도로 세지 않고 다시)."""


class Denied(Exception):
    """연결이 허용하지 않음 (403) 또는 없음 (404)."""


class Gateway:
    def __init__(self, url: str, token: str, timeout: float = 20.0):
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout

    async def _req(self, method: str, path: str, params: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> Any:
        if method != "GET" and body is None:
            body = {}  # 게이트웨이는 GET 이 아닌 호출의 본문이 JSON 객체여야 받는다 (DELETE 도). 없으면 400 (12-14: fix/ 브랜치가 지워지지 않던 원인)
        try:
            async with httpx2.AsyncClient(timeout=self._timeout) as c:
                r = await c.request(method, self._url + path, params=params, json=body, headers=self._headers)
        except Exception as e:  # noqa: BLE001
            raise Unavailable(f"chat-gateway 에 닿지 못했습니다: {type(e).__name__}") from e
        if r.status_code in (403, 404):
            try:
                why = r.json().get("message") or r.json().get("detail")
            except ValueError:
                why = r.text[:200]
            raise Denied(str(why or r.status_code))
        if r.status_code >= 300:
            raise Unavailable(f"chat-gateway 응답 {r.status_code}")
        return r.json() if r.content else None

    async def kubescope_fix(self, fix: dict[str, Any]) -> bool:
        """수정안 한 줄을 KubeScope 로 (gateway 가 받는 토큰을 붙여 넘긴다). 넘겼으면 True."""
        data = await self._req("POST", "/kubescope/fixes", body=fix)
        return bool((data or {}).get("sent"))

    async def connections(self) -> dict[str, dict[str, Any]]:
        """agent 가 쓸 수 있는 연결 (role 있고 usable). gateway 가 아직 확인하지 못한 연결이 있으면 Unavailable:
        빼고 답하면 "이 저장소는 연결이 없다" 로 읽혀 수정안이 끝난다."""
        data = await self._req("GET", "/repos")
        conns = (data or {}).get("connections") or {}
        waiting = [f"{k}: {v['agent'].get('reason')}" for k, v in conns.items() if v.get("role") and (v.get("agent") or {}).get("retry")]
        if waiting:
            raise Unavailable("저장소 연결을 아직 확인하지 못했습니다 · " + ", ".join(waiting)[:300])
        return {k: v for k, v in conns.items() if v.get("role") and (v.get("agent") or {}).get("usable")}

    async def github(self, method: str, conn: str, rest: str, params: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> Any:
        return await self._req(method, f"/repos/{quote(conn, safe='')}/github/{rest}", params, body)

    async def read(self, conn: str, path: str, ref: str | None = None) -> tuple[str, str] | None:
        """파일 내용과 blob sha. 없으면 None."""
        try:
            data = await self.github("GET", conn, f"contents/{quote(path)}", {"ref": ref} if ref else None)
        except Denied as e:
            if "Not Found" in str(e) or "404" in str(e):
                return None
            raise
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        return base64.b64decode(data.get("content") or "").decode("utf-8", "replace"), data.get("sha") or ""

    async def listdir(self, conn: str, path: str, ref: str | None = None) -> list[dict[str, Any]]:
        """폴더에서 이 연결이 다루는 파일 (gateway 가 거른다)."""
        data = await self.github("GET", conn, f"contents/{quote(path)}", {"ref": ref} if ref else None)
        return data if isinstance(data, list) else []
