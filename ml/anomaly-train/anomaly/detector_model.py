"""demo 서비스 이상 탐지 모델 (MLflow pyfunc, models-from-code).

이 파일은 모델과 함께 MLflow 에 저장되고, 서빙(KServe)에서도 이 파일 그대로 불려 온다.
특성 계산을 모델 안에 두어 학습과 서빙이 항상 같은 계산을 쓴다.

입력: 1분 단위 행. 열은 RAW_COLUMNS (Prometheus 에서 읽은 값 그대로).
출력: 행마다 이상 점수(클수록 이상), 이상 여부, 가장 크게 벗어난 특성과 그 z-score, 특성별 z-score(z_<특성>, 부호 있음),
      요청 급감 여부(traffic_drop), 한 주기 전 대비 요청 수 비율(rps_vs_prev_cycle).

행은 시간 순서의 연속된 분으로 넣는다 (v7 은 IsolationForest 단독 판정에 이웃한 분을 본다).
"""

from __future__ import annotations

import joblib
import mlflow
import numpy as np
import pandas as pd
from mlflow.pyfunc import PythonModel

# rps_prev_cycle 은 특성이 아니라 급감 규칙의 기준값이다 (한 주기 전 같은 시점의 요청 수). 없거나 비면 그 규칙만 쉰다.
RAW_COLUMNS = ["rps", "error_ratio", "p95_seconds", "mem_ratio", "mem_growth", "rps_prev_cycle"]
_FEATURE_INPUTS = ["rps", "error_ratio", "p95_seconds", "mem_ratio", "mem_growth"]
FEATURES = ["rps", "error_ratio", "p95_log_ms", "mem_ratio", "mem_growth"]


def to_features(raw: pd.DataFrame) -> pd.DataFrame:
    """Prometheus 원값 → 모델 특성.

    빈 값의 뜻이 특성마다 다르다.
    - rps, error_ratio: 비면 '요청 없음', '5xx 없음' (5xx 시계열이 아예 없으면 나눗셈 결과가 빈다) → 0
    - p95, mem_ratio, mem_growth: 비면 '측정 못 함' (수집 중단, 재시작 직후) → 비워 두고, 점수 계산 때 평소 값(z=0)으로 본다.
      0 으로 채우면 '메모리 0%' 로 읽혀 수집이 끊긴 순간이 이상으로 잡힌다 (11-26 실제로 겪음).
    """
    num = {c: pd.to_numeric(raw[c], errors="coerce") for c in _FEATURE_INPUTS}
    return pd.DataFrame(
        {
            "rps": num["rps"].fillna(0.0).clip(lower=0),
            "error_ratio": num["error_ratio"].fillna(0.0).clip(0, 1),
            # 지연은 꼬리가 길어 로그로 줄인다 (10ms → 2.4, 800ms → 6.7)
            "p95_log_ms": np.log1p(num["p95_seconds"].clip(lower=0) * 1000),
            "mem_ratio": num["mem_ratio"].clip(lower=0),
            # 줄어드는 것(메모리 해제)은 이상이 아니다. 늘어나는 쪽만 본다
            "mem_growth": num["mem_growth"].clip(lower=0),
        },
        index=raw.index,
    )[FEATURES]


def standardize(scaler, x: pd.DataFrame) -> np.ndarray:
    """z-score. 측정 못 한 값(NaN)은 평소 값(z=0)으로 본다."""
    return np.nan_to_num(scaler.transform(x.to_numpy()), nan=0.0)


def confirm_with_neighbor(weak: np.ndarray, any_rule: np.ndarray, minute: np.ndarray | None) -> np.ndarray:
    """약한 판정(weak)은 바로 앞이나 뒤 1분도 이상(any_rule)일 때만 인정한다.

    minute(분 번호)를 주면 실제로 1분 차이인 행만 이웃으로 본다 (평가 데이터는 중간에 빠진 분이 있다).
    안 주면 행이 연속된 분이라고 본다 (서빙). 마지막 행은 뒤가 없으므로 앞 1분만 본다 = 실시간에서는 1분 늦게 확정된다.
    """
    if len(weak) < 2:
        return np.zeros(len(weak), dtype=bool)
    adjacent = np.ones(len(weak) - 1, dtype=bool) if minute is None else (np.diff(np.asarray(minute, dtype=float)) == 1)
    prev = np.r_[False, any_rule[:-1] & adjacent]
    nxt = np.r_[any_rule[1:] & adjacent, False]
    return weak & (prev | nxt)


def score_frame(bundle: dict, raw: pd.DataFrame, minute: np.ndarray | None = None) -> pd.DataFrame:
    """bundle(scaler, forest, threshold, z_limit, rps_low) 로 점수를 낸다. 학습 평가와 서빙이 같이 쓴다."""
    # 모델마다 학습한 특성 수가 다르다 (v5 까지 4개, v6 부터 mem_growth 포함 5개). 새 코드로 이전 챔피언을
    # 평가할 때(evaluate 단계의 비교) 그 모델이 아는 특성만 넣는다. 특성은 뒤에만 덧붙이므로 앞에서부터 자르면 맞다.
    names = bundle.get("features") or FEATURES[: bundle["scaler"].n_features_in_]
    feats = to_features(raw)
    z = standardize(bundle["scaler"], feats[names])
    abs_z = np.abs(z)
    # 수준(level) 특성 중 판정에서 빼는 것 (v17~, 키 없으면 전부 판정). mem_ratio 는 평소에 거의 움직이지 않아 표준편차가
    # 하한(1%p)에 붙는다. 그래서 재시작 뒤 자리 잡는 수준이 14.7% → 20.1% 로만 바뀌어도 z = 6 이 되어 매 분 이상이 됐다
    # (12-10 재부팅: 24시간 중 279분 오탐, 재학습해도 새 수준이 학습 데이터의 2% 뿐이라 그대로). 메모리는 누수(증가 속도,
    # mem_growth)와 한도에 가까움(mem_high) 으로 본다. 판정에서 뺀 특성도 z 는 그대로 내보낸다 (대시보드·설명용).
    excluded = set(bundle.get("z_exclude") or [])
    judged = np.array([n not in excluded for n in names])
    judged_z = abs_z[:, judged] if judged.any() else abs_z
    judged_names = [n for n, j in zip(names, judged) if j] if judged.any() else list(names)
    # IsolationForest 도 판정하는 특성만 본다 (v17~ 은 그 특성들로만 학습). 뺀 특성의 수준 이동이 "드문 조합" 으로 잡히지 않게.
    # 어느 쪽으로 학습했는지는 forest 가 아는 특성 수로 고른다 (예전 모델은 전부).
    forest_in = z[:, judged] if getattr(bundle["forest"], "n_features_in_", None) == int(judged.sum()) and judged.sum() < len(names) else z
    score = -bundle["forest"].score_samples(forest_in)  # 낮을수록 이상 → 부호를 뒤집는다
    top = judged_z.argmax(axis=1)
    iforest = score >= bundle["threshold"]
    zscore = (judged_z >= bundle["z_limit"]).any(axis=1)
    # 메모리가 한도에 가까움 (v17~): 수준 자체는 한도 대비 고정 경계로 본다. 학습 데이터의 평소 값과 무관하다.
    mem_high_at = bundle.get("mem_high")
    mem_high = (feats["mem_ratio"].fillna(0.0).to_numpy() >= mem_high_at) if mem_high_at is not None and "mem_ratio" in feats else np.zeros(len(feats), dtype=bool)
    # 요청 급감: 요청 수는 평소에도 시간대에 따라 크게 오르내려(표준편차가 큼) z-score 의 아래 경계가 음수다.
    # 그래서 0 으로 떨어져도 z 로는 못 잡는다. 학습 기간의 낮은 쪽(1% 지점)의 절반 아래면 이상으로 본다.
    rps_low = bundle.get("rps_low")  # v5 이전 모델에는 없다
    rps = feats["rps"].to_numpy()
    drop = (rps < rps_low) if rps_low is not None else np.zeros(len(feats), dtype=bool)
    # 부분 급감 (v10~): 위 경계는 평소의 낮은 쪽보다도 낮아야 걸려, 요청이 절반으로 줄어도 못 잡는다 (11-28 시험: 4.8 → 1.7 rps 를 8분 동안 놓침).
    # 부하에 주기가 있으면(데모는 1시간) "최근 N분 중앙값 대비" 는 쓸 수 없다. 정상일 때도 0.41 까지 내려간다.
    # 한 주기 전 같은 시점과 비교하면 정상은 0.88 이상, 절반 급감은 0.5 로 갈린다. 기준값은 호출하는 쪽이 rps_prev_cycle 로 준다.
    ratio = np.full(len(feats), np.nan)
    drop_ratio = bundle.get("rps_drop_ratio")
    if drop_ratio is not None and "rps_prev_cycle" in raw:
        prev = pd.to_numeric(raw["rps_prev_cycle"], errors="coerce").to_numpy(dtype=float)
        ok = np.isfinite(prev) & (prev > (rps_low or 0.0))  # 기준 시점이 거의 0 이었으면(그때가 장애) 비교하지 않는다
        ratio[ok] = rps[ok] / prev[ok]
        drop = drop | (np.nan_to_num(ratio, nan=1.0) < drop_ratio)
    # IsolationForest 단독 판정은 근거가 약하다: 어느 특성도 크게 벗어나지 않았는데 조합이 드물다는 뜻이다.
    # 11-27 분석 (시간 순 분할 12회, 정상 5,538분): 오탐 102분이 전부 IsolationForest 단독이었고 최대 z 가 1.4 이하였다
    # (요청이 평소보다 조금 적은 시간대). 같은 방식으로 잡은 진짜 장애는 분할마다 1~2분뿐.
    # - v8~: 어느 특성이든 |z| >= iforest_min_z(2) 로 뒷받침될 때만 인정 → 오탐 0분, 재현율 -0.8%p.
    #   "조합도 드물고 한 특성도 꽤 벗어났다" 일 때만 쓴다 (z 한계 4 에 못 미치는 2~4 구간을 조기에 잡는 역할).
    # - v7: 이웃한 분도 이상일 때만 인정 (오탐이 절반만 줄어 v8 에서 위 방식으로 바꿈. v7 평가·서빙을 위해 남겨 둔다).
    # - v6 이전(키 없음): 전부 즉시.
    iforest_ok = iforest
    if bundle.get("iforest_min_z") is not None:
        iforest_ok = iforest_ok & (judged_z.max(axis=1) >= bundle["iforest_min_z"])
    if bundle.get("iforest_needs_neighbor"):
        iforest_ok = confirm_with_neighbor(iforest_ok, iforest | zscore | drop, minute)
    top_names = [judged_names[i] for i in top]
    top_names = ["rps" if d and not zz else n for n, d, zz in zip(top_names, drop, zscore)]
    top_names = ["mem_ratio" if h and not zz and not d else n for n, h, zz, d in zip(top_names, mem_high, zscore, drop)]
    return pd.DataFrame(
        {
            "score": score.round(4),
            # 혼합 규칙. IsolationForest 는 학습 기간에 한 번도 변하지 않은 특성(예: 장애 없던 기간의 오류율)으로는
            # 나무를 나누지 못해 그 특성의 급등을 못 본다. 그 빈틈을 특성별 z-score 가 메운다.
            "is_anomaly": iforest_ok | zscore | drop | mem_high,
            "iforest_anomaly": iforest,
            "zscore_anomaly": zscore,
            "traffic_drop": drop,
            "mem_high": mem_high,
            "top_feature": top_names,
            "top_z": judged_z.max(axis=1).round(2),
            "rps_vs_prev_cycle": ratio.round(2),
            # 특성별 z (부호: + 평소보다 큼, - 작음). 대시보드에서 "왜 이상인지" 를 보여 주는 데 쓴다
            **{f"z_{f}": z[:, i].round(2) for i, f in enumerate(names)},
        },
        index=raw.index,
    )


class Detector(PythonModel):
    def load_context(self, context):
        self.bundle = joblib.load(context.artifacts["detector"])

    def predict(self, context, model_input: pd.DataFrame, params=None) -> pd.DataFrame:
        return score_frame(self.bundle, model_input)


mlflow.models.set_model(Detector())
