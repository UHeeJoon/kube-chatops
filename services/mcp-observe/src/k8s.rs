//! 쿠버네티스 도구: get_pod_status, get_events, describe_deployment, rollout_history (`/k8s/mcp`).
//!
//! 권한: 허용한 네임스페이스마다 Role(get/list: pods, events, deployments, replicasets) 만. secrets 는 권한 자체가 없다.
//! 코드에서도 ALLOWED_NAMESPACES 밖은 거절한다 (권한과 코드 이중 제한).
//!
//! k8s-openapi 의 전체 타입(managedFields 등 수백 필드) 대신 필요한 필드만 가진 구조체로 응답을 빌려 읽는다.
//! 모르는 필드는 할당 없이 건너뛴다. kube 는 인증·TLS·토큰 갱신에만 쓴다.

use std::sync::Arc;

use bytes::Bytes;
use chrono::{DateTime, Utc};
use http::{Request, StatusCode};
use http_body_util::{BodyExt, LengthLimitError, Limited};
use regex::Regex;
use rmcp::handler::server::router::tool::ToolRouter;
use rmcp::handler::server::wrapper::Parameters;
use rmcp::model::{ServerCapabilities, ServerConfig};
use rmcp::{ServerHandler, schemars, tool, tool_handler, tool_router};
use serde::de::IgnoredAny;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::common::{
    MAX_BODY_BYTES, Metrics, Scope, Text, ToolError, ToolResult, cut, default_namespace, instrumented, opt_str, parse, to_json,
    to_json_rows, too_big,
};

pub const TOOLS: [&str; 4] = ["get_pod_status", "get_events", "describe_deployment", "rollout_history"];

struct Inner {
    client: kube::Client,
    scope: Scope,
    metrics: Arc<Metrics>,
    /// 리소스 이름 (DNS subdomain). 이름은 경로와 선택자에 들어가므로 쉼표·등호·슬래시를 막는다
    name: Regex,
    label_selector: Regex,
}

#[derive(Clone)]
pub struct K8s {
    inner: Arc<Inner>,
    tool_router: ToolRouter<Self>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct PodArgs {
    /// 네임스페이스 (생략하면 서버에 정한 기본값)
    #[serde(default = "default_namespace")]
    pub namespace: String,
    /// 예: app.kubernetes.io/name=web
    #[serde(default)]
    pub label_selector: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct EventArgs {
    /// 네임스페이스 (생략하면 서버에 정한 기본값)
    #[serde(default = "default_namespace")]
    pub namespace: String,
    /// 최근 몇 분 (1~1440, 기본 60)
    #[serde(default = "sixty", deserialize_with = "crate::common::lax_i64")]
    #[schemars(with = "i64")]
    pub minutes: i64,
    /// 이 리소스의 이벤트만 (예: 파드 이름)
    #[serde(default)]
    pub object_name: Option<String>,
    /// Warning 만
    #[serde(default)]
    pub warnings_only: bool,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct DeploymentArgs {
    /// Deployment 이름
    pub name: String,
    /// 네임스페이스 (생략하면 서버에 정한 기본값)
    #[serde(default = "default_namespace")]
    pub namespace: String,
}

fn sixty() -> i64 {
    60
}

// ---------- 읽는 모양 (필요한 필드만) ----------

#[derive(Deserialize)]
struct List<T> {
    #[serde(default = "Vec::new")]
    items: Vec<T>,
    #[serde(default)]
    metadata: ListMeta,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct ListMeta {
    /// 뒤에 더 있을 때 몇 개인지 (API 서버가 어림한 수)
    #[serde(default)]
    remaining_item_count: Option<i64>,
    /// 있는지만 본다: 비어 있지 않으면 목록이 잘렸다
    #[serde(default, rename = "continue")]
    more: Option<String>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct Meta<'a> {
    #[serde(borrow, default)]
    name: Text<'a>,
    #[serde(borrow, default)]
    creation_timestamp: Option<Text<'a>>,
    #[serde(borrow, default)]
    labels: Option<Labels<'a>>,
    #[serde(borrow, default)]
    annotations: Option<Annotations<'a>>,
    #[serde(borrow, default)]
    owner_references: Vec<Owner<'a>>,
}

#[derive(Deserialize)]
struct Labels<'a> {
    #[serde(borrow, default, rename = "security.kube-chatops/quarantine")]
    quarantine: Option<Text<'a>>,
}

#[derive(Deserialize)]
struct Annotations<'a> {
    #[serde(borrow, default, rename = "deployment.kubernetes.io/revision")]
    revision: Option<Text<'a>>,
    #[serde(borrow, default, rename = "kubernetes.io/change-cause")]
    change_cause: Option<Text<'a>>,
}

#[derive(Deserialize)]
struct Owner<'a> {
    #[serde(borrow, default)]
    kind: Text<'a>,
    #[serde(borrow, default)]
    name: Text<'a>,
}

#[derive(Deserialize)]
struct Pod<'a> {
    #[serde(borrow, default)]
    metadata: Meta<'a>,
    #[serde(borrow, default)]
    spec: PodSpec<'a>,
    #[serde(borrow, default)]
    status: PodStatus<'a>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct PodSpec<'a> {
    #[serde(borrow, default)]
    node_name: Option<Text<'a>>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct PodStatus<'a> {
    #[serde(borrow, default)]
    phase: Option<Text<'a>>,
    #[serde(borrow, default)]
    conditions: Vec<Condition<'a>>,
    #[serde(borrow, default)]
    container_statuses: Vec<ContainerStatus<'a>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Condition<'a> {
    #[serde(borrow, default, rename = "type")]
    kind: Text<'a>,
    #[serde(borrow, default)]
    status: Text<'a>,
    #[serde(borrow, default)]
    reason: Option<Text<'a>>,
    #[serde(borrow, default)]
    message: Option<Text<'a>>,
    #[serde(borrow, default)]
    last_update_time: Option<Text<'a>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct ContainerStatus<'a> {
    #[serde(borrow, default)]
    name: Text<'a>,
    #[serde(default)]
    ready: bool,
    #[serde(default)]
    restart_count: i64,
    #[serde(borrow, default)]
    image: Text<'a>,
    #[serde(borrow, default)]
    state: Option<State<'a>>,
    #[serde(borrow, default)]
    last_state: Option<State<'a>>,
}

#[derive(Deserialize)]
struct State<'a> {
    #[serde(borrow, default)]
    waiting: Option<Waiting<'a>>,
    #[serde(borrow, default)]
    terminated: Option<Terminated<'a>>,
}

#[derive(Deserialize)]
struct Waiting<'a> {
    #[serde(borrow, default)]
    reason: Option<Text<'a>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Terminated<'a> {
    #[serde(borrow, default)]
    reason: Option<Text<'a>>,
    #[serde(default)]
    exit_code: Option<i64>,
    #[serde(borrow, default)]
    finished_at: Option<Text<'a>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Event<'a> {
    #[serde(borrow, default)]
    metadata: Meta<'a>,
    #[serde(borrow, default)]
    last_timestamp: Option<Text<'a>>,
    #[serde(borrow, default)]
    event_time: Option<Text<'a>>,
    #[serde(borrow, default, rename = "type")]
    kind: Option<Text<'a>>,
    #[serde(borrow, default)]
    reason: Option<Text<'a>>,
    #[serde(borrow, default)]
    involved_object: ObjectRef<'a>,
    #[serde(default)]
    count: Option<i64>,
    #[serde(borrow, default)]
    message: Option<Text<'a>>,
}

#[derive(Deserialize, Default)]
struct ObjectRef<'a> {
    #[serde(borrow, default)]
    kind: Option<Text<'a>>,
    #[serde(borrow, default)]
    name: Option<Text<'a>>,
}

#[derive(Deserialize)]
struct Deployment<'a> {
    #[serde(borrow, default)]
    metadata: Meta<'a>,
    #[serde(borrow, default)]
    spec: DeploymentSpec<'a>,
    #[serde(borrow, default)]
    status: DeploymentStatus<'a>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct DeploymentSpec<'a> {
    #[serde(default)]
    replicas: Option<i64>,
    #[serde(borrow, default)]
    strategy: Option<Strategy<'a>>,
    #[serde(borrow, default)]
    selector: Selector<'a>,
    #[serde(borrow, default)]
    template: Template<'a>,
}

#[derive(Deserialize)]
struct Strategy<'a> {
    #[serde(borrow, default, rename = "type")]
    kind: Option<Text<'a>>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct Selector<'a> {
    #[serde(borrow, default)]
    match_labels: Option<&'a RawValue>,
}

#[derive(Deserialize, Default)]
struct Template<'a> {
    #[serde(borrow, default)]
    spec: TemplateSpec<'a>,
}

#[derive(Deserialize, Default)]
struct TemplateSpec<'a> {
    #[serde(borrow, default)]
    containers: Vec<Container<'a>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Container<'a> {
    #[serde(borrow, default)]
    name: Text<'a>,
    #[serde(borrow, default)]
    image: Text<'a>,
    #[serde(borrow, default)]
    resources: Option<Resources<'a>>,
    #[serde(borrow, default)]
    env: Vec<EnvVar<'a>>,
    /// 있는지만 본다 (내용은 읽지 않고 건너뛴다)
    #[serde(default)]
    readiness_probe: Option<IgnoredAny>,
    #[serde(default)]
    liveness_probe: Option<IgnoredAny>,
}

#[derive(Deserialize)]
struct Resources<'a> {
    #[serde(borrow, default)]
    requests: Option<&'a RawValue>,
    #[serde(borrow, default)]
    limits: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct EnvVar<'a> {
    #[serde(borrow, default)]
    name: Text<'a>,
}

#[derive(Deserialize, Default)]
#[serde(rename_all = "camelCase")]
struct DeploymentStatus<'a> {
    #[serde(default)]
    ready_replicas: Option<i64>,
    #[serde(default)]
    updated_replicas: Option<i64>,
    #[serde(default)]
    available_replicas: Option<i64>,
    #[serde(default)]
    unavailable_replicas: Option<i64>,
    #[serde(borrow, default)]
    conditions: Vec<Condition<'a>>,
}

#[derive(Deserialize)]
struct ReplicaSet<'a> {
    #[serde(borrow, default)]
    metadata: Meta<'a>,
    #[serde(borrow, default)]
    spec: ReplicaSetSpec<'a>,
    #[serde(default)]
    status: ReplicaSetStatus,
}

#[derive(Deserialize, Default)]
struct ReplicaSetSpec<'a> {
    #[serde(borrow, default)]
    template: Template<'a>,
}

#[derive(Deserialize, Default)]
struct ReplicaSetStatus {
    #[serde(default)]
    replicas: Option<i64>,
}

// ---------- 내보내는 모양 ----------

#[derive(Serialize)]
struct PodRow<'a> {
    name: &'a str,
    phase: Option<&'a str>,
    node: Option<&'a str>,
    age: Option<String>,
    ready: String,
    restarts: i64,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    quarantined: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    containers: Option<Vec<ContainerRow<'a>>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    conditions: Option<Vec<ConditionRow<'a>>>,
}

#[derive(Serialize)]
struct ContainerRow<'a> {
    name: &'a str,
    ready: bool,
    restarts: i64,
    image: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    waiting: Option<Option<&'a str>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    terminated: Option<Option<&'a str>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    last_terminated: Option<LastTerminated<'a>>,
}

#[derive(Serialize)]
struct LastTerminated<'a> {
    reason: Option<&'a str>,
    exit_code: Option<i64>,
    finished: Option<&'a str>,
}

#[derive(Serialize)]
struct ConditionRow<'a> {
    #[serde(rename = "type")]
    kind: &'a str,
    status: &'a str,
    reason: Option<&'a str>,
}

#[derive(Serialize)]
struct EventRow<'a> {
    last: &'a str,
    #[serde(rename = "type")]
    kind: Option<&'a str>,
    reason: Option<&'a str>,
    object: String,
    count: Option<i64>,
    message: &'a str,
    #[serde(skip)]
    at: DateTime<Utc>,
}

#[derive(Serialize)]
struct RevisionRow<'a> {
    revision: i64,
    replicaset: &'a str,
    created: Option<&'a str>,
    age: Option<String>,
    replicas: i64,
    images: Vec<&'a str>,
    change_cause: Option<&'a str>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    reused: bool,
}

#[derive(Serialize)]
struct LastRollout<'a> {
    at: &'a str,
    age: Option<String>,
    reason: Option<&'a str>,
}

#[derive(Serialize)]
struct History<'a> {
    deployment: &'a str,
    current_revision: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    last_rollout: Option<LastRollout<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    note: Option<String>,
    history: Vec<RevisionRow<'a>>,
}

// ---------- 계산 ----------

fn parse_time(ts: &str) -> Option<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(ts).ok().map(|t| t.with_timezone(&Utc))
}

/// 1h5m, 3m20s 꼴.
fn age_since(ts: Option<&str>, now: DateTime<Utc>) -> Option<String> {
    let sec = (now - parse_time(ts?)?).num_seconds().max(0);
    Some(if sec >= 3600 { format!("{}h{}m", sec / 3600, sec % 3600 / 60) } else { format!("{}m{}s", sec / 60, sec % 60) })
}

/// 멀쩡한 파드(Running, 전부 준비됨, 재시작·종료 기록 없음)는 한 줄로 줄인다. 문제가 있는 파드만 컨테이너별로 자세히.
/// 파드 8개에 2,300자였고 대부분 멀쩡한 파드의 이미지 주소였다. 이미지·개정은 rollout_history 가 알려 준다.
fn pod_row<'a>(p: &'a Pod<'a>, now: DateTime<Utc>) -> PodRow<'a> {
    let statuses = &p.status.container_statuses;
    let last_term = |cs: &'a ContainerStatus<'a>| cs.last_state.as_ref().and_then(|s| s.terminated.as_ref());
    let not_true: Vec<ConditionRow> = p
        .status
        .conditions
        .iter()
        .filter(|c| c.status.as_str() != "True")
        .map(|c| ConditionRow { kind: c.kind.as_str(), status: c.status.as_str(), reason: opt_str(&c.reason) })
        .collect();
    let phase = opt_str(&p.status.phase);
    let healthy = phase == Some("Running")
        && !statuses.is_empty()
        && statuses.iter().all(|cs| cs.ready && cs.restart_count == 0 && last_term(cs).is_none())
        && not_true.is_empty();
    let quarantined = p.metadata.labels.as_ref().and_then(|l| opt_str(&l.quarantine)).is_some_and(|v| !v.is_empty());
    let mut row = PodRow {
        name: p.metadata.name.as_str(),
        phase,
        node: opt_str(&p.spec.node_name),
        age: age_since(opt_str(&p.metadata.creation_timestamp), now),
        ready: format!("{}/{}", statuses.iter().filter(|cs| cs.ready).count(), statuses.len()),
        restarts: statuses.iter().map(|cs| cs.restart_count).sum(),
        quarantined,
        containers: None,
        conditions: None,
    };
    if !healthy {
        row.containers = Some(
            statuses
                .iter()
                .map(|cs| {
                    let state = cs.state.as_ref();
                    ContainerRow {
                        name: cs.name.as_str(),
                        ready: cs.ready,
                        restarts: cs.restart_count,
                        image: cs.image.as_str(),
                        waiting: state.and_then(|s| s.waiting.as_ref()).map(|w| opt_str(&w.reason)),
                        terminated: state.and_then(|s| s.terminated.as_ref()).map(|t| opt_str(&t.reason)),
                        last_terminated: last_term(cs).map(|t| LastTerminated {
                            reason: opt_str(&t.reason),
                            exit_code: t.exit_code,
                            finished: opt_str(&t.finished_at),
                        }),
                    }
                })
                .collect(),
        );
        row.conditions = Some(not_true);
    }
    row
}

fn pods_json(body: &[u8], namespace: &str, now: DateTime<Utc>) -> ToolResult {
    let list: List<Pod> = parse(body, "쿠버네티스")?;
    let mut pods: Vec<PodRow> = list.items.iter().map(|p| pod_row(p, now)).collect();
    // 문제 있는 파드가 먼저. 길이 한도로 빠지는 것은 멀쩡한 파드의 한 줄이다
    pods.sort_by_key(|p| p.containers.is_none());
    let unhealthy = pods.iter().filter(|p| p.containers.is_some()).count();
    let mut head = serde_json::json!({ "namespace": namespace, "count": pods.len(), "unhealthy": unhealthy });
    if list.metadata.more.as_deref().is_some_and(|c| !c.is_empty())
        && let Some(o) = head.as_object_mut()
    {
        let rest = list.metadata.remaining_item_count.map_or_else(|| "더".to_owned(), |n| format!("{n}개 더"));
        o.insert("truncated".into(), format!("파드가 {rest} 있음. label_selector 로 좁혀 다시 조회").into());
    }
    to_json_rows(head, "pods", &pods)
}

fn events_json(body: &[u8], namespace: &str, minutes: i64, warnings_only: bool, now: DateTime<Utc>) -> ToolResult {
    let list: List<Event> = parse(body, "쿠버네티스")?;
    let since = now - chrono::Duration::minutes(minutes);
    let mut rows: Vec<EventRow> = Vec::new();
    for e in &list.items {
        let Some(last) = opt_str(&e.last_timestamp).or(opt_str(&e.event_time)).or(opt_str(&e.metadata.creation_timestamp)) else {
            continue;
        };
        let Some(at) = parse_time(last) else { continue };
        if at < since || (warnings_only && opt_str(&e.kind) != Some("Warning")) {
            continue;
        }
        rows.push(EventRow {
            last,
            kind: opt_str(&e.kind),
            reason: opt_str(&e.reason),
            object: format!("{}/{}", opt_str(&e.involved_object.kind).unwrap_or(""), opt_str(&e.involved_object.name).unwrap_or("")),
            count: e.count,
            message: cut(opt_str(&e.message).unwrap_or(""), 400),
            at,
        });
    }
    rows.sort_by_key(|a| std::cmp::Reverse(a.at));
    let count = rows.len();
    rows.truncate(50);
    let mut head = serde_json::json!({ "namespace": namespace, "minutes": minutes, "count": count, "shown": rows.len() });
    if minutes > 60
        && let Some(o) = head.as_object_mut()
    {
        // 기본값(--event-ttl 1h)이면 그 전의 이벤트는 이미 지워졌다
        let oldest = list.items.iter().filter_map(|e| opt_str(&e.last_timestamp).or(opt_str(&e.metadata.creation_timestamp))).min();
        o.insert("oldest_kept".into(), oldest.into());
        o.insert("note".into(), "쿠버네티스는 이벤트를 보통 1시간만 둔다. oldest_kept 앞의 일은 여기에 없다고 없었던 것이 아니다".into());
    }
    to_json_rows(head, "events", &rows)
}

fn deployment_json(body: &[u8], name: &str) -> ToolResult {
    let d: Deployment = parse(body, "쿠버네티스")?;
    let containers: Vec<serde_json::Value> = d
        .spec
        .template
        .spec
        .containers
        .iter()
        .map(|c| {
            serde_json::json!({
                "name": c.name, "image": c.image,
                "requests": c.resources.as_ref().and_then(|r| r.requests),
                "limits": c.resources.as_ref().and_then(|r| r.limits),
                // 값은 비밀일 수 있어 이름만
                "env_names": c.env.iter().map(|e| e.name.as_str()).collect::<Vec<_>>(),
                "readiness_probe": c.readiness_probe.is_some(), "liveness_probe": c.liveness_probe.is_some(),
            })
        })
        .collect();
    let s = &d.status;
    let conditions: Vec<serde_json::Value> = s
        .conditions
        .iter()
        .map(|c| {
            serde_json::json!({"type": c.kind, "status": c.status, "reason": c.reason, "message": c.message, "last_update": c.last_update_time})
        })
        .collect();
    to_json(&serde_json::json!({
        "name": name,
        "revision": d.metadata.annotations.as_ref().and_then(|a| opt_str(&a.revision)),
        "replicas": {
            "desired": d.spec.replicas, "ready": s.ready_replicas.unwrap_or(0), "updated": s.updated_replicas.unwrap_or(0),
            "available": s.available_replicas.unwrap_or(0), "unavailable": s.unavailable_replicas.unwrap_or(0),
        },
        "strategy": d.spec.strategy.as_ref().and_then(|st| opt_str(&st.kind)),
        "selector": d.spec.selector.match_labels,
        "containers": containers,
        "conditions": conditions,
    }))
}

/// Deployment 의 matchLabels → `k=v,k=v` (ReplicaSet 목록 선택자).
fn selector_of(d: &Deployment<'_>) -> Result<String, ToolError> {
    let Some(raw) = d.spec.selector.match_labels else {
        return Ok(String::new());
    };
    let labels: serde_json::Map<String, serde_json::Value> =
        serde_json::from_str(raw.get()).map_err(|e| ToolError::backend(format!("matchLabels 를 읽지 못함: {e}")))?;
    Ok(labels.iter().map(|(k, v)| format!("{k}={}", v.as_str().unwrap_or(""))).collect::<Vec<_>>().join(","))
}

fn history_json<'a>(d: &'a Deployment<'a>, rss: &'a List<ReplicaSet<'a>>, name: &'a str, now: DateTime<Utc>) -> ToolResult {
    let mut rows: Vec<RevisionRow> = rss
        .items
        .iter()
        .filter(|rs| rs.metadata.owner_references.iter().any(|o| o.kind.as_str() == "Deployment" && o.name.as_str() == name))
        .map(|rs| {
            let ann = rs.metadata.annotations.as_ref();
            let created = opt_str(&rs.metadata.creation_timestamp);
            RevisionRow {
                revision: ann.and_then(|a| opt_str(&a.revision)).and_then(|r| r.parse().ok()).unwrap_or(0),
                replicaset: rs.metadata.name.as_str(),
                created,
                age: age_since(created, now),
                replicas: rs.status.replicas.unwrap_or(0),
                images: rs.spec.template.spec.containers.iter().map(|c| c.image.as_str()).collect(),
                change_cause: ann.and_then(|a| opt_str(&a.change_cause)),
                reused: false,
            }
        })
        .collect();
    rows.sort_by_key(|a| std::cmp::Reverse(a.revision));
    let mut out = History {
        deployment: name,
        current_revision: d.metadata.annotations.as_ref().and_then(|a| opt_str(&a.revision)),
        last_rollout: None,
        note: None,
        history: Vec::new(),
    };
    // 롤백하면 예전 ReplicaSet 이 새 리비전 번호를 받는다. 그 created 는 처음 만든 시각이라 "최근 배포 시각" 으로 읽으면 틀린다
    // (11-28: 04:3x 에 롤백한 rev 7 을 "11-27 19:45 배포" 라고 답했다). 실제로 마지막에 롤아웃이 끝난 시각은 Progressing 조건에 있다.
    if let Some(p) = d.status.conditions.iter().find(|c| c.kind.as_str() == "Progressing")
        && let Some(at) = opt_str(&p.last_update_time)
    {
        out.last_rollout = Some(LastRollout { at, age: age_since(Some(at), now), reason: opt_str(&p.reason) });
    }
    if let Some((first, rest)) = rows.split_first_mut()
        && let Some(top) = first.created.and_then(parse_time)
        && rest.iter().any(|r| r.created.and_then(parse_time).is_some_and(|t| t > top))
    {
        first.reused = true;
        out.note = Some(format!(
            "현재 리비전 {} 은 예전 ReplicaSet 을 다시 쓴 것입니다 (롤백). 그 created 는 배포 시각이 아니며, \
             마지막 롤아웃 시각은 last_rollout.at 입니다. 그보다 늦게 만들어진 리비전이 직전에 시도된 배포입니다.",
            first.revision
        ));
    }
    rows.truncate(10);
    out.history = rows;
    to_json(&out)
}

fn query(pairs: &[(&str, &str)]) -> String {
    form_urlencoded::Serializer::new(String::new()).extend_pairs(pairs).finish()
}

#[derive(Deserialize)]
struct NamespaceList {
    items: Vec<NamespaceItem>,
}

#[derive(Deserialize)]
struct NamespaceItem {
    metadata: NamespaceMeta,
}

#[derive(Deserialize)]
struct NamespaceMeta {
    name: String,
}

fn namespace_names(body: &[u8]) -> Result<Vec<String>, ToolError> {
    let list: NamespaceList = serde_json::from_slice(body).map_err(ToolError::backend)?;
    Ok(list.items.into_iter().map(|i| i.metadata.name).collect())
}

#[tool_router]
impl K8s {
    pub fn new(client: kube::Client, scope: Scope, metrics: Arc<Metrics>) -> Result<Self, regex::Error> {
        metrics.prime(&TOOLS);
        let name = Regex::new(r"\A[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?\z")?;
        let label_selector = Regex::new(
            r"\A[A-Za-z0-9_./-]{1,253}(=|==|!=)[A-Za-z0-9_.-]{0,63}(,[A-Za-z0-9_./-]{1,253}(=|==|!=)[A-Za-z0-9_.-]{0,63}){0,7}\z",
        )?;
        Ok(Self { inner: Arc::new(Inner { client, scope, metrics, name, label_selector }), tool_router: Self::tool_router() })
    }

    /// 이름은 경로와 필드 선택자에 들어간다. 쉼표나 = 가 섞이면 조건이 덧붙으므로 형식을 먼저 본다.
    fn check_name<'n>(&self, value: &'n str, what: &str) -> Result<&'n str, ToolError> {
        if self.inner.name.is_match(value) {
            Ok(value)
        } else {
            Err(ToolError::input(format!("{what} 은 쿠버네티스 리소스 이름 형식이어야 합니다 (소문자, 숫자, -, .)")))
        }
    }

    /// 라벨 선택자가 맞는 네임스페이스 이름 (조회 범위를 라벨로 정할 때). 권한: namespaces list.
    pub async fn labeled_namespaces(&self, selector: &str) -> Result<Vec<String>, ToolError> {
        let q: String = form_urlencoded::byte_serialize(selector.as_bytes()).collect();
        let body = self.get(&format!("/api/v1/namespaces?labelSelector={q}")).await?;
        namespace_names(&body)
    }

    async fn get(&self, path: &str) -> Result<Bytes, ToolError> {
        let req = Request::get(path).body(kube::client::Body::from(Vec::new())).map_err(ToolError::backend)?;
        let resp = self.inner.client.send(req).await.map_err(ToolError::backend)?;
        let status = resp.status();
        if status == StatusCode::FORBIDDEN || status == StatusCode::NOT_FOUND {
            return Err(ToolError::input(format!(
                "{} {}: 대상이 없거나 조회 권한이 없습니다",
                status.as_u16(),
                status.canonical_reason().unwrap_or("")
            )));
        }
        if !status.is_success() {
            return Err(ToolError::backend(format!("쿠버네티스 API {status}")));
        }
        match Limited::new(resp.into_body(), MAX_BODY_BYTES).collect().await {
            Ok(c) => Ok(c.to_bytes()),
            Err(e) if e.is::<LengthLimitError>() => Err(too_big(MAX_BODY_BYTES)),
            Err(e) => Err(ToolError::backend(e)),
        }
    }

    async fn pods(&self, a: &PodArgs) -> ToolResult {
        let ns = self.inner.scope.check(&a.namespace)?; // 범위 검사가 먼저 (다른 입력 검사나 API 호출보다 앞)
        let selector = a.label_selector.as_deref().unwrap_or("");
        if !selector.is_empty() && !self.inner.label_selector.is_match(selector) {
            return Err(ToolError::input("label_selector 는 key=value 를 쉼표로 이은 형식이어야 합니다 (예: app.kubernetes.io/name=web)"));
        }
        let body = self.get(&format!("/api/v1/namespaces/{ns}/pods?{}", query(&[("labelSelector", selector), ("limit", "200")]))).await?;
        pods_json(&body, ns, Utc::now())
    }

    async fn events(&self, a: &EventArgs) -> ToolResult {
        let ns = self.inner.scope.check(&a.namespace)?;
        if !(1..=1440).contains(&a.minutes) {
            return Err(ToolError::input("minutes 는 1~1440 사이여야 합니다"));
        }
        let field = match a.object_name.as_deref() {
            Some(n) => format!("involvedObject.name={}", self.check_name(n, "object_name")?),
            None => String::new(),
        };
        let body = self.get(&format!("/api/v1/namespaces/{ns}/events?{}", query(&[("fieldSelector", &field)]))).await?;
        events_json(&body, ns, a.minutes, a.warnings_only, Utc::now())
    }

    async fn deployment(&self, a: &DeploymentArgs) -> ToolResult {
        let ns = self.inner.scope.check(&a.namespace)?;
        let name = self.check_name(&a.name, "name")?;
        let body = self.get(&format!("/apis/apps/v1/namespaces/{ns}/deployments/{name}")).await?;
        deployment_json(&body, name)
    }

    async fn history(&self, a: &DeploymentArgs) -> ToolResult {
        let ns = self.inner.scope.check(&a.namespace)?;
        let name = self.check_name(&a.name, "name")?;
        let body = self.get(&format!("/apis/apps/v1/namespaces/{ns}/deployments/{name}")).await?;
        let d: Deployment = parse(&body, "쿠버네티스")?;
        let selector = selector_of(&d)?;
        let rs_body = self.get(&format!("/apis/apps/v1/namespaces/{ns}/replicasets?{}", query(&[("labelSelector", &selector)]))).await?;
        let rss: List<ReplicaSet> = parse(&rs_body, "쿠버네티스")?;
        history_json(&d, &rss, name, Utc::now())
    }

    #[tool(
        description = "파드 목록과 상태 (phase, 준비, 재시작 수, 마지막 종료 이유 예: OOMKilled, 대기 이유 예: CrashLoopBackOff).\n\n문제 있는 파드가 먼저 온다. label_selector 예: app.kubernetes.io/name=web"
    )]
    async fn get_pod_status(&self, Parameters(a): Parameters<PodArgs>) -> String {
        instrumented(&self.inner.metrics, "get_pod_status", &a, self.pods(&a)).await
    }

    #[tool(
        description = "최근 `minutes` 분(최대 1440) 의 이벤트를 최신순으로 최대 50개. object_name 으로 특정 리소스만 볼 수 있다. 클러스터는 이벤트를 보통 1시간만 두므로 그 전의 일은 로그·지표·사건 기록으로 본다."
    )]
    async fn get_events(&self, Parameters(a): Parameters<EventArgs>) -> String {
        instrumented(&self.inner.metrics, "get_events", &a, self.events(&a)).await
    }

    #[tool(description = "Deployment 의 원하는 상태와 실제 상태, 컨테이너 이미지와 리소스, 프로브, 상태 조건.")]
    async fn describe_deployment(&self, Parameters(a): Parameters<DeploymentArgs>) -> String {
        instrumented(&self.inner.metrics, "describe_deployment", &a, self.deployment(&a)).await
    }

    #[tool(
        description = "Deployment 의 롤아웃 이력 (ReplicaSet 리비전별 이미지, 생성 시각, 현재 복제본 수). 최근 배포가 장애와 겹치는지 볼 때 쓴다.\n\n마지막 배포 시각은 last_rollout 이다. 리비전의 created 는 ReplicaSet 을 처음 만든 시각이라, 롤백으로 다시 쓰인 리비전에서는 배포 시각이 아니다."
    )]
    async fn rollout_history(&self, Parameters(a): Parameters<DeploymentArgs>) -> String {
        instrumented(&self.inner.metrics, "rollout_history", &a, self.history(&a)).await
    }
}

#[tool_handler(router = self.tool_router)]
impl ServerHandler for K8s {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_instructions("쿠버네티스 리소스 상태 조회 (읽기 전용). 파드, 이벤트, Deployment, 롤아웃 이력.")
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, clippy::indexing_slicing)]
mod tests {
    use super::*;
    use crate::common::tests::{OUTSIDE, assert_scope_rejected};

    #[test]
    fn namespace_names_reads_items() {
        let body =
            br#"{"kind":"NamespaceList","items":[{"metadata":{"name":"demo","labels":{"a":"b"}}},{"metadata":{"name":"monitoring"}}]}"#;
        assert_eq!(namespace_names(body).unwrap(), ["demo", "monitoring"]);
        assert!(namespace_names(b"{}").is_err());
    }

    /// API 서버는 닫힌 포트. 검사를 지나 API 까지 가면 "도구 실행 실패" 가 나서 시험이 실패한다.
    fn server() -> K8s {
        let config = kube::Config::new("http://127.0.0.1:9".parse().unwrap());
        let client = kube::Client::try_from(config).unwrap();
        K8s::new(client, Scope::new("demo"), Arc::new(Metrics::new().unwrap())).unwrap()
    }

    fn now() -> DateTime<Utc> {
        parse_time("2026-12-11T10:00:00Z").unwrap()
    }

    #[test]
    fn every_tool_takes_namespace() {
        let mut names: Vec<String> = K8s::tool_router()
            .list_all()
            .into_iter()
            .inspect(|t| assert!(t.input_schema.get("properties").and_then(|p| p.get("namespace")).is_some(), "{}: namespace 없음", t.name))
            .map(|t| t.name.into_owned())
            .collect();
        names.sort();
        assert_eq!(names, ["describe_deployment", "get_events", "get_pod_status", "rollout_history"]);
    }

    #[tokio::test]
    async fn every_tool_rejects_outside_namespaces() {
        let s = server();
        for ns in OUTSIDE {
            let ns_s = ns.to_owned();
            assert_scope_rejected(
                "get_pod_status",
                ns,
                &s.get_pod_status(Parameters(PodArgs { namespace: ns_s.clone(), label_selector: None })).await,
            );
            let ev = EventArgs { namespace: ns_s.clone(), minutes: 60, object_name: None, warnings_only: false };
            assert_scope_rejected("get_events", ns, &s.get_events(Parameters(ev)).await);
            let d = || DeploymentArgs { name: "demo-app".into(), namespace: ns_s.clone() };
            assert_scope_rejected("describe_deployment", ns, &s.describe_deployment(Parameters(d())).await);
            assert_scope_rejected("rollout_history", ns, &s.rollout_history(Parameters(d())).await);
        }
    }

    #[tokio::test]
    async fn allowed_namespace_reaches_backend() {
        let out = server().get_pod_status(Parameters(PodArgs { namespace: "demo".into(), label_selector: None })).await;
        assert!(out.starts_with("도구 실행 실패"), "{out}");
    }

    #[tokio::test]
    async fn names_are_validated() {
        let s = server();
        for name in ["x,involvedObject.namespace=kube-system", "a=b", "x y", "x".repeat(300).as_str(), "../secrets", "a/b", "demo-app\n"] {
            let ev = EventArgs { namespace: "demo".into(), minutes: 60, object_name: Some(name.into()), warnings_only: false };
            let d = || DeploymentArgs { name: name.into(), namespace: "demo".into() };
            for out in
                [s.get_events(Parameters(ev)).await, s.describe_deployment(Parameters(d())).await, s.rollout_history(Parameters(d())).await]
            {
                assert!(out.starts_with("입력 오류"), "{name:?}: {out}");
            }
        }
    }

    // kube Client 는 만들 때 런타임 위에서 작업을 띄운다
    #[tokio::test]
    async fn usual_inputs_pass_validation() {
        let s = server();
        assert!(s.check_name("demo-app-749c444bf7-85wwd", "n").is_ok() && s.check_name("demo-app.17f3a", "n").is_ok());
        for ok in ["app.kubernetes.io/name=demo-app", "app=demo-app,tier!=db", "app=="] {
            assert!(s.inner.label_selector.is_match(ok), "{ok}");
        }
    }

    #[tokio::test]
    async fn label_selector_is_validated() {
        let s = server();
        for sel in ["app=x,", "a".repeat(300).as_str(), "app in (x); drop", "app=x\n"] {
            let out = s.get_pod_status(Parameters(PodArgs { namespace: "demo".into(), label_selector: Some(sel.into()) })).await;
            assert!(out.starts_with("입력 오류"), "{sel:?}: {out}");
        }
    }

    #[test]
    fn healthy_pods_are_condensed() {
        let body = br#"{"items":[
          {"metadata":{"name":"ok","creationTimestamp":"2026-12-11T08:30:00Z","managedFields":[{"x":1}]},"spec":{"nodeName":"n1"},
           "status":{"phase":"Running","conditions":[{"type":"Ready","status":"True"}],
             "containerStatuses":[{"name":"app","ready":true,"restartCount":0,"image":"img","state":{"running":{}},"lastState":{}}]}},
          {"metadata":{"name":"bad","creationTimestamp":"2026-12-11T09:58:00Z","labels":{"security.kube-chatops/quarantine":"true"}},"spec":{},
           "status":{"phase":"Running","conditions":[{"type":"Ready","status":"False","reason":"ContainersNotReady"}],
             "containerStatuses":[{"name":"app","ready":false,"restartCount":3,"image":"img","state":{"waiting":{"reason":"CrashLoopBackOff"}},
               "lastState":{"terminated":{"reason":"OOMKilled","exitCode":137,"finishedAt":"2026-12-11T09:59:00Z"}}}]}}]}"#;
        let out: serde_json::Value = serde_json::from_str(&pods_json(body, "demo", now()).unwrap()).unwrap();
        assert_eq!((&out["count"], &out["unhealthy"]), (&serde_json::json!(2), &serde_json::json!(1)));
        let ok = &out["pods"][1];
        assert_eq!(ok["age"], "1h30m");
        assert!(ok.get("containers").is_none() && ok.get("quarantined").is_none());
        let bad = &out["pods"][0];
        assert_eq!(bad["age"], "2m0s");
        assert_eq!(bad["quarantined"], true);
        assert_eq!(bad["restarts"], 3);
        assert_eq!(bad["ready"], "0/1");
        assert_eq!(bad["containers"][0]["waiting"], "CrashLoopBackOff");
        assert_eq!(bad["containers"][0]["last_terminated"]["exit_code"], 137);
        assert_eq!(bad["conditions"][0]["reason"], "ContainersNotReady");
    }

    #[test]
    fn events_are_windowed_and_sorted() {
        let body = br#"{"items":[
          {"metadata":{"name":"e1"},"lastTimestamp":"2026-12-11T09:50:00Z","type":"Normal","reason":"Pulled","involvedObject":{"kind":"Pod","name":"p"},"count":1,"message":"ok"},
          {"metadata":{"name":"e2"},"eventTime":"2026-12-11T09:55:00.123456Z","type":"Warning","reason":"BackOff","involvedObject":{"kind":"Pod","name":"p"},"message":"back-off"},
          {"metadata":{"name":"e3","creationTimestamp":"2026-12-11T07:00:00Z"},"type":"Warning","reason":"Old","involvedObject":{"kind":"Pod","name":"p"}}]}"#;
        let out: serde_json::Value = serde_json::from_str(&events_json(body, "demo", 60, false, now()).unwrap()).unwrap();
        assert_eq!(out["count"], 2);
        assert_eq!(out["events"][0]["reason"], "BackOff");
        assert_eq!(out["events"][1]["object"], "Pod/p");
        let warn: serde_json::Value = serde_json::from_str(&events_json(body, "demo", 60, true, now()).unwrap()).unwrap();
        assert_eq!(warn["count"], 1);
    }

    #[test]
    fn deployment_shows_env_names_only() {
        let body = br#"{"metadata":{"name":"demo-app","annotations":{"deployment.kubernetes.io/revision":"7"}},
          "spec":{"replicas":2,"strategy":{"type":"RollingUpdate"},"selector":{"matchLabels":{"app":"demo-app"}},
            "template":{"spec":{"containers":[{"name":"app","image":"img@sha256:1","resources":{"limits":{"memory":"256Mi"}},
              "env":[{"name":"DB_PASSWORD","valueFrom":{"secretKeyRef":{"name":"s","key":"k"}}},{"name":"MODE","value":"prod"}],
              "readinessProbe":{"httpGet":{"path":"/healthz","port":8080}}}]}}},
          "status":{"readyReplicas":2,"conditions":[{"type":"Available","status":"True","reason":"MinimumReplicasAvailable"}]}}"#;
        let text = deployment_json(body, "demo-app").unwrap();
        assert!(!text.contains("prod") && !text.contains("secretKeyRef"), "{text}");
        let out: serde_json::Value = serde_json::from_str(&text).unwrap();
        assert_eq!(out["revision"], "7");
        assert_eq!(out["replicas"]["ready"], 2);
        assert_eq!(out["replicas"]["unavailable"], 0);
        assert_eq!(out["containers"][0]["env_names"], serde_json::json!(["DB_PASSWORD", "MODE"]));
        assert_eq!(out["containers"][0]["readiness_probe"], true);
        assert_eq!(out["containers"][0]["liveness_probe"], false);
        assert_eq!(out["selector"]["app"], "demo-app");
    }

    #[test]
    fn rollback_is_marked() {
        let d_body = br#"{"metadata":{"name":"demo-app","annotations":{"deployment.kubernetes.io/revision":"8"}},
          "spec":{"selector":{"matchLabels":{"app":"demo-app","tier":"web"}}},
          "status":{"conditions":[{"type":"Progressing","status":"True","reason":"NewReplicaSetAvailable","lastUpdateTime":"2026-12-11T09:40:00Z"}]}}"#;
        let rs_body = br#"{"items":[
          {"metadata":{"name":"rs-old","creationTimestamp":"2026-12-01T00:00:00Z","annotations":{"deployment.kubernetes.io/revision":"8"},
            "ownerReferences":[{"kind":"Deployment","name":"demo-app"}]},"spec":{"template":{"spec":{"containers":[{"image":"v1"}]}}},"status":{"replicas":2}},
          {"metadata":{"name":"rs-new","creationTimestamp":"2026-12-11T09:00:00Z","annotations":{"deployment.kubernetes.io/revision":"7"},
            "ownerReferences":[{"kind":"Deployment","name":"demo-app"}]},"spec":{"template":{"spec":{"containers":[{"image":"v2"}]}}},"status":{"replicas":0}},
          {"metadata":{"name":"other","annotations":{"deployment.kubernetes.io/revision":"99"},"ownerReferences":[{"kind":"Deployment","name":"x"}]}}]}"#;
        let d: Deployment = parse(d_body, "t").unwrap();
        assert_eq!(selector_of(&d).unwrap(), "app=demo-app,tier=web");
        let rss: List<ReplicaSet> = parse(rs_body, "t").unwrap();
        let out: serde_json::Value = serde_json::from_str(&history_json(&d, &rss, "demo-app", now()).unwrap()).unwrap();
        assert_eq!(out["history"].as_array().unwrap().len(), 2);
        assert_eq!(out["history"][0]["revision"], 8);
        assert_eq!(out["history"][0]["reused"], true);
        assert_eq!(out["last_rollout"]["age"], "20m0s");
        assert!(out["note"].as_str().unwrap().contains("리비전 8"));
    }
}
