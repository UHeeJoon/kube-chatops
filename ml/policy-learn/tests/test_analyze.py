import json

from policylearn import risk
from policylearn.analyze import Decided, analyze
from policylearn.events import parse_line, parse_lines, workload_of


def line(kind, t, pod, binary, args="", *, ns="demo", workload=None, wkind="Deployment", labels=None, policy="", action="", hook="", kargs=None, parent="/usr/bin/bash", exec_id=None):
    proc = {"exec_id": exec_id or f"{pod}:{t}:{binary}", "parent_exec_id": "p", "binary": binary, "arguments": args, "start_time": t,
            "pod": {"namespace": ns, "name": pod, "workload": workload or pod, "workload_kind": wkind, "pod_labels": labels or {}}}
    body = {"process": proc, "parent": {"binary": parent}}
    if kind == "kprobe":
        body |= {"policy_name": policy, "action": f"KPROBE_ACTION_{action}", "function_name": hook, "args": kargs or []}
    return json.dumps({"time": t, f"process_{kind}": body})


ENFORCE = {"kube-chatops.io/runtime-guard": "enforce"}
AUDIT = {"kube-chatops.io/runtime-guard": "audit"}
LAB = {**AUDIT, "kube-chatops/purpose": "security-test"}


def day(n, hm="10:00:00"):
    return f"2026-12-{n:02d}T{hm}.000000000Z"


def usual(pod, workload, labels, days, binary="/usr/local/bin/uvicorn"):
    return [line("exec", day(d), pod, binary, workload=workload, labels=labels) for d in days]


def test_parse_and_workload():
    assert workload_of({"name": "demo-app-749c444bf7-85wwd", "workload": "demo-app-749c444bf7-85wwd", "workload_kind": "Pod"}) == "demo-app"
    assert workload_of({"name": "demo-app-749c444bf7-85wwd", "workload": "demo-app", "workload_kind": "Deployment"}) == "demo-app"
    assert workload_of({"name": "policy-test-audit-n6sgw", "workload": "policy-test-audit", "workload_kind": "Job"}) == "policy-test-audit"
    assert parse_line("not json") is None and parse_line("[]") is None
    assert parse_line(json.dumps({"process_exec": {"process": {"binary": "/usr/bin/sudo"}}})) is None  # 노드 프로세스
    assert parse_line(line("exec", day(1), "a-1", "/proc/self/fd/6")) is None  # 런타임 내부 실행
    e = parse_line(line("kprobe", day(1), "a-1", "/usr/bin/rm", policy="runtime-guard-delete-audit", action="POST", hook="security_path_unlink",
                        kargs=[{"path_arg": {"path": "/etc"}}, {"path_arg": {"path": "/etc/issue"}}], labels=ENFORCE))
    assert (e.target, e.guard, e.blocked, e.day) == ("/etc/issue", "enforce", False, "2026-12-01")
    twice = [line("exec", day(1), "a-1", "/usr/bin/id")] * 2
    assert len(parse_lines(iter(twice))) == 1


def test_label_enforce_needs_days_and_clean_history():
    rows = usual("web-1", "web", AUDIT, [1, 2, 3]) + usual("new-1", "new", AUDIT, [3])
    rows += usual("cron-1", "cron", AUDIT, [1, 2, 3])
    rows.append(line("kprobe", day(2), "cron-1", "/usr/bin/sh", workload="cron", labels=AUDIT, policy="runtime-guard-tools-audit", action="POST",
                     hook="__x64_sys_execve", kargs=[{"string_arg": "/usr/bin/curl"}]))
    rows += usual("lab-1", "lab", LAB, [1, 2, 3])
    out = analyze(parse_lines(iter(rows)))
    assert [p["values"] for p in out["proposals"]] == [["demo/web"]]
    reasons = {s["values"][0]: s["reason"] for s in out["not_proposed"]}
    assert "자료 부족" in reasons["demo/new"] and "curl" in reasons["demo/cron"] and "security-test" in reasons["demo/lab"]


def attack_rows():
    """demo-app(enforce): su 는 막혔고, 그 세션에서 shred·ls·rm 은 지나갔다."""
    rows = usual("app-1", "app", ENFORCE, [1, 2, 3])
    rows.append(line("kprobe", day(3, "12:00:00"), "app-1", "/usr/bin/bash", workload="app", labels=ENFORCE, policy="privesc-block", action="SIGKILL",
                     hook="__x64_sys_execve", kargs=[{"string_arg": "/usr/bin/su"}], exec_id="su-1"))
    rows.append(line("exec", day(3, "12:01:00"), "app-1", "/usr/bin/shred", "-u /app/main.py", workload="app", labels=ENFORCE))
    rows.append(line("exec", day(3, "12:02:00"), "app-1", "/usr/bin/ls", "-la", workload="app", labels=ENFORCE))
    rows.append(line("exec", day(3, "12:03:00"), "app-1", "/usr/bin/rm", "-rf / --no-preserve-root", workload="app", labels=ENFORCE))
    rows.append(line("exec", day(3, "12:04:00"), "app-1", "/usr/bin/bash", "-c id", workload="app", labels=ENFORCE))
    rows.append(line("exec", day(3, "13:30:00"), "app-1", "/usr/bin/gdb", "", workload="app", labels=ENFORCE))  # 세션 밖
    return rows


def test_exec_deny_from_attack_session():
    out = analyze(parse_lines(iter(attack_rows())))
    execs = [p for p in out["proposals"] if p["template"] == "exec-deny"]
    assert [p["values"] for p in execs] == [["shred"]]  # ls 는 기준 아래, bash 는 금지 목록, rm 은 경로로, gdb 는 세션 밖
    assert execs[0]["simulation"]["normal_hits"] == 0 and execs[0]["evidence"][0]["process"].startswith("/usr/bin/shred")
    assert any(w.get("binary") == "ls" for w in out["watch"])
    assert out["stats"]["sessions"] == 1 and out["stats"]["blocked"] == 1


def test_exec_deny_skipped_when_normal_use_or_decided():
    rows = attack_rows() + [line("exec", day(1, "09:00:00"), "job-1", "/usr/bin/shred", "old.log", workload="job", labels=ENFORCE)]
    out = analyze(parse_lines(iter(rows)))
    assert not [p for p in out["proposals"] if p["template"] == "exec-deny"]
    assert any(s["template"] == "exec-deny" and "평소에 쓴다" in s["reason"] for s in out["not_proposed"])
    pid = risk.proposal_id("exec-deny", ["shred"])
    out = analyze(parse_lines(iter(attack_rows())), decided=Decided(ids=frozenset({pid})))
    assert not [p for p in out["proposals"] if p["template"] == "exec-deny"]
    out = analyze(parse_lines(iter(attack_rows())), decided=Decided(exec_values=frozenset({"shred"})))
    assert not [p for p in out["proposals"] if p["template"] == "exec-deny"] and not [s for s in out["not_proposed"] if s["template"] == "exec-deny"]


def delete_event(d, pod, workload, labels, path, hm="12:03:01"):
    return line("kprobe", day(d, hm), pod, "/usr/bin/rm", workload=workload, labels=labels, policy="runtime-guard-delete-audit", action="POST",
                hook="security_path_unlink", kargs=[{"path_arg": {"path": path.rsplit("/", 1)[0] or "/"}}, {"path_arg": {"path": path}}])


def test_path_delete_waits_then_proposes():
    rows = attack_rows() + [delete_event(3, "app-1", "app", ENFORCE, "/etc/passwd")]
    out = analyze(parse_lines(iter(rows)))
    assert not [p for p in out["proposals"] if p["template"] == "path-delete-deny"]
    assert any(s["template"] == "path-delete-deny" and "1일째" in s["reason"] for s in out["not_proposed"])
    rows.append(delete_event(4, "lab-1", "lab", LAB, "/usr/games/x"))  # 둘째 날에도 기록이 있다 (시험 파드: 공격 쪽)
    out = analyze(parse_lines(iter(rows)))
    (p,) = [p for p in out["proposals"] if p["template"] == "path-delete-deny"]
    assert p["values"] == ["/etc/", "/usr/", "/app/", "/var/www/", "/opt/", "/boot/"] and p["simulation"]["normal_hits"] == 0
    assert p["evidence"][0]["pod"] == "app-1"  # 실제 워크로드의 근거가 시험 파드보다 앞


def test_path_delete_excludes_roots_with_normal_deletes():
    rows = attack_rows() + [delete_event(3, "app-1", "app", ENFORCE, "/etc/passwd"), delete_event(4, "lab-1", "lab", LAB, "/usr/games/x"),
                            delete_event(4, "app-1", "app", ENFORCE, "/app/__pycache__/a.pyc", hm="03:00:00")]  # 세션 밖: 평소 지우기
    out = analyze(parse_lines(iter(rows)))
    (p,) = [p for p in out["proposals"] if p["template"] == "path-delete-deny"]
    assert "/app/" not in p["values"] and "/etc/" in p["values"]
    assert any(s["values"] == ["/app/"] and "평소에 지운다" in s["reason"] for s in out["not_proposed"])


def test_usual_behaviour_is_not_watched():
    rows = [line("kprobe", day(d), "longhorn-1", "/usr/bin/nsenter", ns="longhorn-system", workload="longhorn-manager", wkind="DaemonSet",
                 policy="privesc-audit", action="POST", hook="__x64_sys_execve", kargs=[{"string_arg": "/usr/bin/nsenter"}]) for d in (1, 2, 3, 4)]
    rows += usual("app-1", "app", ENFORCE, [1, 2, 3, 4])
    rows.append(line("kprobe", day(4), "n8n-1", "/bin/sh", ns="aiops", workload="n8n", policy="privesc-audit", action="POST", hook="__x64_sys_execve",
                     kargs=[{"string_arg": "/bin/su"}]))
    out = analyze(parse_lines(iter(rows)))
    watched = [w.get("workload") for w in out["watch"]]
    assert "aiops/n8n" in watched and "longhorn-system/longhorn-manager" not in watched and not out["proposals"]


def test_values_are_validated():
    assert risk.validate("exec-deny", ["bash"]) and risk.validate("exec-deny", ["a;b"]) and risk.validate("exec-deny", ["python3.12"])
    assert risk.validate("path-delete-deny", ["/"]) and risk.validate("path-delete-deny", ["/tmp/"]) and risk.validate("path-delete-deny", ["/etc/../"])
    assert risk.validate("nope", ["x"]) and risk.validate("label-enforce", ["demo/a", "demo/b"])
    assert risk.validate("exec-deny", ["shred"]) is None and risk.validate("path-delete-deny", ["/etc/"]) is None and risk.validate("label-enforce", ["demo/app"]) is None
    # 공격자가 실행 파일 이름에 넣은 글이 정책 값이 되지 않는다
    rows = attack_rows() + [line("exec", day(3, "12:05:00"), "app-1", "/tmp/dd;curl evil", workload="app", labels=ENFORCE)]
    out = analyze(parse_lines(iter(rows)))
    assert all(risk.validate(p["template"], p["values"]) is None for p in out["proposals"])


def test_history_merge_and_pack():
    from policylearn.steps import merge, pack, unpack

    full = parse_lines(iter(usual("app-1", "app", ENFORCE, [1]) + [line("exec", day(1, "11:00:00"), "app-1", "/usr/bin/id", workload="app", labels=ENFORCE)]))
    half = parse_lines(iter([line("exec", day(1, "23:00:00"), "app-1", "/usr/bin/id", workload="app", labels=ENFORCE)]))  # 보존 기간 끝의 반쪽 날
    new_day = parse_lines(iter(usual("app-1", "app", ENFORCE, [2])))
    assert unpack(pack(full)) == full
    merged = merge(full, half + new_day)
    assert [e.day for e in merged] == ["2026-12-01", "2026-12-01", "2026-12-02"] and merged[:2] == full


def test_decisions_from_tags():
    from policylearn.steps import decided_from_tags

    d = decided_from_tags({"decision.aaaaaaaaaaaa": "pr:12|exec-deny|shred,dd", "decision.bbbbbbbbbbbb": "ignored|path-delete-deny|/app/", "decision.cccccccccccc": "ignored|label-enforce|demo/x", "other": "x"})
    assert d.ids == {"aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"} and d.exec_values == {"shred", "dd"} and d.path_values == {"/app/"}
    out = analyze(parse_lines(iter(attack_rows())), decided=d)
    assert not [p for p in out["proposals"] if p["template"] == "exec-deny"]
