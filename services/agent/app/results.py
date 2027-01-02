"""도구 결과를 모델이 읽기 좋게: 시각을 현지 시각으로 맞추고, 긴 결과는 깨지지 않게 줄인다. 의존성 없는 순수 함수만 둔다."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

# 값 전체가 UTC 시각인 JSON 문자열만. 로그 줄 안의 시각은 원문이 증거라 건드리지 않는다 (따옴표 앞에 역슬래시가 있다)
_UTC = re.compile(r'(?<!\\)"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(?:Z|\+00:00)"')
# 도구마다 epoch 초(Prometheus)와 밀리초(Loki)가 섞여 있다
_EPOCH = re.compile(r'(?<!\\)"(ts|first_ts|last_ts|min_ts|max_ts)":\s?(\d{13}|\d{10})(?![\d.])')


def localize(text: str, tz: ZoneInfo) -> str:
    """시각을 시차가 적힌 현지 시각으로 바꾼다 (모델이 +9시간을 머리로 더하다 틀리지 않게)."""

    def utc(m: re.Match[str]) -> str:
        try:
            at = datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc).astimezone(tz)
        except (ValueError, OverflowError):  # 0001-01-01 같은 빈 값
            return m.group(0)
        iso = at.isoformat(timespec="seconds")
        return f'"{iso[:19]}{m.group(2) or ""}{iso[19:]}"'

    def epoch(m: re.Match[str]) -> str:
        sec = int(m.group(2)) // (1000 if len(m.group(2)) == 13 else 1)
        return f'"{m.group(1)}":"{datetime.fromtimestamp(sec, tz).isoformat(timespec="seconds")}"'

    return _EPOCH.sub(epoch, _UTC.sub(utc, text))


def _prune(value: Any, items: int, chars: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= chars else value[:chars] + f"…({len(value) - chars}자 생략)"
    if isinstance(value, dict):
        return {k: _prune(v, items, chars) for k, v in value.items()}
    if isinstance(value, list):
        if len(value) > items:
            # 최신순 목록은 앞이, 시간순 목록은 뒤가 중요하다. 앞 2/3 과 뒤 1/3 을 남긴다
            head, tail = items - items // 3, items // 3
            value = [*value[:head], f"(가운데 {len(value) - items}개 생략)", *(value[-tail:] if tail else [])]
        return [_prune(v, items, chars) for v in value]
    return value


def alert_text(alert: dict[str, Any], tz: ZoneInfo, limit: int = 6000) -> str:
    """모델에게 보일 알림. 모든 알림에 공통인 라벨·주석은 한 번만 적고, 몇 개가 울리는지 적는다."""
    labels, notes = alert.get("commonLabels") or {}, alert.get("commonAnnotations") or {}
    alerts = [a for a in alert.get("alerts") or [] if isinstance(a, dict)]

    def own(values: Any, common: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in (values or {}).items() if common.get(k) != v}

    rows = [{k: v for k, v in (("startsAt", a.get("startsAt")), ("labels", own(a.get("labels"), labels)), ("annotations", own(a.get("annotations"), notes))) if v}
            for a in alerts]
    out = {"status": alert.get("status"), "total": alert.get("total") or len(alerts), "commonLabels": labels, "commonAnnotations": notes, "alerts": rows}
    return fit(localize(json.dumps(out, ensure_ascii=False, separators=(",", ":")), tz), limit)


def fit(text: str, limit: int) -> str:
    """limit 글자를 넘는 JSON 은 긴 목록과 긴 글을 줄여 맞춘다 (중간에서 자르면 뒤의 항목이 소리 없이 사라진다). 아니면 앞부분만."""
    if len(text) <= limit:
        return text
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict | list):
        for items, chars in ((400, 8000), (150, 4000), (80, 2000), (40, 1000), (25, 500), (15, 300), (10, 200), (6, 150), (3, 100)):
            out = json.dumps(_prune(data, items, chars), ensure_ascii=False, separators=(",", ":"))
            if len(out) <= limit - 60:
                return out + "\n(길어서 목록 일부를 줄임. 범위를 좁히면 모두 보임)"
    return text[:limit] + f"\n...[뒤 {len(text) - limit}자 잘림. 범위를 좁혀 다시 조회]"
