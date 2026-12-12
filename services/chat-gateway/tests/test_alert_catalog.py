"""kube-prometheus-stack 기본 규칙 표: 빠짐없이, 지금 값은 원문 문장에서."""

from datetime import datetime, timezone
from pathlib import Path

from app import alerts
from app.alert_catalog import CATALOG, fill, value_of

NOW = datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc)


def test_every_slack_bound_default_rule_has_korean_slots():
    # 클러스터의 title 없는 warning·critical 규칙 (12-11, Prometheus /api/v1/rules). 차트를 올리면 이 목록도 다시 뽑는다.
    names = (Path(__file__).parent / "default_rule_names.txt").read_text().split()
    assert len(names) > 100
    assert [n for n in names if n not in CATALOG] == []
    for n, e in CATALOG.items():
        assert e.title and e.impact and e.action, n
        assert "판정" not in e.title and "z" not in e.title.split(), n


def test_value_comes_from_the_rendered_description():
    v = lambda n, d: value_of(CATALOG[n], d)
    assert v("NodeFilesystemAlmostOutOfSpace", "Filesystem on /dev/sda2, mounted on /, at 10.10.10.1:9100 has only 3.12% available space left.") \
        == "남은 공간 3.1% (기준 5%)"
    assert v("NodeMemoryHighUtilization", "Memory is filling up at x, has been above 90% for the last 15 minutes, is currently at 93.47%.") == "사용 93.5% (기준 90%)"
    assert v("KubePersistentVolumeFillingUp", "The PersistentVolume claimed by data in Namespace aiops is only 2.345% free.").startswith("남은 공간 2.3%")
    assert v("TargetDown", "33.33% of the waf/waf targets in demo namespace are down.") == "응답 없는 대상 33.3% (기준 10%)"
    assert v("KubeletServerCertificateExpiration", "Server certificate for Kubelet on node kube-worker expires in 5d 3h on cluster .") == "남은 기간 5d 3h"
    assert v("NodeMemoryHighUtilization", "no number here") == ""


def test_value_with_trailing_period_is_kept_as_text():
    # 정규식이 문장 끝 마침표까지 잡아도 float() 로 터지지 않고 그대로 쓴다 (알림 하나가 500 을 내면 안 된다)
    for name, e in CATALOG.items():
        if e.value:
            value_of(e, "x 2.5. 2.5.% failed to send 2.5. is 2.5.")


def test_title_labels_are_filled_and_empty_ones_tidied():
    assert fill("{mountpoint} 디스크 여유가 거의 없음", {"mountpoint": "/var"}) == "/var 디스크 여유가 거의 없음"
    assert fill("1시간 넘게 시작하지 못함 ({reason})", {}) == "1시간 넘게 시작하지 못함"


def test_node_alert_names_the_node_not_the_exporter_pod():
    g = {"status": "firing", "alerts": [{"status": "firing", "startsAt": "2026-12-11T02:30:00Z",
         "labels": {"alertname": "NodeFilesystemAlmostOutOfSpace", "severity": "warning", "namespace": "monitoring",
                    "pod": "kube-prometheus-prometheus-node-exporter-bfxdn", "instance": "10.10.10.1:9100", "mountpoint": "/"},
         "annotations": {"description": "Filesystem on /dev/sda2, mounted on /, at 10.10.10.1:9100 has only 3.12% available space left."}}]}
    head = alerts.render(g, now=NOW)["blocks"][0]["text"]["text"]
    assert "노드 10.10.10.1: / 디스크 여유가 거의 없음 · 남은 공간 3.1% (기준 5%)" in head, head
    assert "node-exporter" not in head and "(monitoring)" not in head
    g["alerts"][0]["labels"]["node"] = "kube-master"
    assert "노드 kube-master:" in alerts.render(g, now=NOW)["blocks"][0]["text"]["text"]


def test_catalog_impact_and_action_replace_the_family_sentence():
    g = {"status": "firing", "alerts": [{"status": "firing", "startsAt": "2026-12-11T02:30:00Z",
         "labels": {"alertname": "KubeJobFailed", "severity": "warning", "namespace": "aiops", "job_name": "pg-backup-1"},
         "annotations": {"description": "Job aiops/pg-backup-1 failed to complete."}}]}
    blocks = alerts.render(g, now=NOW)["blocks"]
    assert "Job aiops/pg-backup-1: 작업이 실패함" in blocks[0]["text"]["text"]
    assert "백업, 학습" in blocks[1]["text"]["text"] and "실패한 Job 을 지우면" in blocks[1]["text"]["text"]
    assert "아직 한국어 설명이 없는" not in blocks[-1]["elements"][0]["text"]
