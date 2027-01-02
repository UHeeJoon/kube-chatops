"""대화를 모델에 보낼 모양으로 다듬는 순수 함수. 저장된 대화(체크포인트)는 바꾸지 않는다.

- unseen: 스레드의 앞 글 가운데 에이전트가 아직 모르는 줄. 봇을 부르지 않은 글(사람의 말, 승인·조치 결과, 알림 해소)은
  에이전트의 대화에 남지 않으므로 다음 질문 때 함께 준다.
- compact: 끝난 지 오래된 턴의 도구 결과를 줄인다. 후속 질문마다 앞의 조회 결과 전부를 다시 보내면 값도 들고 지금 일과 섞인다.
- repeated: 이번 요청에서 이미 같은 인자로 부른 조회.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

TURN = "요청 종류:"  # intake 가 만드는 user 메시지의 첫 줄
QUESTION = "\n질문: "  # 그 메시지에서 사람이 물은 말
KEEP_CHARS = 1500  # 오래된 턴의 도구 결과에서 남기는 앞부분
MIN_SAVED = 20_000  # 이만큼(글자) 줄일 수 있을 때만 줄인다. 줄이면 대화 캐시를 다시 써야 한다
CLOSE = "\n</tool_output>"
SHORTENED = "\n...[앞 요청의 조회 결과라 줄임. 더 필요하면 다시 조회]"

_WHO = re.compile(r"^(봇|사람)(\([^)]*\))?:\s*")
_SKIPPED = re.compile(r"^\(중간 글 \d+개 생략\)$")
_NOT_WORD = re.compile(r"[\W_]+")


def _norm(text: Any) -> str:
    return _NOT_WORD.sub("", html.unescape(str(text or ""))).lower()


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def _post(line: str) -> tuple[str, str]:
    """스레드 글 한 줄 → (누가·언제, 내용). 시각이 있으면 같은 말이라도 다시 올라온 글은 다른 글이다."""
    m = _WHO.match(line)
    return (_norm(m.group(0)), _norm(line[m.end():])) if m else ("", _norm(line))


def _said(messages: list[dict[str, Any]]) -> tuple[set[tuple[str, str]], list[str], list[str]]:
    """(앞에서 붙인 스레드 글, 앞의 질문, 에이전트가 낸 말의 조각). 도구 결과는 보지 않는다."""
    posts, asked, own = set(), [], []
    for m in messages:
        for b in _blocks(m):
            if b.get("type") == "text" and m.get("role") == "user":
                text, _, thread = str(b.get("text") or "").partition("<thread>\n")
                posts |= {_post(ln) for ln in thread.partition("\n</thread>")[0].splitlines()}
                asked.append(text.partition(QUESTION)[2])
            elif b.get("type") == "text":
                own.append(_norm(b.get("text"))[:60])
            elif b.get("type") == "tool_use" and b.get("name") == "submit_report":
                report = b.get("input") or {}
                own.append(_norm(report.get("headline"))[:60])
                # 보고서의 세부는 스레드 댓글로 따로 나간다: 원인 제목으로 알아본다
                own += [_norm(c.get("title"))[:40] for c in report.get("causes") or [] if isinstance(c, dict)]
    return posts, [q for q in asked if q], [x for x in own if len(x) >= 8]


def _asked(body: str, questions: list[str]) -> bool:
    """앞의 질문인가. 짧은 말("응", "재시작")은 다른 질문의 앞부분일 수 있어 통째로 같아야 한다."""
    for q in questions:
        if q.startswith("[조회 범위"):  # 전에는 범위 안내를 질문 앞줄에 붙여 저장했다
            q = q.partition("\n")[2]
        if body == _norm(q.split("\n\n")[0]) or (len(body) >= 12 and _norm(q).startswith(body)):
            return True
    return False


def unseen(history: str | None, messages: list[dict[str, Any]]) -> str | None:
    """스레드의 앞 글에서 대화에 이미 있는 줄(앞 질문, 앞에서 붙인 글, 에이전트가 낸 답과 보고서)을 뺀다. 남는 것이 없으면 None."""
    lines = [ln for ln in (history or "").splitlines() if ln.strip()]
    if not messages:
        return "\n".join(lines) or None
    posts, questions, own = _said(messages)
    untimed = {body for who, body in posts if who in ("봇", "사람")}  # 시각을 붙이기 전에 저장된 대화
    out = []
    for line in lines:
        who, body = _post(line)
        if not body or _SKIPPED.match(line.strip()) or (who, body) in posts or body in untimed:
            continue
        if _asked(body, questions) if who.startswith("사람") else any(x in body for x in own):
            continue
        out.append(line)
    return "\n".join(out) or None


def turn_starts(messages: list[dict[str, Any]]) -> list[int]:
    return [i for i, m in enumerate(messages) if m.get("role") == "user"
            and any(b.get("type") == "text" and str(b.get("text") or "").startswith(TURN) for b in _blocks(m))]


def _short(content: Any) -> Any:
    if not isinstance(content, str) or len(content) <= KEEP_CHARS + len(SHORTENED) + len(CLOSE):
        return content
    return content[:KEEP_CHARS] + SHORTENED + (CLOSE if content.endswith(CLOSE) else "")


def compact(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """지금 턴과 바로 앞 턴은 그대로, 그 앞 턴들은 도구 결과를 줄이고 생각 블록을 뺀다. 줄일 것이 적으면 그대로 돌려준다.

    한 요청 안에서는 결과가 늘 같다 (앞 턴들은 바뀌지 않는다) → 도구를 오가는 동안 대화 캐시가 유지된다.
    앞부분이 바뀌면 그 뒤에 만든 생각 블록은 API 가 버린다 (graph.FALLBACK 의 drop_block). 오래된 것은 어차피 버려지므로 보내지 않는다.
    """
    starts = turn_starts(messages)
    if len(starts) < 3:
        return messages
    cut = starts[-2]
    saved, old = 0, []
    for m in messages[:cut]:
        content = m.get("content")
        if not isinstance(content, list):
            old.append(m)
            continue
        kept = []
        for b in content:
            if b.get("type") in ("thinking", "redacted_thinking"):
                continue
            if b.get("type") == "tool_result":
                text = _short(b.get("content"))
                if text is not b.get("content"):
                    saved += len(b["content"]) - len(text)
                    b = {**b, "content": text}
            kept.append(b)
        old.append({**m, "content": kept} if kept else m)
    return old + messages[cut:] if saved >= MIN_SAVED else messages


def call_key(name: str, args: Any) -> str:
    return f"{name} {json.dumps(args or {}, ensure_ascii=False, sort_keys=True)}"


def repeated(messages: list[dict[str, Any]]) -> set[str]:
    """이번 턴에서 이미 성공한 조회 (이름과 인자가 같으면 같은 조회)."""
    starts = turn_starts(messages)
    asked: dict[str, str] = {}
    done: set[str] = set()
    for m in messages[starts[-1] if starts else 0:]:
        for b in _blocks(m):
            if b.get("type") == "tool_use":
                asked[str(b.get("id"))] = call_key(str(b.get("name")), b.get("input"))
            elif b.get("type") == "tool_result" and not b.get("is_error") and b.get("tool_use_id") in asked:
                done.add(asked[b["tool_use_id"]])
    return done
