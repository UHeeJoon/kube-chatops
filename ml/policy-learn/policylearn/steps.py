"""파이프라인: 기록 읽기 → 날짜별로 쌓기 → 분석 → MLflow 기록 → n8n 으로 제안 보내기.

데이터가 작아(7일에 1만 건) 한 스텝에서 끝낸다. 무거운 라이브러리(boto3, mlflow)는 쓸 때만 불러와
분석 코드와 시험은 표준 라이브러리만으로 돈다.
"""

from __future__ import annotations

import gzip
import json
import os
import tempfile
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import analyze as an
from . import events as ev
from .events import Event

EXPERIMENT = os.environ.get("MLFLOW_EXPERIMENT", "tetragon-policy")
# 사람이 정한 것(무시, PR)을 적어 두는 곳: 등록 모델의 태그. n8n 이 MLflow REST 로 쓰고 여기서 읽는다.
#   decision.<제안 id> = <ignored | pr:번호>|<틀>|<값,값>
DECISIONS_MODEL = os.environ.get("DECISIONS_MODEL", "tetragon-policy")
OUTPUTS = Path(os.environ.get("OUTPUTS_DIR", "/tmp/outputs"))
PREFIX = "policy-learn/events"
QUARANTINES_KEY = "policy-learn/quarantines.jsonl.gz"  # 감사 기록에서 읽은 격리 (Loki 보존 7일보다 오래 쓰려고 쌓는다)


def emit(name: str, value: Any) -> None:
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    (OUTPUTS / name).write_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


# ── 날짜별 저장 (Loki 보존이 7일이라 더 긴 기준선을 위해 MinIO 에 쌓는다) ──


def _s3():
    import boto3

    return boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"], region_name=os.environ.get("AWS_REGION", "us-east-1"))


def pack(rows: list[Event]) -> bytes:
    return gzip.compress("\n".join(json.dumps(e.to_dict(), ensure_ascii=False) for e in rows).encode())


def unpack(blob: bytes) -> list[Event]:
    out = []
    for line in gzip.decompress(blob).decode().splitlines():
        if line.strip():
            d = json.loads(line)
            d.pop("labels_known", None)
            out.append(Event(**d))
    return out


def merge(old: list[Event], new: list[Event]) -> list[Event]:
    """쌓아 둔 것과 방금 읽은 것을 합친다. 같은 날은 방금 읽은 것이 더 많을 때만 바꾼다 (보존 기간 끝의 반쪽 날이 온전한 날을 덮지 않게)."""
    by_day: dict[str, list[Event]] = defaultdict(list)
    for e in old:
        by_day[e.day].append(e)
    fresh: dict[str, list[Event]] = defaultdict(list)
    for e in new:
        fresh[e.day].append(e)
    for day, rows in fresh.items():
        if len(rows) >= len(by_day.get(day, ())):
            by_day[day] = rows
    return sorted((e for rows in by_day.values() for e in rows), key=lambda e: e.time)


def load_history(days: int) -> list[Event]:
    s3, bucket = _s3(), os.environ.get("S3_BUCKET", "mlops")
    first = (ev.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
    out: list[Event] = []
    token: dict[str, str] = {}
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=f"{PREFIX}/", **token)
        for obj in page.get("Contents", []):
            day = obj["Key"].rsplit("/", 1)[-1].removesuffix(".jsonl.gz")
            if day >= first:
                out += unpack(s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read())
        if not page.get("IsTruncated"):
            return out
        token = {"ContinuationToken": page["NextContinuationToken"]}


def save_days(rows: list[Event], only: set[str]) -> None:
    s3, bucket = _s3(), os.environ.get("S3_BUCKET", "mlops")
    by_day: dict[str, list[Event]] = defaultdict(list)
    for e in rows:
        if e.day in only:
            by_day[e.day].append(e)
    for day, items in by_day.items():
        s3.put_object(Bucket=bucket, Key=f"{PREFIX}/{day}.jsonl.gz", Body=pack(items))


def merge_quarantines(old: list[ev.Quarantine], new: list[ev.Quarantine]) -> list[ev.Quarantine]:
    """쌓아 둔 격리와 방금 읽은 격리. 파드마다 처음 한 건."""
    first: dict[tuple[str, str], ev.Quarantine] = {}
    for q in sorted([*old, *new], key=lambda q: q.at):
        first.setdefault((q.namespace, q.pod), q)
    return sorted(first.values(), key=lambda q: q.at)


def load_quarantines(days: int) -> list[ev.Quarantine]:
    s3, bucket = _s3(), os.environ.get("S3_BUCKET", "mlops")
    try:
        blob = s3.get_object(Bucket=bucket, Key=QUARANTINES_KEY)["Body"].read()
    except s3.exceptions.NoSuchKey:
        return []
    first = ev.utcnow() - timedelta(days=days)
    rows = [ev.Quarantine(**json.loads(line)) for line in gzip.decompress(blob).decode().splitlines() if line.strip()]
    return [q for q in rows if q.at >= first]


def save_quarantines(rows: list[ev.Quarantine]) -> None:
    s3, bucket = _s3(), os.environ.get("S3_BUCKET", "mlops")
    body = gzip.compress("\n".join(json.dumps(q.to_dict(), ensure_ascii=False) for q in rows).encode())
    s3.put_object(Bucket=bucket, Key=QUARANTINES_KEY, Body=body)


# ── 사람이 이미 정한 것 ──


def decided_from_tags(tags: dict[str, str]) -> an.Decided:
    """태그 decision.<제안 id> = <ignored|pr:번호>|<틀>|<값,값> (n8n WF-06 이 쓴다) → 다시 제안하지 않을 것."""
    ids: set[str] = set()
    execs: set[str] = set()
    paths: set[str] = set()
    allow: set[str] = set()
    for key, value in tags.items():
        if not key.startswith("decision."):
            continue
        ids.add(key.removeprefix("decision."))
        _, _, rest = str(value).partition("|")
        template, _, values = rest.partition("|")
        items = {v for v in values.split(",") if v}
        if template == "exec-deny":
            execs |= items
        elif template == "path-delete-deny":
            paths |= items
        elif template == "exec-allow":  # 값은 워크로드 하나만 적는다 (경로 목록은 values.<id> 태그에)
            allow |= {v for v in values.split(",")[:1] if v}
    return an.Decided(ids=frozenset(ids), exec_values=frozenset(execs), path_values=frozenset(paths), allow_workloads=frozenset(allow))


def save_values(proposals: list[dict[str, Any]]) -> None:
    """버튼에 다 담지 못하는 값(exec-allow 의 경로 목록)을 MLflow 등록 모델 태그 values.<제안 id> 에 둔다. n8n 이 승인할 때 읽고 다시 검사한다."""
    from mlflow import MlflowClient

    client = MlflowClient()
    for p in proposals:
        if p["template"] == "exec-allow":
            client.set_registered_model_tag(DECISIONS_MODEL, f"values.{p['id']}", json.dumps({"t": p["template"], "v": p["values"]}, separators=(",", ":")))


def load_decided() -> an.Decided:
    from mlflow import MlflowClient
    from mlflow.exceptions import MlflowException

    client = MlflowClient()
    try:
        tags = client.get_registered_model(DECISIONS_MODEL).tags or {}
    except MlflowException:
        client.create_registered_model(DECISIONS_MODEL, description="Tetragon 정책 제안에 대한 결정 (태그). 모델 버전은 없다.")
        tags = {}
    return decided_from_tags(tags)


# ── 실행 ──


def run(days: float, history_days: int, dry_run: bool = False) -> dict[str, Any]:
    end = ev.utcnow()
    loki = os.environ.get("LOKI_URL", "http://loki.monitoring.svc:3100")
    fresh = ev.parse_lines(ev.fetch_lines(loki, end - timedelta(days=days), end))
    # 격리 (자동, 사람이 누른 버튼): chat-gateway 감사 기록. 사람이 격리한 세션이 공격 사례가 된다
    quarantines = ev.parse_quarantines(ev.fetch_lines(loki, end - timedelta(days=days), end, query=os.environ.get("AUDIT_SELECTOR", ev.AUDIT_SELECTOR)))
    rows, decided = fresh, an.Decided()
    if not dry_run:
        rows = merge(load_history(history_days), fresh) if history_days > 0 else fresh
        save_days(rows, {e.day for e in fresh})
        if history_days > 0:
            quarantines = merge_quarantines(load_quarantines(history_days), quarantines)
        save_quarantines(quarantines)
        decided = load_decided()
    result = an.analyze(rows, quarantines=quarantines, decided=decided, now=end)
    result["window"] = {"loki_days": days, "history_days": history_days, "first": rows[0].time[:19] + "Z" if rows else None, "last": rows[-1].time[:19] + "Z" if rows else None}
    if dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return result
    result["run_id"], experiment_id = log_run(result)
    try:
        save_values(result["proposals"])
    except Exception as e:  # noqa: BLE001 - 태그를 못 남기면 승인 때 n8n 이 "값을 찾지 못함" 으로 멈춘다 (잘못된 PR 은 나가지 않는다)
        print(f"제안 값 태그를 남기지 못함: {e}")
    # 카드·PR 이 학습 기록으로 바로 잇도록 (MLflow UI 의 #/experiments/<실험>/runs/<run>)
    result["mlflow"] = {"experiment_id": experiment_id, "run_id": result["run_id"]}
    emit("proposals", str(len(result["proposals"])))
    emit("run_id", result["run_id"])
    print(json.dumps({k: result[k] for k in ("stats", "window", "run_id")}, ensure_ascii=False))
    for p in result["proposals"]:
        print(f"[제안] {p['id']} {p['template']} {p['values']} · {p['summary']}")
    for q in quarantines:
        print(f"[격리] {q.time[:19]}Z {q.namespace}/{q.pod} · {q.kind}")
    for b in result["baselines"]:
        print(f"[평소 목록] {b['workload']} {'준비됨' if b['ready'] else '아직'} · {b['reason']}")
    for s in result["not_proposed"]:
        print(f"[제안 안 함] {s['template']} {s['values']} · {s['reason']}")
    send(result | {"type": "policy_proposals", "status": "Succeeded"})
    return result


def log_run(result: dict[str, Any]) -> tuple[str, str]:
    """MLflow 에 남기고 (run id, 실험 id) 를 준다."""
    import mlflow

    experiment = mlflow.set_experiment(EXPERIMENT)
    with mlflow.start_run(run_name=os.environ.get("ARGO_WORKFLOW_NAME", "local")) as run:
        mlflow.log_params({"loki_days": result["window"]["loki_days"], "history_days": result["window"]["history_days"],
                           "window_minutes": int(an.WINDOW.total_seconds() // 60),
                           "quarantine_before_minutes": int(an.QUARANTINE_BEFORE.total_seconds() // 60), "min_days": an.MIN_DAYS, "propose_weight": 0.7})
        mlflow.log_metrics({**{k: float(v) for k, v in result["stats"].items()}, "proposals": float(len(result["proposals"])),
                            "not_proposed": float(len(result["not_proposed"])), "watch": float(len(result["watch"]))})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proposals.json"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=1))
            mlflow.log_artifact(str(path))
        return run.info.run_id, str(experiment.experiment_id)


def send(payload: dict[str, Any]) -> None:
    """n8n 으로 보낸다. 제안이 없으면 보내지 않는다 (실패 알림은 언제나). 알림 실패가 결과를 바꾸지 않게 오류는 적기만 한다."""
    import httpx

    if payload.get("status") == "Succeeded" and not payload.get("proposals"):
        print("제안 없음, 알림 생략")
        return
    url, token = os.environ.get("N8N_WEBHOOK_URL"), os.environ.get("N8N_WEBHOOK_TOKEN")
    if not url or not token:
        print("N8N_WEBHOOK_URL/TOKEN 없음, 알림 생략")
        return
    payload = payload | {"workflow": os.environ.get("ARGO_WORKFLOW_NAME", "local"), "slack": {"channel": os.environ.get("SLACK_CHANNEL") or None}}
    try:
        r = httpx.post(url, json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        print(f"n8n 응답 {r.status_code}" + (f": {r.text[:200]} (제안 카드가 가지 않았습니다)" if r.status_code >= 400 else ""))
    except httpx.HTTPError as e:
        print(f"n8n 알림 실패: {e}")


def notify_failure(status: str, failures: str) -> None:
    if status == "Succeeded":
        return
    send({"type": "policy_proposals", "status": status, "failures": failures[:1500], "proposals": []})
