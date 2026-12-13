import asyncio

import pytest

from app import argocd
from app.dryrun import _strip, resource_path
from app.gateway import Denied
from app.locate import NotTarget, defines, locate

DEMO_APP = {
    "metadata": {"name": "kube-chatops-demo-demo-app"},
    "spec": {"source": {"repoURL": "https://github.com/UHeeJoon/kube-chatops-deploy.git", "path": "demo/demo-app", "targetRevision": "release"},
             "destination": {"namespace": "demo"}},
    "status": {"resources": [
        {"group": "apps", "kind": "Deployment", "namespace": "demo", "name": "demo-app"},
        {"group": "apps", "kind": "Deployment", "namespace": "demo", "name": "demo-app-worker"},
        {"kind": "ConfigMap", "namespace": "demo", "name": "demo-app-config"},
    ]},
}
LOKI = {
    "metadata": {"name": "loki"},
    "spec": {"sources": [
        {"repoURL": "https://grafana.github.io/helm-charts", "chart": "loki", "targetRevision": "6.0.0",
         "helm": {"valueFiles": ["$values/components/observability/loki/values.yaml"]}},
        {"repoURL": "git@github.com:UHeeJoon/homelab.git", "targetRevision": "release", "ref": "values"},
    ]},
    "status": {"resources": [{"group": "apps", "kind": "StatefulSet", "namespace": "monitoring", "name": "loki"}]},
}


def test_pod_to_workload_and_owner():
    res = DEMO_APP["status"]["resources"]
    assert argocd.workload_of_pod("demo-app-7d4fb49895-cz7tw", "demo", res)["name"] == "demo-app"
    assert argocd.workload_of_pod("demo-app-worker-6b9c8d7f5-abcde", "demo", res)["name"] == "demo-app-worker"
    assert argocd.workload_of_pod("demo-app-7d4fb49895-cz7tw", "other", res) is None
    o = argocd.find_owner([LOKI, DEMO_APP], "Pod", "monitoring", "loki-0")
    assert (o.app, o.kind, o.name) == ("loki", "StatefulSet", "loki")
    assert argocd.find_owner([LOKI, DEMO_APP], "ConfigMap", "demo", "demo-app-config").app == "kube-chatops-demo-demo-app"
    assert argocd.find_owner([LOKI], "Deployment", "demo", "x") is None


def test_sources_and_repo_slug():
    assert argocd.repo_slug("git@github.com:UHeeJoon/homelab.git") == "UHeeJoon/homelab"
    assert argocd.repo_slug("https://github.com/UHeeJoon/kube-chatops-deploy") == "UHeeJoon/kube-chatops-deploy"
    assert argocd.repo_slug("https://grafana.github.io/helm-charts") is None
    [d] = argocd.sources(DEMO_APP)
    assert (d.kind, d.repo, d.path, d.position) == ("dir", "UHeeJoon/kube-chatops-deploy", "demo/demo-app", 0)
    [v] = argocd.sources(LOKI)
    assert (v.kind, v.repo, v.path, v.position) == ("values", "UHeeJoon/homelab", "components/observability/loki/values.yaml", 2)


def test_secrets_dropped_and_dryrun_paths():
    objs = argocd.drop_secrets(['{"kind":"Secret","data":{"k":"djE="}}', '{"apiVersion":"v1","kind":"ConfigMap"}', "not json"])
    assert objs == [{"apiVersion": "v1", "kind": "ConfigMap"}]
    d = {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": "loki", "namespace": "monitoring", "uid": "u"}, "status": {}}
    assert resource_path(d) == "/apis/apps/v1/namespaces/monitoring/statefulsets/loki"
    assert resource_path({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c", "namespace": "n"}}) == "/api/v1/namespaces/n/configmaps/c"
    assert resource_path({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "s", "namespace": "n"}}) is None
    assert _strip(d) == {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": "loki", "namespace": "monitoring"}}


def test_defines():
    text = "apiVersion: v1\nkind: Service\nmetadata: {name: demo-app}\n---\nkind: Deployment\nmetadata:\n  name: demo-app\n"
    assert defines(text, "Deployment", "demo-app", "demo")
    assert not defines(text, "Deployment", "demo-app-worker", "demo")
    assert not defines("a: [", "Deployment", "demo-app", "demo")


class FakeArgo:
    def __init__(self, apps):
        self._apps = apps

    async def apps(self):
        return self._apps

    async def app(self, name):
        return next(a for a in self._apps if a["metadata"]["name"] == name)


class FakeGateway:
    def __init__(self, conns, files, allowed):
        self._conns, self._files, self._allowed = conns, files, allowed

    async def connections(self):
        return self._conns

    async def read(self, conn, path, ref=None):
        if not any(path.startswith(p) for p in self._allowed.get(conn, ())):
            raise Denied("이 연결이 다루는 파일이 아닙니다")
        return (self._files[path], "sha-" + path) if path in self._files else None

    async def listdir(self, conn, path, ref=None):
        return [{"name": p.rsplit("/", 1)[1], "path": p} for p in self._files if p.startswith(path + "/")]


CONNS = {
    "workloads": {"role": "manifests", "repo": "UHeeJoon/kube-chatops-deploy", "branch": "main"},
    "platform": {"role": "manifests", "repo": "UHeeJoon/homelab", "branch": "main"},
}
FILES = {
    "demo/demo-app/service.yaml": "kind: Service\nmetadata: {name: demo-app}\n",
    "demo/demo-app/deployment.yaml": "kind: Deployment\nmetadata: {name: demo-app}\n",
    "components/observability/loki/values.yaml": "loki: {}\n",
}


def run(handoff, conns=CONNS, allowed=None):
    allowed = allowed if allowed is not None else {"workloads": ("demo/",), "platform": ("components/",)}
    return asyncio.run(locate(handoff, FakeArgo([LOKI, DEMO_APP]), FakeGateway(conns, FILES, allowed)))


def test_locate_dir_and_values():
    f = run({"targets": [{"kind": "Pod", "namespace": "demo", "name": "demo-app-7d4fb49895-cz7tw"}]})
    assert (f.connection, f.path, f.branch, f.base_sha) == ("workloads", "demo/demo-app/deployment.yaml", "main", "sha-demo/demo-app/deployment.yaml")
    f = run({"targets": [{"kind": "StatefulSet", "namespace": "monitoring", "name": "loki"}]})
    assert (f.connection, f.repo, f.path) == ("platform", "UHeeJoon/homelab", "components/observability/loki/values.yaml")


def test_locate_not_target_reasons():
    with pytest.raises(NotTarget, match="Argo CD 가 관리하지 않음"):
        run({"targets": [{"kind": "Deployment", "namespace": "x", "name": "y"}]})
    with pytest.raises(NotTarget, match="맡는 연결이 없음"):
        run({"targets": [{"kind": "StatefulSet", "namespace": "monitoring", "name": "loki"}]}, conns={"workloads": CONNS["workloads"]})
    with pytest.raises(NotTarget, match="연결이 다루지 않음"):
        run({"targets": [{"kind": "StatefulSet", "namespace": "monitoring", "name": "loki"}]}, allowed={"platform": ("apps/",)})
