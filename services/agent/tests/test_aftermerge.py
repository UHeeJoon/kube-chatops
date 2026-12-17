import json

from app import aftermerge as am


def test_pr_outcome():
    assert am.pr_outcome({"state": "closed", "merged": True, "merge_commit_sha": "abc"}) == ("merged", "abc")
    assert am.pr_outcome({"state": "closed", "merged": False}) == ("closed", None)
    assert am.pr_outcome({"state": "open"}) == ("open", None)
    assert am.pr_outcome(None) == ("open", None)


def test_app_state():
    app = {"status": {"sync": {"status": "Synced", "revision": "r1"}, "health": {"status": "Healthy"}, "operationState": {"phase": "Succeeded"}}}
    assert am.app_revisions(app) == ["r1"]
    assert am.app_settled(app)[0]
    multi = {"status": {"sync": {"status": "Synced", "revisions": ["a", "b"]}, "health": {"status": "Progressing"}}}
    assert am.app_revisions(multi) == ["a", "b"]
    assert not am.app_settled(multi)[0]
    running = {"status": {"sync": {"status": "Synced"}, "health": {"status": "Healthy"}, "operationState": {"phase": "Running"}}}
    assert not am.app_settled(running)[0]
    assert am.contains({"status": "ahead"}) and am.contains({"status": "identical"}) and not am.contains({"status": "behind"})


def test_verify_query_and_window():
    dw = {"query": "x", "op": "<", "threshold": 0.8, "window": "30m"}
    assert am.verify_query(dw) == "max_over_time((x)[30m:1m])"
    assert am.verify_query({**dw, "op": ">=", "window": "2h"}) == "min_over_time((x)[60m:1m])"
    assert am.window_minutes("bad") == 15


def test_lookback_counts_ranges_inside_the_query():
    # 창의 첫 지점이 반영 전을 보지 않게, 질의 안의 범위만큼 더 기다린다
    assert am.lookback_minutes("sum(increase(kube_pod_container_status_restarts_total[10m]))") == 10
    assert am.lookback_minutes("rate(a[90s]) / rate(b[5m])") == 5
    assert am.lookback_minutes("max_over_time(x[1h:1m])") == 60
    assert am.lookback_minutes("up") == 0
    assert am.lookback_minutes("increase(x[2d])") == am.MAX_WINDOW_MIN


def test_judge():
    dw = {"query": "x", "op": "<", "threshold": 0.8, "window": "30m"}
    ok = json.dumps({"type": "vector", "series": [{"labels": {}, "value": 0.5}, {"labels": {}, "value": "0.7"}]})
    assert am.judge(f"<tool_output>\n{ok}\n</tool_output>", dw)[0] == "ok"
    bad = json.dumps({"type": "vector", "series": [{"labels": {}, "value": 0.5}, {"labels": {}, "value": 0.9}]})
    st, line = am.judge(bad, dw)
    assert st == "bad" and "0.9" in line
    assert am.judge(json.dumps({"type": "vector", "series": []}), dw)[0] == "none"
    assert am.judge("Prometheus 오류", dw)[0] == "none"
    assert am.judge(json.dumps({"type": "scalar", "value": "3"}), {**dw, "op": ">", "threshold": 1})[0] == "ok"
