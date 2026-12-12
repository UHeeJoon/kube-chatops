"""수정안 검사: 형식·안전 규칙·칸 단위 Diff·영향."""

from app.fixcheck import check, check_rendered

BASE = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: demo-app
  namespace: demo
  annotations: {kube-chatops.io/max-replicas: "4"}
spec:
  replicas: 2
  selector: {matchLabels: {app: demo-app}}
  template:
    metadata: {labels: {app: demo-app}}
    spec:
      containers:
        - name: app
          image: ghcr.io/x/demo-app@sha256:aaa
          resources: {limits: {memory: 128Mi}, requests: {memory: 64Mi}}
"""


def test_memory_limit_raise_passes_with_field_diff_and_impact():
    r = check(BASE, BASE.replace("memory: 128Mi", "memory: 256Mi"))
    assert r.ok, r.errors
    assert [c.text() for c in r.changes] == ["spec.template.spec.containers[app].resources.limits.memory: 128Mi → 256Mi"]
    assert "파드 2개가 다시 뜸" in r.impact[0] and "+          resources: {limits: {memory: 256Mi}" in r.diff


def test_locked_fields_and_limits_are_refused_with_reasons():
    r = check(BASE, BASE.replace("labels: {app: demo-app}}", "labels: {app: other}}").replace("memory: 128Mi", "memory: 4Gi").replace("replicas: 2", "replicas: 9"))
    assert not r.ok
    text = "\n".join(r.errors)
    assert "파드 라벨" in text and "4배" in text and "상한" in text


def test_identity_and_format_errors():
    assert "YAML" in check(BASE, "a: [").errors[0]
    assert "kind·이름" in check(BASE, BASE.replace("name: demo-app\n  namespace", "name: other\n  namespace")).errors[0]
    assert "달라진 곳이 없습니다" in check(BASE, BASE).errors[0]
    r = check(BASE, BASE.replace("ghcr.io/x/demo-app@sha256:aaa", "docker.io/evil/demo-app:latest"))
    assert any("저장소를 바꿀 수 없습니다" in e for e in r.errors)
    r = check(BASE, BASE.replace("          resources:", "          securityContext: {privileged: true}\n          resources:"))
    assert any("securityContext" in e for e in r.errors)


def test_only_allowlisted_fields_change():
    # 금지 목록에 없던 칸(args, envFrom)도 허용 목록 밖이면 실패
    r = check(BASE, BASE.replace("          resources:", "          args: [--no-auth]\n          envFrom: [{secretRef: {name: db}}]\n          resources:"))
    assert not r.ok and sum("바꿀 수 있는 칸이 아닙니다" in e for e in r.errors) == 2
    ok = check(BASE, BASE.replace("          resources:", "          env: [{name: LOG_LEVEL, value: debug}]\n          resources:"))
    assert ok.ok, ok.errors
    bad = check(BASE, BASE.replace("          resources:", "          env: [{name: API_TOKEN, value: x}]\n          resources:"))
    assert any("비밀처럼" in e for e in bad.errors)
    assert any("절반 밑" in e for e in check(BASE, BASE.replace("memory: 128Mi", "memory: 32Mi")).errors)


def _docs(text):
    import yaml
    return [d for d in yaml.safe_load_all(text) if d]


def test_rendered_values_change_is_judged_by_the_resources_it_touches():
    sts = BASE.replace("kind: Deployment", "kind: StatefulSet")
    cm = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: cfg, namespace: demo}\ndata: {a: '1'}\n"
    role = "apiVersion: rbac.authorization.k8s.io/v1\nkind: Role\nmetadata: {name: r, namespace: demo}\nrules: []\n"
    before = _docs(sts + "---\n" + cm + "---\n" + role)
    ok = check_rendered(before, _docs(sts.replace("memory: 128Mi", "memory: 256Mi") + "---\n" + cm + "---\n" + role))
    assert ok.ok, ok.errors
    assert ok.changes[0].path == "StatefulSet demo/demo-app · spec.template.spec.containers[app].resources.limits.memory"
    bad = check_rendered(before, _docs(sts + "---\n" + cm + "---\n" + role.replace("rules: []", "rules: [{verbs: ['*']}]")))
    assert any("Role demo/r 가 바뀝니다" in e for e in bad.errors)
    gone = check_rendered(before, _docs(sts + "---\n" + cm))
    assert any("-Role demo/r" in e for e in gone.errors)
    same = check_rendered(before, before)
    assert any("렌더 결과가 그대로" in e for e in same.errors)


def test_application_edits_only_sync_behaviour():
    app = "apiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata: {name: loki, namespace: cicd}\nspec:\n  project: observability\n  syncPolicy: {syncOptions: [ServerSideApply=true]}\n"
    ok = check_rendered(_docs(app), _docs(app.replace("[ServerSideApply=true]", "[ServerSideApply=true, RespectIgnoreDifferences=true]")))
    assert ok.ok, ok.errors
    bad = check_rendered(_docs(app), _docs(app.replace("project: observability", "project: default")))
    assert any("바꿀 수 있는 칸이 아닙니다" in e for e in bad.errors)


def test_replicas_need_cap_annotation_and_single_replica_impact():
    no_cap = BASE.replace('  annotations: {kube-chatops.io/max-replicas: "4"}\n', "")
    r = check(no_cap, no_cap.replace("replicas: 2", "replicas: 3"))
    assert any("상한 어노테이션" in e for e in r.errors), r.errors
    assert check(BASE, BASE.replace("replicas: 2", "replicas: 3")).ok
    one = BASE.replace("replicas: 2", "replicas: 1")
    r = check(one, one.replace("memory: 128Mi", "memory: 256Mi"))
    assert r.ok and "멈출 수 있음" in r.impact[0], r.impact
