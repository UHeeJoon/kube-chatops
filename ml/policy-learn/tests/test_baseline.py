import json
from datetime import datetime, timezone

from policylearn.analyze import analyze
from policylearn.baseline import image_changes, readiness
from policylearn.events import Event, parse_line

from test_analyze import AUDIT, line

NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
KEY = ("demo", "web")


def ex(d, binary="/usr/local/bin/uvicorn", image="app:v1", hm="10:00:00", workload="web"):
    t = f"2026-12-{d:02d}T{hm}.000000000Z"
    return Event(time=t, kind="exec", namespace="demo", workload=workload, pod=f"{workload}-1", binary=binary, args="", parent="/bin/sh",
                 exec_id=f"{workload}:{t}:{binary}", parent_exec_id="p", guard="audit", image=image)


def ready(events, **kw):
    return readiness(events, attack=lambda e: False, workloads=[KEY], now=NOW, **kw)[KEY]


def test_image_is_parsed():
    raw = line("exec", "2026-12-01T10:00:00.000000000Z", "web-1", "/usr/bin/id", labels=AUDIT)
    doc = json.loads(raw)
    doc["process_exec"]["process"]["pod"]["container"] = {"image": {"name": "ghcr.io/x/app@sha256:abc"}, "pid": 1}
    assert parse_line(json.dumps(doc)).image == "ghcr.io/x/app@sha256:abc"


def test_first_image_is_not_a_change():
    rows = [ex(1), ex(2), ex(10, image="app:v2"), ex(11), ex(12, image="app:v3")]
    assert image_changes(rows)[KEY] == datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    assert image_changes([ex(1), ex(2)]) == {}


def test_ready_when_recent_week_has_nothing_new():
    rows = [ex(d) for d in range(10, 29)] + [ex(d, "/usr/bin/id") for d in (12, 25)]
    b = ready(rows)
    assert b["ready"] and b["train_days"] == 13 and b["holdout_days"] == 6 and b["usual"][0] == "uvicorn"


def test_new_binary_in_holdout_is_not_ready():
    # 주 단위 작업: 학습 기간에 없던 backup 이 시험 기간에 처음 보인다 → 아직 덜 모임
    rows = [ex(d) for d in range(10, 29)] + [ex(27, "/usr/bin/backup")]
    b = ready(rows)
    assert not b["ready"] and "backup 1번" in b["reason"] and b["novel"] == ["backup"]
    # 같은 기록에 대 보면 걸리지 않는다: 나누지 않으면 이런 경우를 놓친다
    assert ready(rows, holdout_days=0)["holdout_days"] == 0


def test_short_history_and_just_deployed():
    assert "자료 부족" in ready([ex(d) for d in range(20, 29)])["reason"]
    rows = [ex(d) for d in range(5, 29)] + [ex(28, image="app:v2", hm="01:00:00")]
    assert ready(rows)["reason"].startswith("배포 직후")


def test_attack_rows_are_not_usual():
    rows = [ex(d) for d in range(10, 29)] + [ex(15, "/usr/bin/curl")]
    b = readiness(rows, attack=lambda e: e.binary.endswith("curl"), workloads=[KEY], now=NOW)[KEY]
    assert "curl" not in b["usual"]


def test_label_enforce_waits_after_deploy():
    rows = [line("exec", f"2026-12-{d:02d}T10:00:00.000000000Z", "web-1", "/usr/local/bin/uvicorn", workload="web", labels=AUDIT) for d in range(20, 29)]
    docs = [json.loads(r) for r in rows]
    for i, doc in enumerate(docs):
        doc["process_exec"]["process"]["pod"]["container"] = {"image": {"name": "app:v2" if i == len(docs) - 1 else "app:v1"}}
    events = [parse_line(json.dumps(d)) for d in docs]
    out = analyze(events, now=NOW)
    assert out["proposals"] == []
    assert any(s["reason"].startswith("배포 직후") for s in out["not_proposed"])
    assert out["stats"]["baseline_workloads"] == 1 and out["baselines"][0]["workload"] == "demo/web"
