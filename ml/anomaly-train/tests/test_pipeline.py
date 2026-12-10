"""학습 → 평가 → 등록 단계를 실제 MLflow(임시 파일 저장소)로 이어서 돌린다.

단계 함수는 MLflow·MinIO·Prometheus 를 부르기 때문에 단위 시험이 없었고, 그래서 정의하기 전의 변수를 쓰는 실수가
이미지로 만들어져 배포된 뒤에야(11-28) lint 에서 드러났다. 저장소와 Prometheus 만 가짜로 바꾸고 나머지는 그대로 실행한다.
"""

import json

import mlflow
import pytest
from mlflow.tracking import MlflowClient

from anomaly import data, steps
from test_detector import synthetic


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    # SQLite 저장소 (MLflow 3 은 파일 저장소를 받지 않는다). 학습 이미지는 mlflow-skinny 라 sqlalchemy·alembic 이 없으므로
    # 시험 환경에만 따로 설치한다 (.github/workflows/test.yml)
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path}/mlflow.db")
    mlflow.set_registry_uri(f"sqlite:///{tmp_path}/mlflow.db")
    frames: dict = {}
    monkeypatch.setattr(data, "put_frame", lambda df, key: frames.__setitem__(key, df.copy()) or key)
    monkeypatch.setattr(data, "get_frame", lambda key: frames[key].copy())
    monkeypatch.setattr(data, "bucket", lambda: "test")
    monkeypatch.setattr(steps, "OUTPUTS", tmp_path / "outputs")
    monkeypatch.setattr(steps, "replay", lambda new, champion: {})  # 최근 24시간 재채점은 Prometheus 가 필요하다
    monkeypatch.setattr(steps, "storage_uri", lambda model_id: f"s3://test/{model_id}")
    frames["data/dataset.parquet"] = synthetic()
    yield tmp_path
    mlflow.set_tracking_uri(None)
    mlflow.set_registry_uri(None)


def test_train_evaluate_register_run_end_to_end(pipeline):
    run_id = steps.train("data/dataset.parquet", "data", 0.7, 0.999, 4.0)
    tags = MlflowClient().get_run(run_id).data.tags
    # 평가용(앞쪽 70%)과 서빙용(정상 구간 전체) 모델이 따로 남는다
    assert tags["eval_model_id"] != tags["model_id"]
    assert MlflowClient().get_run(run_id).data.params["final_train_rows"] > MlflowClient().get_run(run_id).data.params["train_rows"]

    # champion 이 없을 때: 첫 모델로 통과
    assert steps.evaluate(run_id, "data/test.parquet", 0.6) is True
    result = json.loads((pipeline / "outputs" / "metrics").read_text())
    assert result["champion_f1"] is None and result["final_recall"] >= result["model"]["recall"] - steps.FINAL_RECALL_TOLERANCE
    assert result["eval_anomaly_minutes"] >= steps.MIN_EVAL_ANOMALY_MINUTES and result["lost_rules"] == []

    steps.register(run_id)
    client = MlflowClient()
    versions = client.search_model_versions(f"name = '{steps.MODEL_NAME}'")
    assert len(versions) == 1
    # 등록 단계가 재시도돼도 버전이 늘지 않는다
    steps.register(run_id)
    assert len(client.search_model_versions(f"name = '{steps.MODEL_NAME}'")) == 1

    # champion 이 있을 때: 같은 평가 데이터로 비교한다 (같은 모델이므로 통과)
    client.set_registered_model_alias(steps.MODEL_NAME, "champion", versions[0].version)
    assert steps.evaluate(run_id, "data/test.parquet", 0.6) is True
    assert json.loads((pipeline / "outputs" / "metrics").read_text())["champion_f1"] is not None


def test_evaluation_without_enough_anomalies_does_not_pass(pipeline):
    df = synthetic()
    df.loc[df["label"] == 1, ["label", "kind", "p95_seconds", "error_ratio"]] = [0, "", 0.0095, 0.0]
    df.loc[500:504, ["p95_seconds", "label", "kind"]] = [0.8, 1, "latency"]  # 장애 5분뿐
    data.put_frame(df, "data/few.parquet")
    run_id = steps.train("data/few.parquet", "few", 0.7, 0.999, 4.0)
    assert steps.evaluate(run_id, "few/test.parquet", 0.6) is False


def test_result_card_compares_both_models_on_the_same_data(pipeline):
    """결과 카드가 지금 모델과 새 모델을 같은 평가 데이터로 잰 숫자와, 기준별 통과 여부를 갖는다."""
    run_id = steps.train("data/dataset.parquet", "data", 0.7, 0.999, 4.0)
    steps.evaluate(run_id, "data/test.parquet", 0.6)
    steps.register(run_id)
    client = MlflowClient()
    client.set_registered_model_alias(steps.MODEL_NAME, "champion", client.search_model_versions(f"name = '{steps.MODEL_NAME}'")[0].version)
    steps.evaluate(run_id, "data/test.parquet", 0.6)
    card = mlflow.artifacts.load_dict(f"runs:/{run_id}/evaluation.json")["card"]
    assert card["champion"] is not None and card["champion_version"] == "1"
    # 같은 모델이므로 건별 판정이 같다
    assert card["fixed"] == [] and card["regressed"] == []
    assert card["new"]["episodes"] == card["champion"]["episodes"] > 0
    assert sum(t for _, t in card["new"]["by_kind"].values()) == card["new"]["episodes"]
    assert {c["key"] for c in card["checks"]} >= {"min_f1", "champion_f1", "false_alarms", "eval_minutes"}
    assert all(c["ok"] for c in card["checks"])
    assert card["eval_minutes_by_kind"] and all(v > 0 for v in card["eval_minutes_by_kind"].values())

    out = steps.summary(client.get_run(run_id).info.run_name)
    assert out["card"]["new"].get("episode_list") is None  # 건별 목록은 알림에 싣지 않는다
    assert out["champion"]["eval_minutes_by_kind"] == card["eval_minutes_by_kind"]


def test_episode_changes_finds_fixed_and_regressed():
    new = [{"kind": "memory", "start": "a", "minutes": 9, "detected": True, "late": 2.0},
           {"kind": "latency", "start": "b", "minutes": 5, "detected": False, "late": None},
           {"kind": "error", "start": "c", "minutes": 5, "detected": True, "late": 0.0}]
    old = [{"kind": "memory", "start": "a", "minutes": 9, "detected": False, "late": None},
           {"kind": "latency", "start": "b", "minutes": 5, "detected": True, "late": 1.0},
           {"kind": "error", "start": "c", "minutes": 5, "detected": True, "late": 0.0}]
    ch = steps.episode_changes(new, old)
    assert [e["kind"] for e in ch["fixed"]] == ["memory"] and ch["fixed"][0]["late"] == 2.0
    assert [e["kind"] for e in ch["regressed"]] == ["latency"] and ch["regressed"][0]["late"] == 1.0


def test_failed_check_says_which_limit():
    checks = steps.pass_checks({"f1": 0.9, "recall": 0.9}, {"f1": 0.8}, {"false_alarm_minutes": 6}, 100, 0.9, [], 0.6, 0.9, 4)
    bad = [c for c in checks if not c["ok"]]
    assert [c["key"] for c in bad] == ["false_alarms"] and bad[0]["value"] == "6분" and bad[0]["limit"] == "5분 이하"
