"""python -m policylearn <단계> [옵션]   (Argo Workflows 스텝에서 호출)"""

from __future__ import annotations

import argparse

from . import steps


def main() -> None:
    p = argparse.ArgumentParser(prog="policylearn")
    sub = p.add_subparsers(dest="step", required=True)
    r = sub.add_parser("run", help="Tetragon 기록 → 정책 제안 (MinIO 에 쌓고, MLflow 에 남기고, n8n 으로 보낸다)")
    r.add_argument("--days", type=float, default=7.0, help="Loki 에서 읽을 기간 (보존 7일)")
    r.add_argument("--history-days", type=int, default=28, help="MinIO 에 쌓아 둔 기록을 최근 며칠까지 쓸지 (0 이면 쓰지 않음)")
    r.add_argument("--dry-run", action="store_true", help="읽고 분석만. 저장·기록·알림 없이 결과를 출력한다")
    n = sub.add_parser("notify", help="실패했을 때만 n8n 으로 알린다 (Argo onExit)")
    n.add_argument("--status", required=True)
    n.add_argument("--failures", default="")
    sub.add_parser("judge", help="런타임 이상 판단 서비스 (1분마다 Tetragon 기록을 읽어 세션을 판단, :8080/metrics·/sessions)")
    a = p.parse_args()
    if a.step == "judge":
        from . import judge

        judge.main_from_env()
    elif a.step == "run":
        steps.run(a.days, a.history_days, a.dry_run)
    else:
        steps.notify_failure(a.status, a.failures)


if __name__ == "__main__":
    main()
