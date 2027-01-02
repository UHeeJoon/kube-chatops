"""분 단위 판정을 시간으로 정리한다: 이상 구간 묶기, 끊긴 요청 지표 채우기. MCP 의존성 없이 시험한다."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

STEP = 60  # 판정 간격 (초)
KST = timezone(timedelta(hours=9))


def kst(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=KST).strftime("%m-%d %H:%M")


def segments(rows: list[dict], preds: list[dict]) -> list[dict]:
    """연속된 이상 분을 구간으로 묶는다. 구간마다 시작·끝, 가장 자주 벗어난 지표, 최대 z, 그 구간 지표 최댓값."""
    out: list[dict] = []
    cur: dict | None = None
    for row, p in zip(rows, preds):
        if cur is not None and row["ts"] - cur["end"] > STEP:  # 사이에 기록이 없으면 이어진 것인지 알 수 없다
            out.append(cur)
            cur = None
        if p["is_anomaly"]:
            if cur is None:
                cur = {"start": row["ts"], "end": row["ts"], "minutes": 0, "features": {}, "max_z": 0.0, "peak": {}}
            cur["end"] = row["ts"]
            cur["minutes"] += 1
            cur["features"][p["top_feature"]] = cur["features"].get(p["top_feature"], 0) + 1
            cur["max_z"] = max(cur["max_z"], p["top_z"])
            for k in ("error_ratio", "p95_seconds", "mem_ratio"):
                v = row.get(k)
                if v is not None:
                    cur["peak"][k] = max(cur["peak"].get(k, v), v)
        elif cur is not None:
            out.append(cur)
            cur = None
    if cur is not None:
        out.append(cur)
    return [
        {
            "start": kst(s["start"]),
            "end": kst(s["end"]),
            "minutes": s["minutes"],
            "main_signal": max(s["features"], key=s["features"].get),
            "max_z": round(s["max_z"], 1),
            "peak": {k: round(v, 4) for k, v in s["peak"].items()},
        }
        for s in out
    ]


def fill_missing_requests(rps: dict[int, float | None], end: int) -> int:
    """마지막 값 뒤로 끊긴 분을 요청 0 으로 채운다. 채운 분 수를 돌려준다.

    요청 지표가 사라지면 sum(rate()) 는 0 이 아니라 빈 결과다. 그대로 두면 값이 있던 마지막 분(정상)을 "지금" 이라고 답한다.
    모니터(monitor_once)와 같은 기준이다.
    """
    gone = range(max(rps) + STEP, end + STEP, STEP) if rps else ()
    if len(gone) < 2:  # 막 끝난 1분은 아직 덜 모였을 수 있다
        return 0
    rps.update((ts, 0.0) for ts in gone)
    return len(gone)
