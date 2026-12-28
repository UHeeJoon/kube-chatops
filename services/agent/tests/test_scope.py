import pytest

from app import scope as scope_mod
from app.scope import AgentScope, check, configure, note, note_bot, promql_outside, usable, with_default

DEMO = AgentScope(namespaces=["demo"], logs=["demo"], metrics=["demo"], limit="demo")
NOLOGS = AgentScope(namespaces=["shop"], logs=[], metrics=[])
EMPTY = AgentScope()


@pytest.fixture(autouse=True)
def site():
    configure("demo", "demo", "demo")
    yield
    configure()


def test_without_site_values():
    """설치 값이 없으면 namespace 를 꼭 적어야 하고, 대상이 정해지지 않은 도구는 봇도 쓰지 못한다."""
    configure()
    assert "지정하세요" in check("k8s__get_pod_status", {}, DEMO)
    assert check("k8s__get_pod_status", {"namespace": "demo"}, DEMO) is None
    for tool in scope_mod.FIXED:
        assert not usable(tool, DEMO, bot=True)
        assert check(tool, {}, DEMO, bot=True) is not None


def test_default_namespace_is_sent_to_the_server():
    """검사한 네임스페이스와 서버가 읽는 네임스페이스가 다르면 범위 밖을 읽는다."""
    assert with_default("loki__search_logs", {"minutes": 5}) == {"minutes": 5, "namespace": "demo"}
    assert with_default("loki__search_logs", {"namespace": "shop"}) == {"namespace": "shop"}
    assert with_default("prometheus__list_firing_alerts", {}) == {}
    configure()
    assert with_default("loki__search_logs", {}) == {}


def test_bot_note_without_kubescope():
    assert "KubeScope" in note_bot(DEMO) and "KubeScope" not in note_bot(DEMO, kubescope=False)


def test_namespace_args():
    assert check("k8s__get_pod_status", {"namespace": "demo"}, DEMO) is None
    assert check("k8s__get_pod_status", {}, DEMO) is None  # 기본값 demo
    assert "권한이 없어" in check("k8s__get_pod_status", {"namespace": "kube-system"}, DEMO)
    assert "로그" in check("loki__search_logs", {"namespace": "shop"}, NOLOGS)
    assert check("k8s__get_events", {"namespace": "shop"}, NOLOGS) is None


def test_fixed_and_unknown_tools():
    assert check("loki__security_events", {}, DEMO) is None
    assert check("loki__security_events", {}, NOLOGS) is not None
    # 보안 도구는 namespace 를 받는다: 묻는 사람이 로그를 볼 수 있는 곳만 (demo 고정이 아니다)
    shop = AgentScope(namespaces=["shop"], logs=["shop"], metrics=[])
    assert check("loki__security_events", {"namespace": "shop"}, shop) is None
    assert check("loki__runtime_judgements", {"namespace": "shop"}, shop) is None
    assert "권한이 없어" in check("loki__security_events", {"namespace": "kube-system"}, DEMO)
    assert check("loki__runtime_judgements", {}, shop) is not None  # 생략하면 demo
    assert check("anomaly__detect_anomalies", {}, NOLOGS) is not None
    assert check("runbook__similar_incidents", {"query": "x"}, DEMO) is None  # 서버가 namespaces 로 거른다 (Toolbox 가 덮어씀)
    assert check("runbook__recent_incidents", {}, EMPTY) is not None
    assert check("runbook__search_runbooks", {"query": "x"}, EMPTY) is None
    assert check("kubescope__list_resources", {}, EMPTY) is None  # KubeScope 는 위임 토큰이 거른다
    assert check("newserver__anything", {}, DEMO) is not None
    assert check("prometheus__list_firing_alerts", {}, DEMO) is not None
    assert check("prometheus__list_firing_alerts", {"namespace": "demo"}, DEMO) is None
    # 알림 규칙도 같은 규칙: 위임이면 namespace 필수, 범위 안만
    assert check("prometheus__get_alert_rule", {"name": "X"}, DEMO) is not None
    assert check("prometheus__get_alert_rule", {"name": "X", "namespace": "demo"}, DEMO) is None
    assert check("prometheus__get_alert_rule", {"name": "X", "namespace": "sapari"}, DEMO) is not None


def test_usable_hides_tools():
    assert not usable("loki__search_logs", NOLOGS)
    assert usable("k8s__get_events", NOLOGS)
    assert not usable("k8s__get_events", EMPTY)
    assert usable("runbook__search_runbooks", EMPTY)
    assert usable("runbook__similar_incidents", DEMO) and usable("runbook__recent_incidents", DEMO) and usable("runbook__get_document", DEMO)
    assert not usable("runbook__recent_incidents", EMPTY)


def test_promql():
    ok = ['sum by (pod) (rate(http_requests_total{namespace="demo"}[5m]))',
          'rate(container_cpu_usage_seconds_total{namespace="demo", pod=~"web-.*"}[5m]) / on (pod) kube_pod_container_resource_limits{namespace="demo"}',
          'histogram_quantile(0.95, sum by (le) (rate(x_bucket{namespace="demo"}[5m])))',
          'max_over_time(up{namespace="demo"}[1h] offset 1h) > 0']
    for q in ok:
        assert promql_outside(q, ["demo"]) is None, q
    bad = ['up', 'sum(rate(http_requests_total[5m]))', 'up{namespace=~"demo|kube-system"}', 'up{namespace!="demo"}',
           'up{namespace="kube-system"}', 'up{namespace="demo"} or up', 'up{job="x"}', '{__name__="up"}',
           'up{namespace="demo",namespace="x"}', '']
    for q in bad:
        assert promql_outside(q, ["demo"]) is not None, q
    assert promql_outside('up{namespace="demo"}', []) is not None


def test_promql_hubble():
    # 12-04: 프롬프트가 안내하는 Hubble 조회(source_namespace)가 "namespace= 조건이 없다" 로 거절됐다
    ok = ['sum by (source_workload, destination_namespace) (increase(hubble_drop_total{source_namespace="demo"}[6h]))',
          'sum by (port) (increase(hubble_port_distribution_total{destination_namespace="demo"}[15m]))',
          'increase(hubble_drop_total{source_namespace="demo", destination_namespace="demo"}[1h])',
          'sum by (destination, port, verdict) (increase(hubble_flows_to_world_total{source="demo"}[6h]))']
    for q in ok:
        assert promql_outside(q, ["demo"]) is None, q
    bad = ['hubble_drop_total{namespace="demo"}',  # Hubble 파드의 라벨: 흐름을 고르지 못한다
           'hubble_drop_total{source_namespace="kube-system"}', 'hubble_drop_total{source_namespace=~".*"}',
           'hubble_drop_total{source_namespace="demo", destination_namespace="kube-system"}',
           'hubble_drop_total{destination_namespace!="demo", source_namespace="demo"}',
           'hubble_flows_to_world_total{source=~".*", namespace="demo"}', 'hubble_flows_to_world_total{source="kube-system"}',
           'up{source="demo"}', 'hubble_drop_total']
    for q in bad:
        assert promql_outside(q, ["demo"]) is not None, q
    assert promql_outside('hubble_drop_total{source_namespace="demo", destination_namespace="kube-system"}', ["demo", "kube-system"]) is None


def test_toolbox_blocks_before_calling(monkeypatch):
    import asyncio

    import pytest

    for mod in ("mcp", "httpx2", "opentelemetry", "pydantic_settings"):  # CI 의 가벼운 환경에는 없다 (범위 검사 자체는 위에서 본다)
        pytest.importorskip(mod)
    for k in ("API_TOKEN", "ANTHROPIC_API_KEY", "PG_PASSWORD"):
        monkeypatch.setenv(k, "x" * 40)

    from app.scope import Delegation
    import importlib.util
    import pathlib

    # test_safety 가 app.toolbox 를 빈 모듈로 바꿔 두므로 실제 파일을 다른 이름으로 읽는다
    spec = importlib.util.spec_from_file_location("app.toolbox_real", pathlib.Path(__file__).parent.parent / "app" / "toolbox.py")
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    Toolbox = real.Toolbox

    class Boom:
        async def call_tool(self, *a, **k):  # 범위 밖이면 여기까지 오면 안 된다
            raise AssertionError("called")

    tb = Toolbox(Delegation(scope=DEMO))
    tb._clients["k8s"] = Boom()
    text, err = asyncio.run(tb.call("k8s__get_pod_status", {"namespace": "kube-system"}))
    assert err and "권한이 없어" in text and tb.denied == ["k8s__get_pod_status"]


def test_snapshot_reads_alert_namespace():
    """사건 타임라인의 보안 기록은 알림이 가리키는 네임스페이스로 읽는다."""
    import asyncio

    from app.incidents import snapshot

    class FakeToolbox:
        tools = [{"name": n} for n in ("loki__waf_blocks", "loki__security_events", "loki__runtime_judgements")]
        calls: list = []

        async def call(self, name, args):
            self.calls.append((name, args))
            return "{}", False

    tb = FakeToolbox()
    asyncio.run(snapshot(tb, {"alerts": [{"labels": {"alertname": "X", "namespace": "shop"}}]}))
    got = {n: a.get("namespace") for n, a in tb.calls}
    assert got == {"loki__waf_blocks": None, "loki__security_events": "shop", "loki__runtime_judgements": "shop"}


def test_namespaced_matches_scope():
    """prefetch 가 namespace 를 채우는 도구 목록은 scope 의 BY_ARG 와 같아야 한다."""
    from app.prefetch import NAMESPACED, with_namespace
    from app.scope import BY_ARG

    assert NAMESPACED == set(BY_ARG)
    assert with_namespace("loki__security_events", {"minutes": 30}, {"namespace": "shop"}) == {"minutes": 30, "namespace": "shop"}
    assert with_namespace("loki__security_events", {"namespace": "demo"}, {"namespace": "shop"}) == {"namespace": "demo"}
    assert with_namespace("loki__waf_blocks", {}, {"namespace": "shop"}) == {}
    assert with_namespace("loki__security_events", {}, {}) == {}


def test_bot_scope():
    from app.scope import bot_scope, note_bot

    s = bot_scope(" demo , mlops,")
    assert s.namespaces == s.logs == s.metrics == ["demo", "mlops"] and not s.cluster
    assert check("k8s__get_pod_status", {"namespace": "monitoring"}, s, bot=True)  # 범위 밖 리소스는 봇도 막는다
    assert check("k8s__get_pod_status", {}, s, bot=True) is None  # namespace 생략 = demo
    assert check("loki__search_logs", {"namespace": "monitoring"}, s, bot=True)
    # 사건 기록과 울리는 알림은 봇의 것 (Slack 채널에도 올라감): 범위로 거르지 않는다
    assert check("runbook__recent_incidents", {}, s, bot=True) is None
    assert check("prometheus__list_firing_alerts", {"namespace": "mlops"}, s, bot=True) is None
    assert check("prometheus__list_firing_alerts", {}, s, bot=True) is None
    assert check("prometheus__get_alert_rule", {"name": "X"}, s, bot=True) is None
    assert check("prometheus__list_firing_alerts", {}, s) is not None  # 위임이면 namespace 필수 (그대로)
    assert usable("runbook__similar_incidents", bot_scope(""), bot=True)
    assert not usable("k8s__get_events", bot_scope(""), bot=True)
    assert check("nope__tool", {}, s, bot=True)  # 모르는 도구는 막는다
    assert "/kube 연결" in note_bot(s) and "demo, mlops" in note_bot(s)


def test_note_names_bound_namespaces():
    bound = note(AgentScope(namespaces=["demo", "demo-2"], limit="demo,demo-2"))
    assert "demo, demo-2 네임스페이스에 묶여" in bound and "넓힐지" in bound
    assert "묶여" not in note(AgentScope(namespaces=["demo"]))
