"""Python chat-gateway 의 출력을 고정 사례로 뜬다 → Rust 가 같은 입력에 같은 JSON 을 내는지 시험한다 (tests/golden.rs).

사용: cd services/chat-gateway && python golden.py <prometheusrules.json>
  prometheusrules.json = kubectl get prometheusrules -A -o json (알림 규칙의 라벨·어노테이션 모양을 빌린다. 주소는 예시로 바꾼다)
출력: ../chat-gateway-rs/tests/golden/*.json, ../chat-gateway-rs/src/alerts/catalog.json (알림 카탈로그는 Rust 가 이 파일을 읽는다)

Python 을 지운 뒤에는 이 파일도 지우고, 사례를 바꿀 일이 생기면 JSON 을 직접 고친다.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import alerts, forward, kubescope, layout, repos
from app.alert_catalog import CATALOG, fill, value_of

OUT = Path(__file__).resolve().parent.parent / "chat-gateway-rs" / "tests" / "golden"
NOW = datetime(2026, 12, 12, 15, 20, 0, tzinfo=timezone.utc)
rnd = random.Random(20261213)


def group_id(group):  # main._group_id 와 같다 (main 은 Slack 설정이 있어야 import 된다)
    return hashlib.sha256(str(group.get("groupKey") or json.dumps(group.get("groupLabels") or {}, sort_keys=True)).encode()).hexdigest()[:24]


def call(fn, *args, **kw):
    """예외도 결과로 남긴다 (Rust 도 같은 입력에서 실패해야 한다)."""
    try:
        return {"ok": fn(*args, **kw)}
    except (ValueError, KeyError, TypeError) as e:
        return {"err": type(e).__name__}


# ---- 알림 ----

SAMPLE = {"namespace": "demo", "pod": "demo-app-7d9f8b6c5-x2k4p", "container": "app", "node": "worker-1", "instance": "192.0.2.11:9100",
          "job": "node-exporter", "deployment": "demo-app", "statefulset": "loki", "daemonset": "cilium", "job_name": "backup-29401",
          "cronjob": "backup", "horizontalpodautoscaler": "demo-app", "poddisruptionbudget": "demo-app", "persistentvolumeclaim": "data-loki-0",
          "persistentvolume": "pvc-1234", "service": "demo-app", "integration": "webhook", "name": "v1beta1.metrics.k8s.io",
          "resource": "requests.cpu", "reason": "ImagePullBackOff", "phase": "Failed", "mountpoint": "/var", "device": "/dev/sda1",
          "fstype": "ext4", "verb": "GET", "code": "500", "controller": "alertmanager", "cluster": "homelab", "queue": "default",
          "workload": "attack-lab-python", "session_pod": "attack-lab-python-7cdb877f66-dscz4", "level": "critical",
          "reasons": "base64 실행 | 셸 실행", "source_workload": "attack-lab-python", "policy": "webshell-block", "binary": "/bin/sh"}
VALUES = ["87.5%", "0.25", "3", "1.234", "12", "0.0004567", "99.99%", "100%", "2.5", "1024"]


def render_template(text: str, labels: dict[str, str], value: str) -> str:
    def rep(m: re.Match[str]) -> str:
        inner = m.group(1)
        lm = re.search(r"\$labels\.([A-Za-z_][A-Za-z0-9_]*)", inner)
        if lm:
            return labels.get(lm.group(1), SAMPLE.get(lm.group(1), "x"))
        if "$value" in inner:
            if "humanizePercentage" in inner:
                return value if value.endswith("%") else "87.5%"
            return value.rstrip("%")
        if "$externalLabels" in inner:
            return "homelab"
        return ""
    return re.sub(r"\{\{-?\s*(.*?)\s*-?\}\}", rep, text)


def alerts_from_rules(rules_file: str) -> list[dict]:
    items = json.loads(Path(rules_file).read_text())["items"]
    out = []
    for item in items:
        for g in item["spec"].get("groups", []):
            for r in g.get("rules", []):
                if not r.get("alert"):
                    continue
                used = set(re.findall(r"\$labels\.([A-Za-z_][A-Za-z0-9_]*)", json.dumps(r.get("annotations", {}))))
                labels = {"alertname": r["alert"], **{k: v for k, v in (r.get("labels") or {}).items() if "{{" not in v}}
                labels.setdefault("severity", rnd.choice(["warning", "critical", "info", ""]))
                for k in sorted(used):
                    labels[k] = SAMPLE.get(k, f"{k}-1")
                if rnd.random() < 0.6:
                    labels.setdefault("namespace", rnd.choice(["demo", "monitoring", "kube-system"]))
                value = rnd.choice(VALUES)
                # 규칙에 적힌 실제 주소는 예시 주소로 바꾼다 (모양만 빌린다)
                ann = {k: re.sub(r"https?://[^/\s\"|>]+", "https://runbook.example", render_template(v, labels, value))
                       for k, v in (r.get("annotations") or {}).items()}
                out.append({"labels": labels, "annotations": ann})
    return out


def iso(dt: datetime, frac: str = "") -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + frac + "Z"


def groups_for(base: list[dict]) -> list[dict]:
    groups = []
    for i, a in enumerate(base):
        start = NOW - timedelta(minutes=rnd.choice([0, 3, 59, 60, 61, 125, 60 * 24 + 5, 60 * 49]), seconds=rnd.randint(0, 59))
        status = "resolved" if i % 4 == 3 else "firing"
        n = 1 if i % 5 else rnd.choice([2, 3, 5])
        alist = []
        for j in range(n):
            lab = dict(a["labels"])
            for k in ("pod", "deployment", "node", "persistentvolumeclaim", "instance"):
                if k in lab and j:
                    lab[k] = f"{lab[k]}-{j}"
            end = start + timedelta(minutes=rnd.choice([5, 17, 90])) if status == "resolved" else None
            alist.append({"status": status if j or rnd.random() < 0.8 else "firing" if status == "firing" else "resolved",
                          "labels": lab, "annotations": dict(a["annotations"]),
                          "startsAt": iso(start + timedelta(seconds=j), rnd.choice(["", ".123Z"[:-1], ".123456789"])),
                          "endsAt": iso(end) if end else "0001-01-01T00:00:00Z", "fingerprint": f"{i:04x}{j:04x}abcd1234"})
        g = {"status": status, "groupKey": f'{{}}:{{alertname="{a["labels"]["alertname"]}"}}' if i % 7 else "",
             "groupLabels": {"alertname": a["labels"]["alertname"], "namespace": a["labels"].get("namespace", "")},
             "commonLabels": a["labels"], "commonAnnotations": a["annotations"], "alerts": alist}
        groups.append(g)
    # 모양이 특이한 묶음
    groups += [
        {"status": "firing", "alerts": []},
        {"status": "firing", "alerts": [], "commonLabels": {"alertname": "KubePodCrashLooping", "namespace": "demo", "pod": "p"},
         "commonAnnotations": {"description": "Pod demo/p (app) is in waiting state (reason: \"CrashLoopBackOff\")."}},
        {"status": "resolved", "alerts": [{"status": "resolved", "labels": {"alertname": "X"}, "annotations": {}, "startsAt": "bad", "endsAt": "0001-01-01T00:00:00Z"}]},
        {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "Custom", "severity": "critical", "namespace": "demo"},
                                         "annotations": {"title": "<b>*굵게*</b> & `코드` " + "가" * 250, "impact": "영향 " * 80,
                                                         "action": "할 일", "value": "지금: 18:17 | 비율: 3%\n이름이아주아주아주아주아주아주아주긴것: 1\n4\n5\n6",
                                                         "window": "15m", "runbook_url": "https://runbook.example/x y",
                                                         "description": "kubectl get pods -n demo 로 확인"},
                                         "startsAt": iso(NOW - timedelta(minutes=30)), "endsAt": "0001-01-01T00:00:00Z", "fingerprint": "f1"}]},
        {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "NodeFilesystemSpaceFillingUp", "namespace": "monitoring",
                                                                        "instance": "10.0.0.1:9100", "mountpoint": "/", "pod": "node-exporter-x"},
                                         "annotations": {"summary": "Filesystem is predicted to run out of space within the next 24 hours.",
                                                         "description": "Filesystem on /dev/sda1, mounted on /, at 10.0.0.1:9100 has only 12.34% available space left and is filling up."},
                                         "startsAt": iso(NOW - timedelta(hours=3)), "endsAt": "0001-01-01T00:00:00Z", "fingerprint": "f2"}]},
        {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "TargetDown", "job": "kubelet", "namespace": "kube-system"},
                                         "annotations": {"summary": "One or more targets are unreachable.", "description": "100% of the kubelet/kubelet targets in kube-system namespace are down."},
                                         "startsAt": iso(NOW - timedelta(minutes=10)), "endsAt": "0001-01-01T00:00:00Z", "fingerprint": "f3"}]},
        {"status": "resolved", "alerts": [{"status": "resolved", "labels": {"alertname": "DemoErrors", "namespace": "demo"},
                                           "annotations": {"title": "오류 늘어남", "window": "1h"}, "startsAt": iso(NOW - timedelta(minutes=70)),
                                           "endsAt": iso(NOW - timedelta(minutes=2)), "fingerprint": "f4"}]},
        {"status": "firing", "groupLabels": {"b": "한글", "a": "x\"y"}, "alerts": [
            {"status": "firing", "labels": {"alertname": "KubeQuotaAlmostFull", "namespace": "demo", "resource": "pods"},
             "annotations": {"description": "Namespace demo is using 91.4% of its pods quota."}, "startsAt": iso(NOW), "fingerprint": "f5"}]},
    ]
    return groups


def alert_cases(rules_file: str) -> list[dict]:
    base = alerts_from_rules(rules_file)
    cases = []
    for a in base:
        cases.append({"fn": "describe", "args": [a], "out": alerts.describe(a)})
    for g in groups_for(base):
        for kw in ({}, {"grafana_url": "https://grafana.example/", "kubescope_url": "https://scope.example"}):
            cases.append({"fn": "render", "args": [g, kw.get("grafana_url", ""), kw.get("kubescope_url", ""), NOW.isoformat()],
                          "out": alerts.render(g, now=NOW, **kw)})
        cases.append({"fn": "thread_note", "args": [g, NOW.isoformat()], "out": alerts.thread_note(g, now=NOW)})
        cases.append({"fn": "details", "args": [g], "out": alerts.details(g)})
        cases.append({"fn": "group_id", "args": [g], "out": group_id(g)})
    for v in ["", "3", "지금: 18:17", "a: b | c: d\ne：f", "18:17", " x  y ", "이름: 값 (비교) | 둘째: 2 | 셋째: 3 | 넷째: 4 | 다섯째: 5", "a" * 400]:
        cases.append({"fn": "value_fields", "args": [v], "out": [list(x) for x in alerts.value_fields(v)]})
    for v in ["", "  a\n\tb  ", "가" * 301, "x" * 300, None]:
        cases.append({"fn": "one_line", "args": [v, 300], "out": alerts.one_line(v)})
        cases.append({"fn": "one_line", "args": [v, 5], "out": alerts.one_line(v, 5)})
    for t in ["2026-12-12T15:00:00Z", "2026-12-31T23:59:59.999999999Z", "0001-01-01T00:00:00Z", "", "bad", "2026-01-02T03:04:05+09:00", None]:
        cases.append({"fn": "kst", "args": [t, True], "out": alerts.kst(t)})
        cases.append({"fn": "kst", "args": [t, False], "out": alerts.kst(t, with_date=False)})
    for name, e in CATALOG.items():
        cases.append({"fn": "fill", "args": [e.title, SAMPLE], "out": fill(e.title, SAMPLE)})
        cases.append({"fn": "fill", "args": [e.title, {}], "out": fill(e.title, {})})
    for t in ["{a} {b}", "{{x}} {a}", "{0}", "{a", "a}", "({a})", "x  ()  y"]:
        cases.append({"fn": "fill", "args": [t, {"a": "1"}], "out": fill(t, {"a": "1"})})
    for name, e in CATALOG.items():
        if e.value:
            for v in ["87.5%", "0.25", "3", "1.234", "12", "0.0004567", "99.99%", "100%", "2.5", "1024", "0.1%", "33.333", "0.00001234", "1.0", "0.99951"]:
                d = f"x {v} {v}% failed to send {v} is {v}"
                cases.append({"fn": "value_of", "args": [name, d], "out": value_of(e, d)})
                cases.append({"fn": "value_of", "args": [name, f"{v} y"], "out": value_of(e, f"{v} y")})
    return cases


# ---- Slack 글 모양, KubeScope ----

BLOCKS = [
    [{"type": "section", "text": {"type": "mrkdwn", "text": ":red_circle: *장애 · demo 파드*"}},
     {"type": "section", "text": {"type": "mrkdwn", "text": "*무슨 일:* <https://x.example/a|링크> 와 <@U0TEST> 와 <#C1|ch> *굵게*kk *끝*"}},
     {"type": "section", "fields": [{"type": "mrkdwn", "text": "*대상*\n`demo/p`"}, {"type": "mrkdwn", "text": "*시작*\n12월 12일 15:00\n둘째 줄"}]},
     {"type": "actions", "elements": [
         {"type": "button", "action_id": "sec_delete_pod", "value": "demo/p", "style": "danger", "text": {"type": "plain_text", "text": ":wastebasket: 지우기"},
          "confirm": {"title": {"type": "plain_text", "text": "확인"}, "text": {"type": "mrkdwn", "text": "`p` 를 *지웁니다*"}, "confirm": {"type": "plain_text", "text": "지우기"}}},
         {"type": "button", "action_id": "alert_kubescope", "url": "https://scope.example", "text": {"type": "plain_text", "text": "KubeScope"}},
         {"type": "button", "action_id": "act_restart", "value": "x" * 501, "text": {"type": "plain_text", "text": "재시작"}},
         {"type": "button", "action_id": "act_scale", "value": "p1", "style": "primary", "text": {"type": "plain_text", "text": "늘리기"}},
         {"type": "button", "action_id": "Bad-Id", "value": "v", "text": {"type": "plain_text", "text": "x"}}]},
     {"type": "context", "elements": [{"type": "mrkdwn", "text": "`DemoX` · :lock: 격리 · :unknown_emoji: &lt;a&gt; &amp;"}]}],
    [{"type": "section", "text": {"type": "mrkdwn", "text": "아이콘 없음"}}, {"type": "context", "elements": [{"type": "mrkdwn", "text": "꼬리"}]}],
    [{"type": "section", "text": {"type": "mrkdwn", "text": ":large_green_circle: 해소"}}],
    [{"type": "section", "text": {"type": "mrkdwn", "text": "  :white_circle: 앞 빈칸"}}, {"type": "divider"}],
    [{"type": "header", "text": {"type": "plain_text", "text": ":red_circle: 머리"}}, {"type": "section", "text": {"type": "mrkdwn", "text": "x"}}],
    [{"type": "section", "text": {"type": "mrkdwn", "text": "*a*b *c* d*e* *f*\n*g\nh* <https://kube-chatops.io/runtime-guard|kube-chatops.io/runtime-guard> <http://a.example>"}},
     {"type": "image", "image_url": "https://x", "alt_text": "y"}],
    [],
    [{"type": "actions", "elements": [{"type": "button", "action_id": f"act_x{'' if i == 0 else '_' + 'a' * i}", "value": str(i),
                                       "text": {"type": "plain_text", "text": f"b{i}"}} for i in range(7)]}],
]
TEXTS = ["", "plain", "<https://a.example|a> <https://a.example|b> " + " ".join(f"<https://l{i}.example|{i}>" for i in range(12)),
         ":hourglass_flowing_sand: *진행* <@kubescope:00000000-0000-0000-0000-000000000001> 승인", "a\n\n\n\nb", "*x*", "**", "a*b*c", "*한글*다음",
         "<mailto:a@b|메일>", "&lt;&amp;gt;", ":+1: :smile: :Upper:", "*a* *b*", "* a *", "(*a*)", "_*a*_", "<https://x.example|>"]


def slack_cases() -> list[dict]:
    cases = []
    for b in BLOCKS + [None]:
        cases.append({"fn": "to_slack", "args": [b], "out": list(layout.to_slack(b))})
        blocks, att = layout.to_slack(b)
        msg = {"blocks": blocks, "attachments": att} if b is not None else None
        cases.append({"fn": "from_slack", "args": [msg], "out": layout.from_slack(msg)})
        cases.append({"fn": "body_text", "args": ["대체 글", b], "out": kubescope.body_text("대체 글", b)})
        cases.append({"fn": "actions", "args": [b], "out": kubescope.actions(b)})
    cases.append({"fn": "from_slack", "args": [{"blocks": [], "attachments": [{"color": "#fff"}]}], "out": layout.from_slack({"blocks": [], "attachments": [{"color": "#fff"}]})})
    for t in TEXTS:
        cases.append({"fn": "plain", "args": [t], "out": list(kubescope.plain(t))})
    known = {"00000000-0000-0000-0000-000000000001": "홍길동"}
    for t in TEXTS:
        cases.append({"fn": "names", "args": [t, known], "out": kubescope.names(t, known)})
    cases.append({"fn": "rename", "args": [BLOCKS[0] + [{"x": ["<@kubescope:00000000-0000-0000-0000-000000000002>", 1, None]}], known],
                  "out": kubescope.rename(BLOCKS[0] + [{"x": ["<@kubescope:00000000-0000-0000-0000-000000000002>", 1, None]}], known)})
    metas = [None, {}, {"title": "제목"}, {"title": ":red_circle: *제목*", "kind": "bot", "thread": "t1", "severity": "critical",
                                            "labels": {"alertname": "X", "bad-key": "y", "namespace": "demo", "long": "v" * 400}},
             {"title": "a", "kind": "answer"}, {"title": "a", "kind": "other"}, {"title": "t" * 301}, {"title": "a", "labels": {"n": 1}},
             {"title": "a", "labels": {f"l{i}": str(i) for i in range(50)}}, {"title": "a", "thread": "x" * 101}, {"title": 5},
             {"title": "a", "severity": None}, {"title": "a", "run": {"result": "ok"}}]
    for m in metas:
        for key, where in (("", None), ("1797088670.952739", {"channel": "C1", "ts": "1.2", "thread": "1.0", "text": "t", "blocks": []})):
            for b in (BLOCKS[0], None):
                try:
                    meta = kubescope.Meta.model_validate(m) if m is not None else None
                except ValueError:
                    meta = "invalid"
                out = "invalid" if meta in (None, "invalid") else kubescope.payload(meta, "대체", b, key=key, where=where)
                cases.append({"fn": "payload", "args": [m, "대체", b, key, where], "out": out})
    for b in (BLOCKS[0], BLOCKS[5], None):
        cases.append({"fn": "update", "args": ["1.2", "대체", b, kubescope.origin("C1", "1.2", "", "대체", b)],
                      "out": kubescope.update("1.2", "대체", b, kubescope.origin("C1", "1.2", "", "대체", b))})
        cases.append({"fn": "answer", "args": [7, "ks-7-0000000000ab", "대체", b, None], "out": kubescope.answer(7, "ks-7-0000000000ab", "대체", b)})
    cases.append({"fn": "answer", "args": [7, "k", "", None, {"result": "ok"}], "out": kubescope.answer(7, "k", "", None, {"result": "ok"})})
    cases.append({"fn": "answer", "args": [7, "k", " 첫 줄\r\n둘째", None, None], "out": kubescope.answer(7, "k", " 첫 줄\r\n둘째", None)})
    runs = [None, {}, {"run": "x"}, {"run": {}},
            {"run": {"result": "ok", "seconds": "12.5", "cost_usd": 0.1234, "llm_calls": 3.9, "tool_calls": "x", "model": "m" * 100,
                     "stopped_by": "done", "denied": ["a", 1, None], "tools": [{"tool": "k8s__get", "args": {"ns": "demo"}, "status": "ok", "ms": 12},
                                                                                 "bad", {"tool": None, "args": "x", "ms": "nan"}]}},
            {"run": {"seconds": 1e12, "cost_usd": True, "llm_calls": -2.5, "tools": [{"tool": "t", "args": {"q": "가" * 400}, "ms": 1} for _ in range(60)]}},
            {"run": {"tools": [{"tool": "t", "args": {"q": "x" * 1000}} for _ in range(40)]}}]
    for r in runs:
        cases.append({"fn": "run_of", "args": [r], "out": kubescope.run_of(r)})
    for k in ["ks-12-0000000000ab", "ks-1234567890123456789-0000000000ab", "ks-1-0000000000AB", "ks--0000000000ab", "x", "ks-007-0000000000ab"]:
        cases.append({"fn": "key_thread", "args": [k], "out": call(kubescope.key_thread, k)})
    for obj in [{"a": 1.5, "b": [1, 2.0, "가\n\"", None, True], "c": {"x": 1e-05, "y": 1e16, "z": 123456789.125}}, "\x7f\x00é😀", 0.1]:
        cases.append({"fn": "py_len", "args": [obj], "out": len(json.dumps(obj, ensure_ascii=False))})
        cases.append({"fn": "py_dumps_sorted_ascii", "args": [obj], "out": json.dumps(obj, sort_keys=True)})
    return cases


# ---- 저장소 연결, 넘기기 ----

CONN_RAW = {
    "policy": {"repo": "acme/platform", "file": "policies/learned.yaml", "pull_request": True},
    "workloads": {"repo": "acme/deploy", "paths": ["*/*/*.yaml"], "deny": ["aiops/*", ".github/*"], "direct_commit": True, "pull_request": True},
    "model": {"repo": "acme/deploy", "file": "mlops/serve/isvc.yaml", "direct_commit": True},
    "learned": {"repo": "acme/homelab", "branch": "trunk", "file": "tetragon/learned-{name}.yaml", "pull_request": True, "branch_prefix": "fix/"},
    "glob": {"repo": "acme/g", "paths": ["a/?.txt", "b/[ab]*.md", "c/[!x]y", "d/**/*.json", "e/file[.yaml"], "pull_request": True},
}


def repo_cases() -> list[dict]:
    cases = []
    bad = [{"Bad": {"repo": "a/b", "paths": ["x"]}}, {"a": {"repo": "a/b", "paths": ["x"], "extra": 1, "zz": 2}}, {"a": {"repo": "nope", "paths": ["x"]}},
           {"a": {"repo": "a/b"}}, {"a": {"repo": "a/b", "paths": ["/abs"]}}, {"a": {"repo": "a/b", "paths": ["x/../y"]}},
           {"a": {"repo": "a/b", "paths": ["x"], "branch_prefix": "fix"}}, {"a": {"repo": "a/b", "file": "x/{name}/{name}.yaml"}},
           {"a": {"repo": "a/b", "file": "bad path"}}, {"a": "x"}, {"a": {"repo": "a/b", "paths": ["x"], "branch": "bad branch"}},
           {"a": {"repo": "a/b", "paths": ["x"], "direct_commit": "yes", "pull_request": 1}}, {"a": {"repo": "a/b", "paths": [""]}},
           {"a": {"repo": "a/b", "paths": ["x"], "deny": ["../y"]}}, {"a": {"repo": 5, "paths": ["x"]}}]
    for raw in [CONN_RAW] + bad:
        r = call(repos.parse, raw)
        cases.append({"fn": "parse", "args": [raw], "out": {"ok": {n: c.public() for n, c in r["ok"].items()}} if "ok" in r else {"err": "ValueError"}})
    conns = repos.parse(CONN_RAW)
    sha = "a" * 40
    put = {"message": "m", "content": "eA=="}
    calls = [
        ("GET", "git/ref/heads/main", {}, None), ("GET", "git/ref/heads/main", {"x": "1"}, None), ("GET", "git/ref/heads/trunk", {}, None),
        ("GET", "git/ref/heads/@default", {}, None),
        ("POST", "git/refs", {}, {"ref": "refs/heads/policy/abc123", "sha": sha}), ("POST", "git/refs", {}, {"ref": "refs/heads/fix/abc", "sha": sha}),
        ("POST", "git/refs", {}, {"ref": "refs/heads/policy/", "sha": sha}), ("POST", "git/refs", {}, {"ref": "refs/tags/policy/x", "sha": sha}),
        ("POST", "git/refs", {}, {"ref": "refs/heads/policy/x", "sha": "zz"}), ("POST", "git/refs", {}, {"ref": "refs/heads/policy/x", "sha": sha, "force": True}),
        ("POST", "git/refs", {}, {"ref": "refs/heads/policy/a..b", "sha": sha}), ("POST", "git/refs", {}, {"ref": 5, "sha": sha}),
        ("GET", "contents/policies/learned.yaml", {"ref": "main"}, None), ("GET", "contents/policies/learned.yaml", {}, None),
        ("GET", "contents/policies/learned.yaml", {"ref": sha[:12]}, None), ("GET", "contents/policies/learned.yaml", {"ref": "release"}, None),
        ("GET", "contents/policies/learned.yaml", {"ref": "policy/x"}, None), ("GET", "contents/policies/learned.yaml", {"ref": "@default"}, None),
        ("GET", "contents/@file", {}, None), ("GET", "contents/@file:abc-1", {}, None), ("GET", "contents/@file:Bad_Name", {}, None),
        ("GET", "contents/tetragon/learned-abc.yaml", {"ref": "trunk"}, None), ("GET", "contents/policies/other.yaml", {}, None),
        ("GET", "contents/../../other/repo", {}, None), ("GET", "contents/", {}, None), ("GET", "contents/a/./b", {}, None),
        ("PUT", "contents/policies/learned.yaml", {}, {**put, "branch": "policy/abc123"}), ("PUT", "contents/policies/learned.yaml", {}, put),
        ("PUT", "contents/policies/learned.yaml", {}, {**put, "branch": "main"}), ("PUT", "contents/policies/learned.yaml", {}, {**put, "branch": None}),
        ("PUT", "contents/policies/learned.yaml", {}, {**put, "branch": "policy/x", "committer": {"name": "x"}}),
        ("PUT", "contents/policies/learned.yaml", {}, {"message": "", "content": "x", "branch": "policy/x"}),
        ("PUT", "contents/policies/learned.yaml", {}, {"message": "m", "content": 5, "branch": "policy/x"}),
        ("PUT", "contents/policies/learned.yaml", {"q": "1"}, {**put, "branch": "policy/x"}),
        ("PUT", "contents/demo/demo-app/deployment.yaml", {}, put), ("PUT", "contents/aiops/n8n/deployment.yaml", {}, put),
        ("PUT", "contents/demo/demo-app/run.sh", {}, put), ("PUT", "contents/mlops/serve/isvc.yaml", {}, put),
        ("PUT", "contents/a/b.txt", {}, {**put, "branch": "policy/x"}), ("PUT", "contents/b/abc.md", {}, {**put, "branch": "policy/x"}),
        ("PUT", "contents/b/c.md", {}, {**put, "branch": "policy/x"}), ("PUT", "contents/c/xy", {}, {**put, "branch": "policy/x"}),
        ("PUT", "contents/c/zy", {}, {**put, "branch": "policy/x"}), ("PUT", "contents/d/x/y/z.json", {}, {**put, "branch": "policy/x"}),
        ("PUT", "contents/e/file[.yaml", {}, {**put, "branch": "policy/x"}),
        ("POST", "pulls", {}, {"title": "t", "head": "policy/abc123", "base": "main", "body": "b"}),
        ("POST", "pulls", {}, {"title": "t", "head": "policy/abc123", "base": "@default"}), ("POST", "pulls", {}, {"title": "t", "head": "policy/abc123", "base": "release"}),
        ("POST", "pulls", {}, {"title": "", "head": "policy/abc123", "base": "main"}), ("POST", "pulls", {}, {"title": "t", "head": "main", "base": "main"}),
        ("POST", "pulls", {}, {"title": "t", "head": "policy/x", "base": "main", "draft": True}),
        ("GET", "commits", {"sha": "main", "per_page": "2", "path": "demo/demo-app/deployment.yaml"}, None),
        ("GET", "commits", {"sha": "main", "path": "aiops/n8n/deployment.yaml"}, None), ("GET", "commits", {"sha": "main"}, None),
        ("GET", "commits", {"per_page": "11", "path": "policies/learned.yaml"}, None), ("GET", "commits", {"per_page": "x", "path": "policies/learned.yaml"}, None),
        ("GET", "commits", {"sha": "dev", "path": "policies/learned.yaml"}, None), ("GET", "commits", {"path": "policies/learned.yaml", "author": "x"}, None),
        ("GET", "", {}, None), ("GET", "actions/secrets", {}, None), ("POST", "merges", {}, {}), ("PUT", "pulls/1/merge", {}, {}),
        ("POST", "contents/policies/learned.yaml", {}, {}), ("DELETE", "contents/policies/learned.yaml", {}, {}),
    ]
    for name in conns:
        for method, rest, query, body in calls:
            r_rest, r_query, r_body = repos.resolve(conns[name], rest, dict(query), None if body is None else dict(body))
            cases.append({"fn": "resolve", "args": [name, rest, query, body], "out": [r_rest, r_query, r_body]})
            cases.append({"fn": "check", "args": [name, method, r_rest, r_query, r_body], "out": repos.check(conns[name], method, r_rest, r_query, r_body)})
    for a in ["mlops_link", "policy_link", "alert_x", "alert_", "act_restart", "sec_delete_pod", "Alert_x", ""]:
        cases.append({"fn": "is_link", "args": [a], "out": forward.is_link(a)})
    for t in [0, 0.5, 1, 3, 90, 100, 15.5]:
        cases.append({"fn": "delays", "args": [t], "out": forward.delays(t)})
    return cases


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    catalog = {k: {"title": e.title, "impact": e.impact, "action": e.action, "value": list(e.value) if e.value else None} for k, e in CATALOG.items()}
    (OUT.parent.parent / "src" / "alerts" / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=1) + "\n")
    for name, cases in (("alerts", alert_cases(sys.argv[1])), ("slack", slack_cases()), ("repos", repo_cases())):
        (OUT / f"{name}.json").write_text("[\n" + ",\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n]\n")
        print(name, len(cases))


if __name__ == "__main__":
    main()
