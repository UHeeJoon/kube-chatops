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
    assert b["ready"] and b["train_days"] == 13 and b["holdout_days"] == 6 and b["usual"][0] == "/usr/local/bin/uvicorn" and b["paths"] == ["/usr/bin/id", "/usr/local/bin/uvicorn"]


def test_new_binary_in_holdout_is_not_ready():
    # 주 단위 작업: 학습 기간에 없던 backup 이 시험 기간에 처음 보인다 → 아직 덜 모임
    rows = [ex(d) for d in range(10, 29)] + [ex(27, "/usr/bin/backup")]
    b = ready(rows)
    assert not b["ready"] and "backup 1번" in b["reason"] and b["novel"] == ["/usr/bin/backup"]
    # 같은 기록에 대 보면 걸리지 않는다: 나누지 않으면 이런 경우를 놓친다
    assert ready(rows, holdout_days=0)["holdout_days"] == 0


def test_short_history_and_just_deployed():
    assert "자료 부족" in ready([ex(d) for d in range(20, 29)])["reason"]
    rows = [ex(d) for d in range(5, 29)] + [ex(28, image="app:v2", hm="01:00:00")]
    assert ready(rows)["reason"].startswith("배포 직후")


def test_attack_rows_are_not_usual():
    rows = [ex(d) for d in range(10, 29)] + [ex(15, "/usr/bin/curl")]
    b = readiness(rows, attack=lambda e: e.binary.endswith("curl"), workloads=[KEY], now=NOW)[KEY]
    assert "/usr/bin/curl" not in b["usual"] and "/usr/bin/curl" not in b["paths"]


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


def allow_rows(app="app.kubernetes.io/name=web"):
    rows = [ex(d) for d in range(10, 29)] + [ex(d, "/usr/bin/id") for d in (12, 25)]
    return [Event(**{**e.__dict__, "app": app}) for e in rows]


def test_selector_and_pid1_are_kept_apart():
    rows = allow_rows() + [Event(**{**ex(20, "/docker-entrypoint.sh").__dict__, "cpid": 1, "app": "app.kubernetes.io/name=web"})]
    b = ready(rows)
    assert b["selector"] == "app.kubernetes.io/name=web" and "/docker-entrypoint.sh" not in b["paths"]  # PID 1 은 정책이 늘 허용
    assert ready(allow_rows("") + [Event(**{**ex(20).__dict__, "app": "app=x"}), Event(**{**ex(21).__dict__, "app": "app=y"})])["selector"] == ""


def test_exec_allow_proposed_only_for_ready_labeled_workloads():
    out = analyze(allow_rows(), now=NOW)
    p = [x for x in out["proposals"] if x["template"] == "exec-allow"]
    assert len(p) == 1 and p[0]["values"] == ["demo/web", "app.kubernetes.io/name=web", "/usr/bin/id", "/usr/local/bin/uvicorn"]
    assert p[0]["simulation"]["normal_hits"] == 0 and p[0]["baseline"] == {"train_days": 13, "holdout_days": 6, "paths": 2}
    # 라벨이 없으면 고를 수 없어 제안하지 않는다
    out = analyze(allow_rows(""), now=NOW)
    assert not [x for x in out["proposals"] if x["template"] == "exec-allow"]
    assert any(s["template"] == "exec-allow" and "라벨" in s["reason"] for s in out["not_proposed"])
    # 이미 정한 워크로드는 목록이 바뀌어도 다시 내지 않는다
    from policylearn.analyze import Decided
    out = analyze(allow_rows(), now=NOW, decided=Decided(allow_workloads=frozenset({"demo/web"})))
    assert not [x for x in out["proposals"] if x["template"] == "exec-allow"]


def test_allow_values_are_checked():
    from policylearn import risk
    ok = ["demo/web", "app=web", "/usr/bin/id", "/usr/local/bin/uvicorn"]
    assert risk.validate("exec-allow", ok) is None
    assert risk.validate("exec-allow", ok[:2]) is not None  # 경로 없음
    assert risk.validate("exec-allow", ["demo/web", "team=web", "/usr/bin/id"]) is not None  # 고르는 라벨이 아님
    assert risk.validate("exec-allow", ["demo/web", "app=web", "/usr/../bin/sh"]) is not None
    assert risk.validate("exec-allow", ["demo/web", "app=web", "/usr/local/bin/uvicorn", "/usr/bin/id"]) is not None  # 정렬 안 됨
    assert risk.validate("exec-allow", ["demo/web", "app=web", *[f"/opt/b{i:03d}" for i in range(65)]]) is not None
