"""KubeScope 채널로 함께 보내기.

n8n 이 Slack 에 보내는 글 가운데 `kubescope` 정보(제목, 알림 라벨, 스레드)를 붙인 것만 KubeScope 의
받는 주소(`/hooks/messages`)에도 보낸다. KubeScope 가 라벨로 채널을 고른다.
Slack 전송이 먼저이고, 여기서 실패해도 Slack 쪽 결과는 바뀌지 않는다.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

# 라벨은 KubeScope 가 채널을 고르는 데만 쓴다. 이름 규칙에 맞는 것만, 값은 짧게.
_LABEL = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SLACK_LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|([^>]*))?>")
_MENTION = re.compile(r"<[@#!][^>]*>")
_EMOJI = {":lock:": "🔒", ":warning:": "⚠️", ":red_circle:": "🔴", ":large_yellow_circle:": "🟡", ":large_green_circle:": "🟢",
          ":white_circle:": "⚪", ":white_check_mark:": "✅", ":mag:": "🔍", ":hourglass_flowing_sand:": "⏳"}


class Meta(BaseModel):
    """n8n 이 붙이는 KubeScope 용 정보. 없으면 보내지 않는다."""

    kind: str = Field(default="bot", pattern=r"^(bot|answer)$")
    title: str = Field(max_length=300)
    thread: str = Field(default="", max_length=100)
    severity: str = Field(default="", max_length=30)
    labels: dict[str, str] = Field(default_factory=dict)


def plain(text: str) -> tuple[str, list[dict[str, str]]]:
    """Slack mrkdwn 을 읽을 수 있는 글로 바꾸고, 링크를 따로 꺼낸다."""
    links: list[dict[str, str]] = []

    def link(m: re.Match[str]) -> str:
        url, label = m.group(1), (m.group(2) or "").strip()
        if len(links) < 10 and all(x["url"] != url for x in links):
            links.append({"label": label[:100] or "링크", "url": url})
        return label or url

    out = _SLACK_LINK.sub(link, text or "")
    out = _MENTION.sub("", out)
    for k, v in _EMOJI.items():
        out = out.replace(k, v)
    out = re.sub(r":[a-z0-9_+-]+:", "", out)  # 모르는 이모지 이름은 뺀다
    out = out.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return re.sub(r"\n{3,}", "\n\n", out).strip(), links


def body_text(text: str, blocks: list[dict[str, Any]] | None) -> str:
    """blocks 가 있으면 section·context 의 글을 이어 붙이고, 없으면 text."""
    parts: list[str] = []
    for b in blocks or []:
        if b.get("type") == "section" and isinstance(b.get("text"), dict):
            parts.append(str(b["text"].get("text", "")))
        elif b.get("type") == "context":
            parts.extend(str(e.get("text", "")) for e in b.get("elements", []) if isinstance(e, dict))
    return "\n\n".join(p for p in parts if p) or text


def payload(meta: Meta, text: str, blocks: list[dict[str, Any]] | None) -> dict[str, Any]:
    body, links = plain(body_text(text, blocks))
    labels = {k: str(v)[:300] for k, v in list(meta.labels.items())[:40] if _LABEL.match(k)}
    title, _ = plain(meta.title)
    return {"kind": meta.kind, "thread": meta.thread, "severity": meta.severity, "title": title[:300] or "챗봇",
            "text": body[:4000], "labels": labels, "links": links}
