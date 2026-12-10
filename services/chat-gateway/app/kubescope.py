"""KubeScope 채널로 함께 보내기.

n8n 이 Slack 에 보내는 글 가운데 `kubescope` 정보(제목, 알림 라벨, 스레드)를 붙인 것만 KubeScope 의
받는 주소(`/hooks/messages`)에도 보낸다. KubeScope 가 라벨로 채널을 고른다.
Slack 전송이 먼저이고, 여기서 실패해도 Slack 쪽 결과는 바뀌지 않는다.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

from pydantic import BaseModel, Field

# 라벨은 KubeScope 가 채널을 고르는 데만 쓴다. 이름 규칙에 맞는 것만, 값은 짧게.
_LABEL = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SLACK_LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|([^>]*))?>")
_MENTION = re.compile(r"<[@#!][^>]*>")
# 알림 글의 상태 표시(장애 🔴 · 경고 🟠 · 해소 🟢 · 알림 🔵 · 참고 ⚪)와 결과 표시. 없는 이름은 지워지므로 n8n 이 쓰는 것은 모두 둔다.
_EMOJI = {":lock:": "🔒", ":warning:": "⚠️", ":red_circle:": "🔴", ":large_orange_circle:": "🟠", ":large_yellow_circle:": "🟡",
          ":large_green_circle:": "🟢", ":large_blue_circle:": "🔵", ":white_circle:": "⚪", ":white_check_mark:": "✅", ":x:": "❌",
          ":mag:": "🔍", ":hourglass_flowing_sand:": "⏳", ":no_entry:": "⛔", ":gear:": "⚙️", ":rocket:": "🚀", ":shield:": "🛡️",
          ":arrows_counterclockwise:": "🔄", ":wastebasket:": "🗑️", ":no_bell:": "🔕"}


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
        # Slack 은 도메인처럼 보이는 글(kube-chatops.io/runtime-guard)을 스스로 링크로 바꾼다. 이름이 주소 그대로면 글로만 둔다.
        if label and re.sub(r"^https?://", "", url) == label:
            return label
        if len(links) < 10 and all(x["url"] != url for x in links):
            links.append({"label": label[:100] or "링크", "url": url})
        return label or url

    out = _SLACK_LINK.sub(link, text or "")
    out = _MENTION.sub("", out)
    for k, v in _EMOJI.items():
        out = out.replace(k, v)
    out = re.sub(r":[a-z0-9_+-]+:", "", out)  # 모르는 이모지 이름은 뺀다
    out = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", out)  # *굵게* (KubeScope 는 글만 보인다)
    out = out.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return re.sub(r"\n{3,}", "\n\n", out).strip(), links


def body_text(text: str, blocks: list[dict[str, Any]] | None) -> str:
    """blocks 가 있으면 section(글과 근거 칸)·context 의 글을 이어 붙이고, 없으면 text."""
    parts: list[str] = []
    for b in blocks or []:
        if b.get("type") == "section" and isinstance(b.get("text"), dict):
            parts.append(str(b["text"].get("text", "")))
        if b.get("type") == "section" and isinstance(b.get("fields"), list):
            # 근거 칸("*이름*\n값") → "이름: 값" 한 줄씩
            parts.append("\n".join(str(f.get("text", "")).replace("\n", ": ", 1) for f in b["fields"] if isinstance(f, dict)))
        elif b.get("type") == "context":
            parts.extend(str(e.get("text", "")) for e in b.get("elements", []) if isinstance(e, dict))
    return "\n\n".join(p for p in parts if p) or text


# KubeScope 채널의 질문은 n8n 에 channel_id 가 이 값, thread_id 가 질문 스레드(첫 질문 ID)로 간다.
# n8n 이 이 channel 로 /slack/post·/slack/update 를 부르면 Slack 대신 KubeScope 의 그 스레드에 답으로 넣는다.
CHANNEL = "kubescope"
_KEY = re.compile(r"^ks-([0-9]{1,18})-[0-9a-f]{12}$")


def new_key(thread: str) -> str:
    """답 하나의 이름. Slack 의 ts 자리에 돌려주고, 고칠 때 이 값으로 같은 답을 찾는다."""
    if not thread.isdigit():
        raise ValueError("thread 는 질문 ID")
    return f"ks-{int(thread)}-{secrets.token_hex(6)}"


def key_thread(key: str) -> int:
    m = _KEY.match(key)
    if not m:
        raise ValueError("KubeScope 답의 key 가 아닙니다")
    return int(m.group(1))


def answer(reply_to: int, key: str, text: str, blocks: list[dict[str, Any]] | None, run: dict[str, Any] | None = None) -> dict[str, Any]:
    """KubeScope 질문에 대한 답 (n8n 이 Slack 에 쓰듯 보낸 글). run 은 마지막 답에만: KubeScope 가 감사 기록에 남긴다."""
    body, links = plain(body_text(text, blocks))
    first = (body.splitlines() or ["답"])[0]
    out = {"kind": "answer", "reply_to": reply_to, "key": key, "title": first[:120] or "답", "text": body[:4000], "links": links}
    if run:
        out["run"] = run
    return out


RUN_MAX = 32_000


def run_of(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """n8n 이 답에 붙인 실행 내역 (kubescope.run). 모양이 틀리거나 너무 크면 버린다 (답은 그대로 보낸다)."""
    run = (meta or {}).get("run")
    if not isinstance(run, dict):
        return None
    tools = [t for t in run.get("tools") or [] if isinstance(t, dict)][:50]
    out = {
        "result": str(run.get("result") or "")[:40],
        "seconds": _num(run.get("seconds")),
        "cost_usd": _num(run.get("cost_usd")),
        "llm_calls": int(_num(run.get("llm_calls"))),
        "tool_calls": int(_num(run.get("tool_calls"))),
        "model": str(run.get("model") or "")[:80],
        "stopped_by": str(run.get("stopped_by") or "")[:40],
        "tools": [{"tool": str(t.get("tool") or "")[:120], "args": t.get("args") if isinstance(t.get("args"), dict) else {},
                   "status": str(t.get("status") or "")[:10], "ms": int(_num(t.get("ms")))} for t in tools],
        "denied": [str(x)[:120] for x in (run.get("denied") or [])][:50],
    }
    if len(json.dumps(out, ensure_ascii=False)) > RUN_MAX:  # 인자가 큰 도구 호출이 많으면 인자를 뺀다
        for t in out["tools"]:
            t["args"] = {}
    return out


def _num(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x and abs(x) < 1e9 else 0.0


_ACTION = re.compile(r"^(act|sec|mlops|policy)_[a-z_]{1,40}$")
VALUE_MAX = 500  # KubeScope 도 같은 한도. 정책 제안 버튼의 값(id·틀·값 JSON)이 들어가야 한다


def _txt(x: Any) -> str:
    return str(x.get("text", "")) if isinstance(x, dict) else ""


def actions(blocks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Slack 카드의 버튼(actions 블록)을 KubeScope 버튼으로. 조치·보안·학습·정책 제안 버튼만, 확인 창 문구까지.
    주소로 가는 버튼(url, 예: MLflow)은 n8n 에 넘길 일이 없어 빼고, 값이 한도를 넘는 버튼도 뺀다 (잘린 값은 거절된다)."""
    out: list[dict[str, Any]] = []
    for b in blocks or []:
        if b.get("type") != "actions":
            continue
        for e in b.get("elements") or []:
            if not isinstance(e, dict) or e.get("type") != "button" or not _ACTION.match(str(e.get("action_id", ""))) or e.get("url"):
                continue
            if len(str(e.get("value", ""))) > VALUE_MAX:
                continue
            a: dict[str, Any] = {"id": e["action_id"], "value": str(e.get("value", "")), "label": plain(_txt(e.get("text")))[0][:75] or e["action_id"]}
            if e.get("style") in ("primary", "danger"):
                a["style"] = e["style"]
            c = e.get("confirm")
            if isinstance(c, dict):
                a["confirm"] = {"title": plain(_txt(c.get("title")))[0][:100], "text": plain(_txt(c.get("text")))[0][:600], "ok": plain(_txt(c.get("confirm")))[0][:30]}
            out.append(a)
    return out[:5]


def origin(channel: str, ts: str, thread: str, text: str, blocks: list[dict[str, Any]] | None) -> dict[str, Any]:
    """KubeScope 에 맡겼다가 버튼을 누르면 돌려받는 원래 Slack 글. n8n 이 카드를 고칠 때 원래 블록이 필요하다."""
    return {"channel": channel, "ts": ts, "thread": thread, "text": text, "blocks": blocks or []}


def payload(meta: Meta, text: str, blocks: list[dict[str, Any]] | None, key: str = "", where: dict[str, Any] | None = None) -> dict[str, Any]:
    body, links = plain(body_text(text, blocks))
    labels = {k: str(v)[:300] for k, v in list(meta.labels.items())[:40] if _LABEL.match(k)}
    title, _ = plain(meta.title)
    out = {"kind": meta.kind, "thread": meta.thread, "severity": meta.severity, "title": title[:300] or "챗봇",
           "text": body[:4000], "labels": labels, "links": links}
    if key and meta.kind == "bot":
        out |= {"key": key, "actions": actions(blocks)}
        if where:
            out["origin"] = where
    return out


def update(key: str, text: str, blocks: list[dict[str, Any]] | None, where: dict[str, Any]) -> dict[str, Any]:
    """Slack 카드를 고치면 KubeScope 의 같은 글(있으면)도 고친다. 제목·라벨은 그대로 둔다."""
    body, links = plain(body_text(text, blocks))
    return {"kind": "bot", "title": "-", "key": key, "update_only": True, "text": body[:4000], "links": links,
            "actions": actions(blocks), "origin": where}


_KS_MENTION = re.compile(r"<@kubescope:([0-9a-f-]{36})>")


def names(text: str, known: dict[str, str]) -> str:
    """n8n 이 승인한 사람을 <@user_id> 로 쓴다. KubeScope 사용자는 Slack 사용자가 아니므로 이름으로 바꾼다."""
    return _KS_MENTION.sub(lambda m: f"*{known.get(m.group(1), 'KubeScope 사용자')}* (KubeScope)", text)


def rename(value: Any, known: dict[str, str]) -> Any:
    """블록 안의 글까지 names 를 적용한다."""
    if isinstance(value, str):
        return names(value, known) if "<@kubescope:" in value else value
    if isinstance(value, list):
        return [rename(v, known) for v in value]
    if isinstance(value, dict):
        return {k: rename(v, known) for k, v in value.items()}
    return value
