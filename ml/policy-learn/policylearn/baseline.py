"""워크로드마다 평소 실행 목록이 허용 목록의 근거가 될 만큼 모였나.

허용 목록은 "평소에 본 적 없다" 가 근거라, 본 기간이 짧거나 막 배포된 워크로드에서는 근거가 되지 못한다.

- 기간을 나눈다. 시험 기간(마지막 HOLDOUT_DAYS 일) 앞의 기록으로 평소 실행 목록을 만들고, 시험 기간의 기록에 대 본다.
  같은 기록으로 만들고 같은 기록에 대 보면 "정상 실행 0건" 이 저절로 나오므로 검사가 되지 않는다.
- 시험 기간에 처음 보는 실행이 있으면 아직 평소가 다 모이지 않은 것이다. 주 단위 작업이나 새 버전이 새 프로그램을 쓰면 여기서 걸린다.
  그 실행이 학습 기간으로 넘어가 다시 HOLDOUT_DAYS 동안 새 것이 없으면 그때 준비됐다고 본다.
- 이미지가 바뀐 뒤 SETTLE_DAYS 동안은 판단하지 않는다 (배포 직후). 새 버전의 평소가 아직 기록에 없다.

공격 구간과 일부러 공격받는 워크로드(security-test)의 실행은 평소에 넣지 않는다 (호출하는 쪽이 attack 으로 넘긴다).
목록은 실행 파일의 전체 경로다. 이름만 맞추면 /tmp/uvicorn 처럼 이름만 같은 파일이 통과한다.
컨테이너 시작 프로세스(PID 1)의 실행은 빼고 본다. 정책도 PID 1 은 늘 허용한다.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from .events import Event

HOLDOUT_DAYS = 7  # 시험 기간
MIN_TRAIN_DAYS = 7  # 학습 기간에 기록이 있어야 하는 날 수 (주 단위 작업을 한 번은 보도록)
SETTLE_DAYS = 3  # 이미지가 바뀐 뒤 판단하지 않는 날 수
MAX_LISTED = 30  # 보고에 적는 실행 파일 수
MAX_PATHS = 64  # 허용 목록에 넣는 경로 수 (이보다 많으면 목록이 너무 넓어 근거가 약하다)


def image_changes(events: Iterable[Event]) -> dict[tuple[str, str], datetime]:
    """워크로드마다 마지막으로 새 이미지가 처음 보인 시각. 처음 본 이미지는 바뀐 것으로 치지 않는다."""
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    changed: dict[tuple[str, str], datetime] = {}
    for e in sorted(events, key=lambda e: e.time):
        if not e.image:
            continue
        key = (e.namespace, e.workload)
        if e.image not in seen[key]:
            if seen[key]:
                changed[key] = e.at
            seen[key].add(e.image)
    return changed


def readiness(events: Iterable[Event], *, attack: Callable[[Event], bool], workloads: Iterable[tuple[str, str]], now: datetime,
              holdout_days: int = HOLDOUT_DAYS, min_train_days: int = MIN_TRAIN_DAYS, settle_days: int = SETTLE_DAYS) -> dict[tuple[str, str], dict[str, Any]]:
    """워크로드마다 {ready, reason, train_days, holdout_days, usual, paths, usual_count, novel, image_changed_at, selector}.
    paths 는 학습·시험 기간 모두의 평소 실행 경로 (허용 목록에 넣는 것), selector 는 워크로드 라벨 하나 (여럿이거나 없으면 "")."""
    events = list(events)
    wanted = set(workloads)
    split = now - timedelta(days=holdout_days)
    changed = image_changes(e for e in events if (e.namespace, e.workload) in wanted)
    train: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
    train_days: dict[tuple[str, str], set[str]] = defaultdict(set)
    test_days: dict[tuple[str, str], set[str]] = defaultdict(set)
    novel: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
    tested: list[Event] = []
    apps: dict[tuple[str, str], set[str]] = defaultdict(set)
    for e in events:
        key = (e.namespace, e.workload)
        if key not in wanted:
            continue
        if e.app and not e.quarantined:
            apps[key].add(e.app)
        if e.kind != "exec" or attack(e) or e.cpid == 1 or not e.binary.startswith("/"):
            continue
        if e.at < split:
            train[key][e.binary] += 1
            train_days[key].add(e.day)
        elif e.at <= now:
            test_days[key].add(e.day)
            tested.append(e)
    for e in tested:
        key = (e.namespace, e.workload)
        if e.binary not in train[key]:
            novel[key][e.binary] += 1

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key in sorted(wanted):
        at = changed.get(key)
        n_train, n_test = len(train_days[key]), len(test_days[key])
        fresh = sorted(novel[key].items(), key=lambda kv: (-kv[1], kv[0]))
        if at is not None and now - at < timedelta(days=settle_days):
            ready, reason = False, f"배포 직후: 이미지가 {at:%m-%d %H:%M} 에 바뀌었다 ({settle_days}일 동안 판단하지 않음)"
        elif n_train < min_train_days:
            ready, reason = False, f"자료 부족: 학습 기간에 {n_train}일 봄 (최소 {min_train_days}일)"
        elif n_test == 0:
            ready, reason = False, f"시험 기간(최근 {holdout_days}일)에 실행 기록이 없다"
        elif fresh:
            names = ", ".join(f"{n} {c}번" for n, c in fresh[:5])
            ready, reason = False, f"최근 {holdout_days}일에 처음 보는 실행이 있다: {names}"
        else:
            ready, reason = True, f"학습 {n_train}일로 만든 목록이 최근 {n_test}일의 실행을 모두 덮는다"
        usual = sorted(train[key], key=lambda n: (-train[key][n], n))
        paths = sorted(set(train[key]) | {e.binary for e in tested if (e.namespace, e.workload) == key})
        out[key] = {"workload": f"{key[0]}/{key[1]}", "ready": ready, "reason": reason, "train_days": n_train, "holdout_days": n_test,
                    "usual": usual[:MAX_LISTED], "usual_count": len(usual), "paths": paths, "novel": [n for n, _ in fresh[:MAX_LISTED]],
                    "image_changed_at": at.isoformat()[:19] + "Z" if at else "", "selector": next(iter(apps[key])) if len(apps[key]) == 1 else ""}
    return out
