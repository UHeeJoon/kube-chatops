"""KubeScope 에서 온 질문의 조회 범위: 챗봇은 묻는 사람의 권한을 넘지 않는다.

KubeScope 가 질문마다 넘기는 delegation = {token, scope}.
- token: 묻는 사람 이름의 15분짜리 KubeScope 토큰. KubeScope MCP 는 이 토큰으로만 부른다 (KubeScope 가 권한을 거른다).
- scope: 다른 도구(쿠버네티스, 로그, 지표)에서 지킬 범위. 묻는 사람이 그 네임스페이스를 볼 수 있는 곳만 들어 있다.

여기의 검사는 도구를 부르기 직전에 한다. LLM 은 Toolbox.call 을 거치지 않고는 아무것도 조회할 수 없으므로,
프롬프트로 부탁하는 것과 달리 모델이 무엇을 쓰든 범위 밖은 나가지 않는다. 모르는 도구와 모르는 모양은 막는다.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, SecretStr


class AgentScope(BaseModel):
    namespaces: list[str] = Field(default_factory=list)  # 리소스·이벤트를 볼 수 있는 곳
    logs: list[str] = Field(default_factory=list)  # 로그(보안 이벤트 포함)를 볼 수 있는 곳
    metrics: list[str] = Field(default_factory=list)  # 지표를 볼 수 있는 곳
    cluster: bool = False
    limit: str = ""  # 질문방·네임스페이스에 묶인 채널이면 그 네임스페이스 (쉼표로 이은 여럿)


class Delegation(BaseModel):
    token: SecretStr | None = None
    scope: AgentScope = Field(default_factory=AgentScope)


# 모델이 namespace 를 생략했을 때 채워 넣는 값 (configure). 비어 있으면 지정하라고 돌려준다.
_default_namespace = ""
# 네임스페이스를 받지 않고 정해진 네임스페이스만 읽는 도구 → (범위 종류, 그 네임스페이스). 빈 값이면 아무도 쓰지 못한다.
FIXED = {
    "loki__waf_blocks": ("logs", ""),
    "anomaly__detect_anomalies": ("metrics", ""),
}


def configure(default_namespace: str = "", waf_namespace: str = "", anomaly_namespace: str = "") -> None:
    """설치 값(config.Settings)으로 뜰 때 한 번 정한다."""
    global _default_namespace
    _default_namespace = default_namespace.strip()
    FIXED["loki__waf_blocks"] = ("logs", waf_namespace.strip())
    FIXED["anomaly__detect_anomalies"] = ("metrics", anomaly_namespace.strip())


def with_default(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """생략된 namespace 를 채운다. 검사한 값과 서버가 쓰는 값이 같아야 하므로 서버의 기본값에 맡기지 않는다."""
    if name in BY_ARG and not args.get("namespace") and _default_namespace:
        return {**args, "namespace": _default_namespace}
    return args


BY_ARG = {
    "k8s__get_pod_status": "namespaces",
    "k8s__get_events": "namespaces",
    "k8s__describe_deployment": "namespaces",
    "k8s__rollout_history": "namespaces",
    "loki__search_logs": "logs",
    "loki__error_summary": "logs",
    "loki__security_events": "logs",
    "loki__runtime_judgements": "logs",
}
# 범위와 관계없는 것: 일반 런북 문서.
FREE = {"runbook__search_runbooks"}
# 지난 사건 기록. 다른 네임스페이스의 사건이 섞이지 않게 Toolbox 가 인자 namespaces 를 묻는 사람의 범위로 덮어쓴다 (모델이 무엇을 넣든).
# 12-04 까지는 통째로 막았는데, 프롬프트는 "지난 일은 사건 기록으로 답하라" 고 해서 KubeScope 질문에서 "사건 기록 도구가 없다" 는 답이 나왔다.
INCIDENT = {"runbook__similar_incidents", "runbook__recent_incidents", "runbook__incident_lookup", "runbook__get_document"}
# 알림 목록과 알림 규칙. 봇 권한이면 mcp-observe 가 거른 그대로, 위임이면 namespace 를 묻는 사람의 범위 안으로.
ALERT_TOOLS = {"prometheus__list_firing_alerts", "prometheus__get_alert_rule"}
# Hubble 지표는 namespace 라벨이 Hubble 파드의 것이다. 흐름의 네임스페이스는 이 라벨들에 있다 (프롬프트가 안내하는 조회도 이 모양).
NS_LABELS = ("namespace", "source_namespace", "destination_namespace")


def bot_scope(namespaces: str) -> AgentScope:
    """묻는 사람의 권한을 모를 때(Slack 계정 미연결, 알림 조사)의 범위. 설정 BOT_NAMESPACES."""
    ns = [n.strip() for n in namespaces.split(",") if n.strip()]
    return AgentScope(namespaces=ns, logs=list(ns), metrics=list(ns))


def usable(name: str, scope: AgentScope, bot: bool = False) -> bool:
    """도구 목록에서 남길지. 범위 안에서 한 번도 쓸 수 없는 도구는 모델에게 보이지 않는다."""
    server = name.partition("__")[0]
    if server == "kubescope" or name in FREE:
        return True
    if bot and (name in INCIDENT or name in ALERT_TOOLS):
        return True
    if name in INCIDENT:
        return bool(scope.namespaces)
    if name in FIXED:
        kind, ns = FIXED[name]
        return ns in getattr(scope, kind)
    if name in BY_ARG:
        return bool(getattr(scope, BY_ARG[name]))
    if name in ("prometheus__query_instant", "prometheus__query_range"):
        return bool(scope.metrics)
    if name in ALERT_TOOLS:
        return bool(scope.namespaces)
    return False


def check(name: str, args: dict[str, Any], scope: AgentScope, bot: bool = False) -> str | None:
    """범위 밖이면 모델에게 돌려줄 이유, 괜찮으면 None.
    bot: 봇 권한. 사건 기록과 울리는 알림 목록은 봇의 것이고 Slack 채널에도 올라가므로 범위로 거르지 않는다."""
    server = name.partition("__")[0]
    if server == "kubescope" or name in FREE:
        return None
    if bot and (name in INCIDENT or name in ALERT_TOOLS):  # 알림이 뜨는 곳은 mcp-observe 가 정한다 (ALERT_NAMESPACES)
        return None
    if name in INCIDENT:
        return None if scope.namespaces else "묻는 사람은 사건 기록을 볼 수 있는 네임스페이스가 없습니다."
    if name in FIXED:
        kind, ns = FIXED[name]
        return None if ns in getattr(scope, kind) else _deny(ns, kind)
    if name in BY_ARG:
        kind = BY_ARG[name]
        ns = str(with_default(name, args).get("namespace") or "")
        if not ns:
            return "namespace 를 지정하세요. 볼 수 있는 곳: " + _list(getattr(scope, kind))
        return None if ns in getattr(scope, kind) else _deny(ns, kind)
    if name in ("prometheus__query_instant", "prometheus__query_range"):
        return promql_outside(str(args.get("query") or ""), scope.metrics)
    if name in ALERT_TOOLS:
        ns = args.get("namespace")
        if not ns:
            return "묻는 사람의 권한으로는 namespace 를 지정해야 합니다. 볼 수 있는 곳: " + _list(scope.namespaces)
        return None if ns in scope.namespaces else _deny(str(ns), "namespaces")
    return "이 질문에서는 쓸 수 없는 도구입니다 (묻는 사람의 권한 범위 밖)."


_WHAT = {"namespaces": "리소스", "logs": "로그", "metrics": "지표"}


def _list(v: list[str]) -> str:
    return ", ".join(v) if v else "(없음)"


def _deny(ns: str, kind: str) -> str:
    return f"묻는 사람은 '{ns}' 네임스페이스의 {_WHAT[kind]}를 볼 권한이 없어 조회하지 않았습니다. 이 범위 밖은 볼 수 없다고 답하세요."


# ── PromQL: 모든 선택자가 허용된 네임스페이스 하나를 정확히(=) 가리켜야 한다 ─────────────────────────

_KEYWORDS = {"by", "without", "on", "ignoring", "group_left", "group_right", "bool", "offset", "and", "or", "unless", "inf", "nan", "atan2", "start", "end"}
_GROUPING = {"by", "without", "on", "ignoring", "group_left", "group_right"}
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`|\[[^\]]*\]|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[A-Za-z]*|[A-Za-z_:][A-Za-z0-9_:.]*|\{|\}|\(|\)|,|=~|!~|!=|==|=|[^\s]')
_NS_EXACT = re.compile(r'(?:^|[{,])\s*(?:source_|destination_)?namespace\s*=\s*"([^"]*)"\s*(?=,|\})')
_FLOW_EXACT = re.compile(r'(?:^|[{,])\s*(?:source_|destination_)namespace\s*=\s*"([^"]*)"\s*(?=,|\})')
# hubble_flows_to_world_total 은 출발 네임스페이스가 source 라벨에 있다
_SOURCE_EXACT = re.compile(r'(?:^|[{,])\s*source\s*=\s*"([^"]*)"\s*(?=,|\})')


def promql_outside(query: str, allowed: list[str]) -> str | None:
    """PromQL 이 allowed 밖을 읽을 수 있으면 그 이유. 이름만 있는 선택자, 정규식·부정 namespace 조건은 막는다."""
    if not query.strip():
        return "query 가 비었습니다."
    if not allowed:
        return "묻는 사람은 지표를 볼 수 있는 네임스페이스가 없습니다."
    tokens = _TOKEN.findall(query)
    selectors = 0
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "{":  # 선택자의 조건 묶음
            j = i
            while j < len(tokens) and tokens[j] != "}":
                j += 1
            block = "".join(tokens[i : j + 1])
            found = _NS_EXACT.findall(block)
            metric = tokens[i - 1] if i > 0 else ""
            hubble = metric.startswith("hubble_")
            to_world = metric.startswith("hubble_flows_to_world")
            if to_world:
                found += _SOURCE_EXACT.findall(block)
            # 흐름 지표는 출발·도착 둘 다 적을 수 있다 (demo → kube-system). 적은 것은 모두 볼 수 있는 곳이어야 한다.
            if not found or re.search(r"namespace\s*(=~|!~|!=)", block) or (to_world and re.search(r"(?:^|[{,])\s*source\s*(=~|!~|!=)", block)):
                return ('PromQL 의 모든 선택자에 namespace="<볼 수 있는 곳>" 조건이 있어야 합니다 (Hubble 지표는 source_namespace 또는 destination_namespace, '
                        '정규식·부정은 안 됨). 볼 수 있는 곳: ' + _list(allowed))
            # Hubble 지표의 namespace 라벨은 Hubble 파드의 것이다. 그것만으로는 흐름을 고르지 못해 모든 네임스페이스의 흐름이 보인다.
            if hubble and not (_FLOW_EXACT.search(block) or (to_world and _SOURCE_EXACT.search(block))):
                return ('Hubble 지표는 source_namespace="<볼 수 있는 곳>" 또는 destination_namespace 로 조회하세요 '
                        '(hubble_flows_to_world_total 은 source). namespace 라벨은 Hubble 파드의 것입니다. 볼 수 있는 곳: ' + _list(allowed))
            outside = [v for v in found if v not in allowed]
            if outside:
                return _deny(outside[0], "metrics")
            selectors += 1
            i = j + 1
            continue
        if re.fullmatch(r"[A-Za-z_:][A-Za-z0-9_:.]*", t):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            low = t.lower()
            if low in _GROUPING and nxt == "(":  # by (pod, namespace) 같은 라벨 목록은 건너뛴다
                depth, i = 0, i + 1
                while i < len(tokens):
                    depth += tokens[i] == "("
                    depth -= tokens[i] == ")"
                    i += 1
                    if depth == 0:
                        break
                continue
            if nxt == "(" or low in _KEYWORDS or nxt.lower() in _GROUPING:  # 함수·키워드, sum by (..) (..) 같은 집계
                i += 1
                continue
            if nxt != "{":  # 조건 없는 지표 이름: 모든 네임스페이스를 읽는다
                return f"지표 '{t}' 에 namespace 조건이 없습니다. 볼 수 있는 곳: " + _list(allowed)
        i += 1
    if selectors == 0:
        return "선택자가 없는 쿼리입니다."
    return None


def note_bot(scope: AgentScope, kubescope: bool = True) -> str:
    """봇 권한으로 묻는 질문 앞에 붙인다. 범위 밖이 필요하면 계정 연결을 안내하게 한다."""
    if not kubescope:
        return f"[조회 범위 — 리소스·로그·지표: {_list(scope.namespaces)}. 범위 밖은 조회하지 말고, 필요하면 이 챗봇이 볼 수 없는 곳이라고 답한다.]"
    return (f"[조회 범위 — 봇 권한 (묻는 사람의 Slack 계정이 KubeScope 에 연결되지 않음). 리소스·로그·지표: {_list(scope.namespaces)}. "
            "범위 밖이 필요하면 볼 권한이 없다고 답하고, Slack 에서 `/kube 연결` 로 KubeScope 계정을 연결하면 본인 권한으로 조회할 수 있다고 안내한다.]")


def note(scope: AgentScope) -> str:
    """질문 앞에 붙여 모델이 범위를 알고 시작하게 한다 (강제는 check 가 한다)."""
    if scope.limit:
        only = ", ".join(n.strip() for n in scope.limit.split(",") if n.strip())
        return (f"[조회 범위 — 이 대화는 {only} 네임스페이스에 묶여 있다 (묻는 사람의 권한 가운데 그 안만). "
                f"리소스: {_list(scope.namespaces)} · 로그: {_list(scope.logs)} · 지표: {_list(scope.metrics)}. "
                "범위 밖은 조회하지 말고, 필요하면 이 대화에서는 볼 수 없다고 답한다. "
                "KubeScope 채널에서 그 네임스페이스 이름을 넣어 다시 물으면 본인 권한으로 넓힐지 고를 수 있다고 안내한다.]")
    return (f"[조회 범위 — 묻는 사람의 권한. 리소스: {_list(scope.namespaces)} · 로그: {_list(scope.logs)} · 지표: {_list(scope.metrics)}. "
            "범위 밖은 조회하지 말고, 필요하면 볼 권한이 없다고 답한다.]")
