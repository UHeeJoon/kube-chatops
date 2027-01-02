"""mcp-anomaly — demo 서비스의 최근 지표를 이상 탐지 모델(KServe)에 넣어 이상 구간을 알려 주는 MCP 서버.

도구: detect_anomalies
흐름: Prometheus 에서 1분 단위 특성 4개를 읽음 → KServe 예측 서버(V1) 호출 → 이상 구간으로 묶어 요약.
모델은 demo 서비스로만 학습했으므로 대상은 demo 하나다.

모니터: 1분마다 마지막 1분을 모델로 판정해 메트릭으로 내보낸다 (anomaly_model_*). Grafana 대시보드에서
모델이 지금 무엇을 이상으로 보는지, 어느 특성이 몇 z 벗어났는지, 실제 장애 주입과 맞는지를 본다.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx2
from mcp.server.mcpserver import MCPServer
from prometheus_client import Counter, Gauge

from mcp_common import ToolInputError, instrumented, serve, to_json

from .features import FEATURE_QUERIES
from .pods import DISPLAY, POD_QUERIES, pod_findings, pod_rows

PROM_URL = os.environ.get("PROMETHEUS_URL", "http://kube-prometheus-kube-prome-prometheus.monitoring.svc:9090")
MODEL_URL = os.environ.get(
    "MODEL_URL", "http://demo-anomaly-predictor.mlops.svc.cluster.local/v1/models/demo-anomaly:predict"
)
MAX_MINUTES = int(os.environ.get("MCP_MAX_RANGE_MINUTES", "360"))
STEP = 60
MONITOR_INTERVAL = int(os.environ.get("MONITOR_INTERVAL_SECONDS", "60"))  # 0 이면 모니터를 끈다
log = logging.getLogger("mcp-anomaly")
logging.getLogger("httpx2").setLevel(logging.WARNING)  # 모니터가 1분에 5번 부른다. 요청마다 로그를 남기지 않는다

prom = httpx2.AsyncClient(base_url=PROM_URL, timeout=20.0)
model = httpx2.AsyncClient(timeout=20.0)

server = MCPServer(
    name="mcp-anomaly",
    instructions=(
        "demo 서비스 이상 탐지 모델 호출. 최근 지표(요청 수, 오류율, p95 지연, 메모리 사용률)를 학습된 모델로 점수 매겨 "
        "이상 구간과 가장 크게 벗어난 지표를 알려 준다. 장애 조사 초반에 '언제부터 무엇이 이상했나' 를 확인할 때 쓴다."
    ),
)


def _num(v: str) -> float | None:
    f = float(v)
    return None if math.isnan(f) or math.isinf(f) else f


def _range_params(query: str, start: float, end: float) -> dict:
    return {"query": query, "start": start, "end": end, "step": STEP, "timeout": "20s"}


def _parse_range(body: dict) -> dict[int, float | None]:
    if body.get("status") != "success":
        raise ToolInputError(f"Prometheus 오류: {body.get('errorType')}: {body.get('error')}")
    result = body["data"]["result"]
    return {int(ts): _num(v) for ts, v in result[0]["values"]} if result else {}


async def _range(query: str, start: float, end: float) -> dict[int, float | None]:
    resp = await prom.get("/api/v1/query_range", params=_range_params(query, start, end))
    return _parse_range(resp.json())


def _parse_by_pod(body: dict) -> dict[str, float | None]:
    if body.get("status") != "success":
        raise ToolInputError(f"Prometheus 오류: {body.get('errorType')}: {body.get('error')}")
    return {r["metric"].get("pod", ""): _num(r["value"][1]) for r in body["data"]["result"]}


async def _pods_now(at: int) -> dict | None:
    """마지막 분의 파드별 값을 모델로 채점한다. 실패해도 도구 전체를 실패시키지 않는다 (서비스 합계 판정이 본래의 답이다)."""
    try:
        found = await asyncio.gather(*(prom.get("/api/v1/query", params={"query": q, "time": at, "timeout": "20s"}) for q in POD_QUERIES.values()))
        series = {name: _parse_by_pod(resp.json()) for name, resp in zip(POD_QUERIES, found)}
        rows = pod_rows(series)
        if len(rows) < 2:
            return None
        resp = await model.post(MODEL_URL, json={"instances": [r for _, r in rows]})
        if resp.status_code != 200:
            return None
        return pod_findings(rows, resp.json()["predictions"])
    except Exception as e:  # noqa: BLE001
        log.warning("pod scoring failed: %s: %s", type(e).__name__, e)
        return None


KST = timezone(timedelta(hours=9))


def _kst(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=KST).strftime("%m-%d %H:%M")


def segments(rows: list[dict], preds: list[dict]) -> list[dict]:
    """연속된 이상 분을 구간으로 묶는다. 구간마다 시작·끝, 가장 자주 벗어난 지표, 최대 z, 그 구간 지표 최댓값."""
    out: list[dict] = []
    cur: dict | None = None
    for row, p in zip(rows, preds):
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
            "start": _kst(s["start"]),
            "end": _kst(s["end"]),
            "minutes": s["minutes"],
            "main_signal": max(s["features"], key=s["features"].get),
            "max_z": round(s["max_z"], 1),
            "peak": {k: round(v, 4) for k, v in s["peak"].items()},
        }
        for s in out
    ]


@server.tool()
@instrumented
async def detect_anomalies(minutes: int = 60) -> str:
    """demo 서비스의 최근 `minutes` 분(5~360)을 이상 탐지 모델로 검사한다.

    돌려주는 것: 이상으로 판정된 분 수, 이상 구간 목록(시작·끝 KST, 주된 지표, 최대 z-score, 구간 최댓값),
    지금(마지막 분) 상태, 모델 버전, pods(지금 파드별로 따로 채점했을 때 이상인 파드. 일부 파드만 이상이면 그 파드의 문제다). main_signal 은 error_ratio(오류율), p95_log_ms(지연), mem_ratio(메모리), rps(요청 수) 중 하나.
    z-score 는 평소(학습 기간) 대비 몇 표준편차 벗어났는지다. 4 이상이면 이상으로 본다.
    """
    if not 5 <= minutes <= MAX_MINUTES:
        raise ToolInputError(f"minutes 는 5~{MAX_MINUTES} 사이여야 합니다")
    end = int(time.time()) // STEP * STEP
    start = end - minutes * STEP
    series = dict(zip(FEATURE_QUERIES, await asyncio.gather(*(_range(q, start, end) for q in FEATURE_QUERIES.values()))))
    stamps = sorted(series["rps"])
    if not stamps:
        return to_json({"status": "no_data", "message": "최근 demo 요청 지표가 없다 (수집 중단 또는 트래픽 없음)"})
    rows = [{"ts": ts, **{name: series[name].get(ts) for name in FEATURE_QUERIES}} for ts in stamps]
    resp = await model.post(MODEL_URL, json={"instances": [{k: r[k] for k in FEATURE_QUERIES} for r in rows]})
    if resp.status_code != 200:
        raise ToolInputError(f"모델 서버 오류 {resp.status_code}: {resp.text[:300]}")
    body = resp.json()
    preds = body["predictions"]
    segs = segments(rows, preds)
    last, last_p = rows[-1], preds[-1]
    pods = await _pods_now(stamps[-1])
    return to_json(
        {
            **({"pods": pods} if pods else {}),
            "window": f"{_kst(stamps[0])} ~ {_kst(stamps[-1])} (KST, 1분 단위 {len(rows)}개)",
            "anomalous_minutes": sum(1 for p in preds if p["is_anomaly"]),
            "segments": segs[-10:],
            "now": {
                "is_anomaly": last_p["is_anomaly"],
                "main_signal": last_p["top_feature"],
                "z": last_p["top_z"],
                "values": {k: (round(last[k], 4) if last[k] is not None else None) for k in FEATURE_QUERIES},
            },
            "model_version": body.get("model_version"),
        }
    )


# ---- 모니터: 마지막 1분 판정을 메트릭으로 ----

M_ANOMALY = Gauge("anomaly_model_is_anomaly", "마지막 1분 이상 판정 (1=이상)", ["rule"])  # rule: hybrid | iforest | zscore
M_SCORE = Gauge("anomaly_model_score", "마지막 1분 IsolationForest 이상 점수 (클수록 이상)")
M_Z = Gauge("anomaly_model_feature_z", "마지막 1분 특성별 z-score (평소 대비 표준편차, 부호 있음)", ["feature"])
M_POD_Z = Gauge("anomaly_model_pod_z", "따로 채점했을 때 이상인 파드의 가장 크게 벗어난 특성 z (이상인 파드만)", ["pod", "feature"])
# 알림 제목에 쓰는 실제 값 (사람이 읽는 단위). kind=this 는 그 파드, others 는 다른 파드들의 중앙값. name·unit 은 특성마다 고정이라 시계열이 늘지 않는다.
M_POD_VALUE = Gauge("anomaly_model_pod_value", "이상인 파드의 가장 크게 벗어난 값과 다른 파드 값 (사람이 읽는 단위)", ["pod", "feature", "kind", "name", "unit"])
M_RPS_RATIO = Gauge("anomaly_model_rps_vs_prev_cycle", "마지막 1분 요청 수 / 한 주기(1시간) 전 같은 시점의 요청 수")
M_INFO = Gauge("anomaly_model_info", "지금 서빙 중인 모델 (값은 항상 1)", ["model_version"])
M_RUNS = Counter("anomaly_monitor_runs_total", "모니터 판정 횟수", ["status"])
M_LAST = Gauge("anomaly_monitor_last_success_timestamp_seconds", "마지막 판정 성공 시각")


def _monitor_pods(prom_sync: httpx2.Client, model_sync: httpx2.Client, at: int) -> None:
    """파드별 판정을 메트릭으로. 서비스 합계 판정(hybrid)과 따로 둔다: rule="pod" 는 어느 파드든 하나라도 이상이면 1."""
    try:
        series = {
            name: _parse_by_pod(prom_sync.get("/api/v1/query", params={"query": q, "time": at, "timeout": "20s"}).json())
            for name, q in POD_QUERIES.items()
        }
        rows = pod_rows(series)
        found = None
        if len(rows) >= 2:
            resp = model_sync.post(MODEL_URL, json={"instances": [r for _, r in rows]})
            resp.raise_for_status()
            found = pod_findings(rows, resp.json()["predictions"])
        M_POD_Z.clear()  # 사라진 파드의 값이 남지 않게
        # "이 파드만 이상" 을 뜻하는 지표다. 모든 파드가 이상이면 서비스 전체 문제이므로 내지 않는다 (합계 판정이 맡는다)
        some = found["anomalous"] if found and len(found["anomalous"]) < found["checked"] else []
        M_POD_VALUE.clear()
        for f in some:
            M_POD_Z.labels(f["pod"], f["main_signal"]).set(f["z"])
            name, unit, scale = DISPLAY.get(f.get("raw", ""), (f["main_signal"], "", 1.0))
            for kind in ("value", "others"):
                if f.get(kind) is not None:
                    M_POD_VALUE.labels(f["pod"], f["main_signal"], "this" if kind == "value" else "others", name, unit).set(round(f[kind] * scale, 2))
        M_ANOMALY.labels("pod").set(int(bool(some)))
    except Exception as e:  # noqa: BLE001 — 파드별 판정 실패가 서비스 판정을 막으면 안 된다
        # 실패하면 마지막 값을 지운다. 남겨 두면 "이 파드만 이상" 이 판정 없이 계속 울린다
        M_POD_Z.clear()
        M_POD_VALUE.clear()
        _forget(M_ANOMALY, "pod")
        M_RUNS.labels("pod_error").inc()
        log.warning("pod monitor failed: %s: %s", type(e).__name__, e)


def _forget(gauge: Gauge, *labels: str) -> None:
    try:
        gauge.remove(*labels)
    except KeyError:
        pass


# 판정이 이만큼 연속으로 실패하면 마지막 판정값을 지운다. 한 번의 실패(일시적 조회 오류)로 지우면 알림의 for 가 초기화된다.
STALE_AFTER_FAILURES = 3


def clear_verdict() -> None:
    """마지막 판정을 지운다. 판정이 멈췄는데 값이 1 로 남아 있으면 그 값을 보는 알림이 근거 없이 계속 울린다.

    지운 뒤에는 "탐지가 멈췄다" 는 알림(AnomalyMonitorStale)만 남는다: 그것이 지금 아는 전부다.
    """
    M_ANOMALY.clear()
    M_Z.clear()
    M_POD_Z.clear()
    M_POD_VALUE.clear()
    M_SCORE.set(float("nan"))
    M_RPS_RATIO.set(float("nan"))


def monitor_once(prom_sync: httpx2.Client, model_sync: httpx2.Client) -> dict:
    # 막 끝난 1분은 rate 가 덜 찼을 수 있어 1분 전까지만 본다. 앞의 몇 분은 빈 값 대비용
    end = int(time.time()) // STEP * STEP - STEP
    start = end - 4 * STEP
    series = {
        name: _parse_range(prom_sync.get("/api/v1/query_range", params=_range_params(q, start, end)).json())
        for name, q in FEATURE_QUERIES.items()
    }
    # 요청 지표가 없으면(파드가 모두 사라짐, 수집 대상에서 빠짐) sum(rate()) 는 0 이 아니라 빈 결과를 낸다.
    # 그대로 두면 마지막으로 값이 있던 분(최대 4분 전, 정상)을 "지금" 으로 판정하다가 그 뒤에는 "탐지 멈춤" 만 뜬다.
    # 조회는 성공했는데 가장 최근 분의 값이 없으면 요청 0 으로 채점한다: 그것이 요청 급감이다.
    if end not in series["rps"]:
        series["rps"][end] = 0.0
    # 마지막 1분만이 아니라 앞의 몇 분도 함께 보낸다. 모델 v7 은 IsolationForest 단독 판정을
    # "바로 앞 1분도 이상일 때만" 인정해서, 한 줄만 보내면 그 판정이 확정되지 않는다 (다른 버전은 영향 없음). 판정은 마지막 줄 것을 쓴다.
    stamps = sorted(series["rps"])
    rows = [{name: series[name].get(ts) for name in FEATURE_QUERIES} for ts in stamps]
    resp = model_sync.post(MODEL_URL, json={"instances": rows})
    resp.raise_for_status()
    body = resp.json()
    p = body["predictions"][-1]
    M_ANOMALY.labels("hybrid").set(int(p["is_anomaly"]))
    M_ANOMALY.labels("iforest").set(int(p["iforest_anomaly"]))
    M_ANOMALY.labels("zscore").set(int(p["zscore_anomaly"]))
    if "traffic_drop" in p:  # v6 부터: 요청 급감 규칙
        M_ANOMALY.labels("traffic_drop").set(int(p["traffic_drop"]))
    if "mem_high" in p:  # v17 부터: 메모리가 한도의 85% 이상 (메모리 수준은 z 로 판정하지 않는다)
        M_ANOMALY.labels("mem_high").set(int(p["mem_high"]))
    if p.get("rps_vs_prev_cycle") is not None:  # v10 부터: 한 주기(1시간) 전 같은 시점 대비 요청 수
        M_RPS_RATIO.set(p["rps_vs_prev_cycle"])
    M_SCORE.set(p["score"])
    for k, v in p.items():  # 예전 모델(v1)은 z_<특성> 이 없다
        if k.startswith("z_") and v is not None:
            M_Z.labels(k.removeprefix("z_")).set(v)
    _monitor_pods(prom_sync, model_sync, end)
    version = body.get("model_version") or "unknown"
    M_INFO.clear()
    M_INFO.labels(version).set(1)
    return p


def _monitor_loop() -> None:
    prom_sync = httpx2.Client(base_url=PROM_URL, timeout=20.0)
    model_sync = httpx2.Client(timeout=20.0)
    failures = 0
    while True:
        try:
            monitor_once(prom_sync, model_sync)
            M_RUNS.labels("ok").inc()
            M_LAST.set(time.time())
            failures = 0
        except Exception as e:  # noqa: BLE001 — 모니터 실패가 MCP 도구를 멈추면 안 된다
            M_RUNS.labels("error").inc()
            failures += 1
            if failures == STALE_AFTER_FAILURES:
                clear_verdict()
            log.warning("monitor failed: %s: %s", type(e).__name__, e)
        time.sleep(MONITOR_INTERVAL)


if __name__ == "__main__":
    if MONITOR_INTERVAL > 0:
        threading.Thread(target=_monitor_loop, name="monitor", daemon=True).start()
    serve(server, "mcp-anomaly")
