from datetime import datetime, timezone

from policylearn.events import parse_line
from policylearn.judge import Judge, Normal, _metrics_text, build_baseline, command_signals, entry_of, load_normal

AUDIT = {"kube-chatops.io/runtime-guard": "audit"}
LAB = {**AUDIT, "kube-chatops/purpose": "security-test"}


def ev(kind, t, binary, args="", *, pod="web-6d9f8-abcde", workload="web", parent="/usr/bin/bash", exec_id, parent_id="", policy="", hook="", kargs=None, labels=None, action="POST", cpid=77):
    proc = {"exec_id": exec_id, "parent_exec_id": parent_id, "binary": binary, "arguments": args, "start_time": t,
            "pod": {"namespace": "demo", "name": pod, "workload": workload, "workload_kind": "Deployment", "pod_labels": labels or AUDIT, "container": {"pid": cpid}}}
    body = {"process": proc, "parent": {"binary": parent}}
    if kind == "kprobe":
        body |= {"policy_name": policy, "action": f"KPROBE_ACTION_{action}", "function_name": hook, "args": kargs or []}
    import json

    e = parse_line(json.dumps({"time": t, f"process_{kind}": body}))
    assert e is not None
    return e


def codes(text):
    return [s.code for s in command_signals(text)]


def test_command_signals_match_kubescope_rules():
    assert codes("sleep 300 & p=$!; kill -9 $p") == ["signal"]
    assert codes("nohup timeout -s 9 5 killall app") == ["signal"]
    assert codes("unset HISTFILE; history -c 2>/dev/null") == ["history"]
    assert codes("echo aWQ7IHVuYW1lIC1yCg== | base64 -d | sh") == ["encoded"]
    assert codes("cp /bin/ls /tmp/y; chmod 4755 /tmp/y") == ["tamper"]
    assert codes("rm -rf /tmp/q.txt") == []
    assert codes("echo kill") == []
    assert codes("env") == ["secret"]


def test_entry():
    assert entry_of(ev("exec", "2026-12-05T10:00:00Z", "/bin/sh", '-c "id"', parent="/usr/local/bin/python3", exec_id="a")) == "rce"
    assert entry_of(ev("exec", "2026-12-05T10:00:00Z", "/bin/bash", "", parent="/proc/self/fd/7", exec_id="b")) == "exec"
    assert entry_of(ev("exec", "2026-12-05T10:00:00Z", "/usr/bin/id", "", parent="/bin/bash", exec_id="c")) == ""
    # 컨테이너 시작 스크립트 (컨테이너 안 PID 1) 는 밖에서 들어온 셸이 아니다 (새 파드가 뜰 때 rm -f apache2.pid 를 오판했다)
    assert entry_of(ev("exec", "2026-12-05T10:00:00Z", "/bin/sh", "/usr/local/bin/docker-php-entrypoint", parent="/proc/self/fd/6", exec_id="d", cpid=1)) == ""


def test_rce_requests_from_one_server_are_one_session():
    """원격 실행은 요청마다 셸이 따로 뜬다: 같은 웹 서버 프로세스의 10분 안 셸은 한 세션으로, 알림도 단계가 오를 때만."""
    j = Judge()
    flags = []
    for i, cmd in enumerate(["id", "sleep 300 & p=$!; kill -9 $p", "unset HISTFILE; history -c"]):
        s = j.add(ev("exec", f"2026-12-05T10:00:0{i}Z", "/bin/sh", f'-c "{cmd}"', parent="/usr/local/bin/python3", exec_id=f"r{i}", parent_id="web"))
        flags.append(s.level if s else None)
    assert flags == ["anomalous", "critical", None] and len(j.sessions) == 1
    # 10분이 지나면 새 세션
    assert j.add(ev("exec", "2026-12-05T10:20:00Z", "/bin/sh", '-c "id"', parent="/usr/local/bin/python3", exec_id="r9", parent_id="web")) is not None
    assert len(j.sessions) == 2


def test_kubectl_exec_kill_is_anomalous():
    """다른 사람이 kubectl exec 로 들어와 둘러보고 프로세스를 죽인다 → 이상. 셸 내장 kill 은 kprobe(시그널 기록)로 보인다."""
    j = Judge()
    assert j.add(ev("exec", "2026-12-05T10:00:00Z", "/bin/bash", "", parent="/proc/self/fd/7", exec_id="sh1")) is None
    assert j.add(ev("exec", "2026-12-05T10:00:05Z", "/usr/bin/ps", "aux", exec_id="ps1", parent_id="sh1")) is None
    s = j.add(ev("kprobe", "2026-12-05T10:00:09Z", "/bin/bash", "", exec_id="sh1", policy="runtime-guard-signal-audit", hook="__x64_sys_kill",
                 kargs=[{"int_arg": 1}, {"int_arg": 9}]))
    assert s is not None and s.level == "anomalous" and s.entry == "exec" and s.score() == 0.55
    assert s.reasons()[0]["match"] == "kill -KILL 1"
    # 같은 신호는 한 번, 더 오르면 그때만 알린다
    assert j.add(ev("kprobe", "2026-12-05T10:00:10Z", "/bin/bash", "", exec_id="sh1", policy="runtime-guard-signal-audit", kargs=[{"int_arg": 2}, {"int_arg": 9}])) is None
    s = j.add(ev("exec", "2026-12-05T10:00:12Z", "/bin/sh", '-c "unset HISTFILE; history -c"', exec_id="sh2", parent_id="sh1"))
    assert s is not None and s.level == "critical"


def test_app_internal_kill_is_not_a_session():
    """앱이 스스로 자식에게 보내는 시그널(세션 밖)은 판단하지 않는다."""
    j = Judge()
    assert j.add(ev("kprobe", "2026-12-05T10:00:00Z", "/usr/local/bin/uvicorn", "", exec_id="app", policy="runtime-guard-signal-audit", kargs=[{"int_arg": 7}, {"int_arg": 15}])) is None
    assert j.sessions == {}


def test_rce_and_novelty():
    lab = {"labels": LAB, "pod": "attack-lab-python-6ff5f-7txcg", "workload": "attack-lab-python"}
    base = {("demo", "attack-lab-python"): {"python3"}}
    j = Judge(baseline=base)
    s = j.add(ev("exec", "2026-12-05T10:00:00Z", "/bin/sh", '-c "id; uname -a"', parent="/usr/local/bin/python3", exec_id="r1", **lab))
    assert s is not None and s.entry == "rce" and s.level == "anomalous"  # 웹 서버가 셸을 띄움 0.6 + 둘러보기
    s = j.add(ev("exec", "2026-12-05T10:00:01Z", "/usr/bin/base64", "-d", parent="/bin/sh", exec_id="r2", parent_id="r1", **lab))
    assert s is not None and s.level == "critical" and "base64" in s.novel  # 처음 보는 실행 파일까지 더해 심각
    text = _metrics_text(j, {}, datetime(2026, 12, 5, 10, 5, tzinfo=timezone.utc))
    assert 'session_pod="attack-lab-python-6ff5f-7txcg"' in text and 'security_test="true"' in text and 'entry="rce"' in text
    assert 'guard="audit"' in text  # 보호 라벨 값: 규칙이 격리 버튼을 붙일지 정한다
    assert "uname" not in text  # 명령 글은 레이블에 넣지 않는다


def test_baseline_skips_flagged_sessions():
    rows = []
    for d in (1, 2):
        t = f"2026-12-0{d}T10:00:00Z"
        rows.append(ev("exec", t, "/usr/bin/pg_isready", "", parent="/proc/self/fd/6", exec_id=f"p{d}"))  # 프로브 (exec 진입, 점수 0)
        rows.append(ev("exec", t, "/bin/sh", '-c "kill -9 1"', parent="/usr/local/bin/python3", exec_id=f"r{d}"))  # 공격
        rows.append(ev("exec", t, "/usr/bin/curl", "x", parent="/bin/sh", exec_id=f"c{d}", parent_id=f"r{d}"))
    base = build_baseline(rows)
    assert base[("demo", "web")] == {"pg_isready"}


def test_marked_normal_is_not_scored(tmp_path):
    """운영자가 정상으로 표시한 행동(normal.yaml)은 점수에 넣지 않는다. 기한이 지나면 다시 센다."""
    f = tmp_path / "normal.yaml"
    f.write_text('{"items": [{"namespace": "demo", "workload": "web", "code": "signal", "note": "배포 스크립트가 워커를 다시 띄움", "until": "2026-12-31"},'
                 ' {"namespace": "demo", "workload": "*", "code": "novel", "match": "pg_dump"}, {"workload": "빠진 것"}]}')
    normal = load_normal(str(f))
    assert normal == [Normal("demo", "web", "signal", "", "2026-12-31"), Normal("demo", "*", "novel", "pg_dump", "")]
    assert load_normal(str(tmp_path / "없음.yaml")) == []

    def kill(j, t, sid):
        j.add(ev("exec", t, "/bin/bash", "", parent="/proc/self/fd/7", exec_id=sid))
        return j.add(ev("kprobe", t, "/bin/bash", "", exec_id=sid, policy="runtime-guard-signal-audit", kargs=[{"int_arg": 7}, {"int_arg": 15}]))

    j = Judge(baseline={("demo", "web"): {"bash"}}, normal=normal)
    assert kill(j, "2026-12-05T10:00:00Z", "a") is None
    j.add(ev("exec", "2026-12-05T10:00:01Z", "/usr/bin/pg_dump", "app", exec_id="a2", parent_id="a"))
    assert j.sessions["a"].score() == 0
    assert kill(Judge(normal=normal), "2027-01-02T10:00:00Z", "b") is not None  # 기한 지남


def test_updates_after_flag():
    """심각으로 오른 뒤의 명령도 남긴다: 단계는 그대로라 flagged 는 다시 안 나오고, pending_updates 가 한 번 돌려준다."""
    j = Judge()
    s = j.add(ev("exec", "2026-12-05T10:00:00Z", "/bin/sh", '-c "env; id"', parent="/usr/local/bin/python3", exec_id="r0", parent_id="web"))
    assert s is not None and s.level == "critical" and j.pending_updates() == []  # 원격 실행 + 비밀 읽기
    assert j.add(ev("exec", "2026-12-05T10:00:01Z", "/bin/sh", '-c "unset HISTFILE"', parent="/usr/local/bin/python3", exec_id="r1", parent_id="web")) is None
    assert j.add(ev("exec", "2026-12-05T10:00:02Z", "/bin/sh", '-c "sleep 300 & p=$!; kill -9 $p"', parent="/usr/local/bin/python3", exec_id="r2", parent_id="web")) is None
    up = j.pending_updates()
    assert len(up) == 1 and "signal" in {r["code"] for r in up[0].reasons()} and len(up[0].commands) == 3
    assert j.pending_updates() == []
