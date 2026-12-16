import asyncio
import base64

import pytest

from app import fixwork
from app.argocd import Source
from app.gateway import Denied, Unavailable

DEPLOY = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: demo-app
  namespace: demo
spec:
  template:
    spec:
      containers:
        - name: app
          image: ghcr.io/o/demo-app@sha256:aaaa
          resources:
            limits: { memory: 256Mi } # 12-01 측정
"""


def test_apply_edits_needs_unique_find_and_keeps_comments():
    out = fixwork.apply_edits(DEPLOY, [{"find": "memory: 256Mi", "replace": "memory: 512Mi"}])
    assert "memory: 512Mi } # 12-01 측정" in out
    with pytest.raises(fixwork.EditError, match="0번"):
        fixwork.apply_edits(DEPLOY, [{"find": "memory: 1Gi", "replace": "x"}])
    with pytest.raises(fixwork.EditError, match="2번"):
        fixwork.apply_edits("a: 1\nb: 1\n", [{"find": ": 1", "replace": ": 2"}])
    with pytest.raises(fixwork.EditError, match="가려진"):
        fixwork.apply_edits("token: ••••\n", [{"find": "token: ••••", "replace": "token: x"}])
    with pytest.raises(fixwork.EditError):
        fixwork.apply_edits(DEPLOY, [])


def test_check_file_manifest_and_values():
    ok = fixwork.check_file("dir", DEPLOY, DEPLOY.replace("256Mi", "512Mi"))
    assert ok.ok and ok.changes and "512Mi" in ok.diff
    bad = fixwork.check_file("dir", DEPLOY, DEPLOY.replace("256Mi", "8Gi"))
    assert not bad.ok
    assert fixwork.check_file("values", "a: 1\n", "a: 2\n").ok
    assert not fixwork.check_file("values", "a: 1\n", "a: [\n").ok
    assert not fixwork.check_file("values", "a: 1\n", "a: 1\n").ok


def test_prompt_masks_secrets():
    p = fixwork.prompt({"category": "config"}, "x.yaml", "values", "loki", "password: hunter2hunter2\n", "token: abcdefghij")
    assert "hunter2" not in p and "abcdefghij" not in p and "••••" in p


class FakeGw:
    def __init__(self, runs=None, log=None):
        self.calls, self.refs, self.files = [], {"main": "base1"}, {"demo/d.yaml": ("old", "blob1")}
        self._runs, self._log = runs or [], log

    async def github(self, method, conn, rest, params=None, body=None):
        self.calls.append((method, rest, body))
        if rest.startswith("git/ref/heads/"):
            b = rest.removeprefix("git/ref/heads/")
            if b not in self.refs:
                raise Denied("Not Found")
            return {"object": {"sha": self.refs[b]}}
        if method == "POST" and rest == "git/refs":
            self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return {}
        if method == "PUT":
            assert body["sha"] == "blob1" and body["branch"] == "fix/abc"
            assert base64.b64decode(body["content"]).decode() == "new"
            return {"commit": {"sha": "c2"}}
        if rest.endswith("/check-runs"):
            return {"check_runs": self._runs}
        if rest.endswith("/logs"):
            return {"tail": "FAIL x\npassword=supersecret1"}
        if method == "DELETE" and rest.startswith("git/refs/heads/"):
            b = rest.removeprefix("git/refs/heads/")
            if b not in self.refs:
                raise Unavailable("chat-gateway 응답 400")  # GitHub 422 "Reference does not exist"
            if b == "fix/down":
                raise Unavailable("chat-gateway 응답 502")
            del self.refs[b]
            return None
        raise AssertionError(rest)

    async def read(self, conn, path, ref=None):
        return self.files.get(path)


def test_commit_creates_branch_from_base_once():
    gw = FakeGw()
    assert asyncio.run(fixwork.commit(gw, "workloads", "main", "fix/abc", "demo/d.yaml", "new", "m")) == ("base1", "c2")
    assert [c[0] for c in gw.calls].count("POST") == 1
    asyncio.run(fixwork.commit(gw, "workloads", "main", "fix/abc", "demo/d.yaml", "new", "m"))
    assert [c[0] for c in gw.calls].count("POST") == 1  # 이미 있으면 다시 만들지 않음


def test_discard_branch_already_gone_is_done():
    gw = FakeGw()
    gw.refs["fix/abc"] = "c2"
    asyncio.run(fixwork.discard_branch(gw, "w", "fix/abc"))
    assert "fix/abc" not in gw.refs
    asyncio.run(fixwork.discard_branch(gw, "w", "fix/abc"))  # 병합 때 GitHub 이 먼저 지운 경우: 오류 없이 끝
    gw.refs["fix/down"] = "c3"
    with pytest.raises(Unavailable):  # 브랜치가 있는데 못 지웠으면 그대로 미룬다
        asyncio.run(fixwork.discard_branch(gw, "w", "fix/down"))


def test_ci_result():
    run = lambda n, st="completed", c="success", i=1: {"name": n, "status": st, "conclusion": c, "id": i}  # noqa: E731
    assert asyncio.run(fixwork.ci_result(FakeGw([run("validate")]), "w", "c2", ["validate", "verify"]))[0] == "pending"
    assert asyncio.run(fixwork.ci_result(FakeGw([run("validate", "in_progress", None)]), "w", "c2", ["validate"]))[0] == "pending"
    assert asyncio.run(fixwork.ci_result(FakeGw([run("validate"), run("verify", c="skipped")]), "w", "c2", ["validate", "verify"]))[0] == "success"
    st, why = asyncio.run(fixwork.ci_result(FakeGw([run("validate", c="failure", i=9)]), "w", "c2", ["validate"]))
    assert st == "failure" and "validate=failure" in why and "FAIL x" in why and "supersecret1" not in why


def cm(v):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c", "namespace": "demo"}, "data": {"k": v}}


class FakeArgo:
    def __init__(self, before, after):
        self.m = {"b": before, "a": after}

    async def manifests(self, name, *, revision=None, source=None):
        return self.m[revision]


class FakeDry:
    def __init__(self, ok=True):
        self.ok, self.applied = ok, []

    async def apply(self, obj):
        self.applied.append(obj["metadata"]["name"])
        return self.ok, "" if self.ok else "admission webhook denied"


def test_render_check_runs_dry_run_on_changed():
    src = Source("dir", "o/d", "demo", "release", 0)
    dry = FakeDry()
    r = asyncio.run(fixwork.render_check(FakeArgo([cm("1")], [cm("2")]), dry, "app", src, "b", "a"))
    assert r.ok and dry.applied == ["c"]
    r = asyncio.run(fixwork.render_check(FakeArgo([cm("1")], [cm("2")]), FakeDry(False), "app", src, "b", "a"))
    assert not r.ok and "dry-run 거절" in r.feedback()
    r = asyncio.run(fixwork.render_check(FakeArgo([cm("1")], [cm("1")]), FakeDry(), "app", src, "b", "a"))
    assert not r.ok and "그대로" in r.feedback()


def test_pr_text():
    run = {"id": "0123456789ab", "incident_id": 72, "connection": "platform", "path": "v.yaml", "attempts": 2,
           "patch": "--- before\n+++ after\n@@ -33,6 +33,6 @@\n-  memory: 1Gi\n+  memory: 2Gi\n",
           "handoff": {"hypothesis": "loki 가 OOMKilled (password: hunter2hunter2)", "done_when": {"query": "q", "op": "<", "threshold": 0.8, "window": "30m"}},
           "work": {"app": "loki", "reason": "메모리 한도 1Gi → 2Gi", "changes": ["StatefulSet monitoring/loki · limits.memory: 1Gi → 2Gi"],
                    "impact": ["파드 1개가 다시 뜸"]}}
    assert fixwork.pr_title(run) == "loki v.yaml 고침"  # 모델이 쓴 제목이 없으면
    run["work"]["title"] = "loki 메모리 한도 1Gi → 2Gi"
    assert fixwork.pr_title(run) == "loki 메모리 한도 1Gi → 2Gi"
    run["work"]["title"] = "가" * 30 + " " + "나" * 60
    assert fixwork.pr_title(run) == "가" * 30 + "…"  # 낱말 중간에서 자르지 않음
    body = fixwork.pr_body(run, "U1")
    assert "사건 #72" in body and "+  memory: 2Gi" in body and "U1" in body and "hunter2" not in body
    # 칸 경로 목록과 diff 머리 줄은 빼고, 머리 줄 자리에 주석 한 줄
    assert "limits.memory" not in body and "--- before" not in body and "+++ after" not in body and "@@" not in body
    assert "# v.yaml 33번째 줄부터" in body
    assert "Slack 에서 `U1` 가 올림" in body
    assert "KubeScope 에서 `kubescope:" in fixwork.pr_body(run, "kubescope:0b6f7c1e-1111-4a5b-9c3d-2e4f6a8b0c1d")


def test_readable_diff_code_paths():
    d = "--- a/demo/app/main.py\n+++ b/demo/app/main.py\n@@ -10,3 +10,4 @@\n x\n+y\n--- /dev/null\n+++ b/demo/tests/test_x.py\n@@ -0,0 +1,2 @@\n+def test_x():\n+    pass\n"
    from app.progress import readable_diff
    out = readable_diff(d, "demo")
    assert out.splitlines() == ["# demo/app/main.py 10번째 줄부터", " x", "+y", "# demo/tests/test_x.py 1번째 줄부터", "+def test_x():", "+    pass"]
