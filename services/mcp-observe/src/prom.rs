//! Prometheus 도구: query_instant, query_range, list_firing_alerts, get_alert_rule (`/prometheus/mcp`).
//!
//! 응답은 한 덩어리로 받아 필요한 것만 빌려 읽는다. 라벨은 `RawValue` 그대로 결과에 쓴다 (파싱·복사 없음).
//! 시계열 개수는 `Vec<&RawValue>` 로 세고, 보여 줄 20개만 파싱한다.

use std::borrow::Cow;
use std::sync::Arc;

use bytes::Bytes;
use rmcp::handler::server::router::tool::ToolRouter;
use rmcp::handler::server::wrapper::Parameters;
use rmcp::model::{ServerCapabilities, ServerConfig};
use rmcp::{ServerHandler, schemars, tool, tool_handler, tool_router};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::common::{
    MAX_BODY_BYTES, MAX_RESULT_CHARS, Metrics, Scope, Text, ToolError, ToolResult, end_time, instrumented, opt_str, parse, parse_str,
    read_capped, to_json, to_json_rows,
};
use crate::promql::check_query;

pub const TOOLS: [&str; 4] = ["query_instant", "query_range", "list_firing_alerts", "get_alert_rule"];
const MAX_ALERTS: usize = 50;

pub struct PromConfig {
    pub base_url: String,
    /// 알림 목록에서 허용 네임스페이스 외에 더 보여 줄 곳 (이상 탐지 서빙 등 이 프로젝트의 것)
    pub alert_namespaces: Vec<String>,
    /// 네임스페이스와 무관하게 볼 수 있는 지표 이름 접두사
    pub metric_prefixes: Vec<String>,
    /// 조회 기간 상한 (분), 시계열 수, 범위 조회의 점 개수 (MCP_MAX_RANGE_MINUTES, MCP_MAX_SERIES, MCP_MAX_POINTS)
    pub max_range_minutes: i64,
    pub max_series: usize,
    pub max_points: i64,
}

struct Inner {
    http: reqwest::Client,
    config: PromConfig,
    scope: Scope,
    metrics: Arc<Metrics>,
}

#[derive(Clone)]
pub struct Prom {
    inner: Arc<Inner>,
    tool_router: ToolRouter<Self>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct InstantArgs {
    /// PromQL. 지표 선택마다 namespace(또는 exported_namespace, source_namespace, destination_namespace) 를 `=` 로
    pub query: String,
    /// 이 시각의 값 (RFC 3339, 시차 포함. 생략하면 지금)
    #[serde(default)]
    pub at: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct RangeArgs {
    /// PromQL. 지표 선택마다 namespace 를 `=` 로
    pub query: String,
    /// 최근 몇 분 (1~1440)
    #[serde(default = "sixty", deserialize_with = "crate::common::lax_i64")]
    #[schemars(with = "i64")]
    pub minutes: i64,
    /// 이 시각까지의 기간을 본다 (RFC 3339, 시차 포함. 생략하면 지금). 지난 일은 기간을 넓히는 대신 그 시각을 준다
    #[serde(default)]
    pub end: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct AlertsArgs {
    /// 이 네임스페이스의 알림만 (생략하면 볼 수 있는 곳 전부)
    #[serde(default)]
    pub namespace: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, schemars::JsonSchema)]
pub struct RuleArgs {
    /// 알림 이름 (alertname). 예: AnomalyBaselineDrift
    pub name: String,
    /// 이 네임스페이스의 규칙만 (생략하면 볼 수 있는 곳 전부)
    #[serde(default)]
    pub namespace: Option<String>,
}

fn sixty() -> i64 {
    60
}

#[derive(Deserialize)]
struct Envelope<'a> {
    #[serde(borrow)]
    status: Text<'a>,
    #[serde(borrow, default)]
    data: Option<&'a RawValue>,
    #[serde(borrow, default, rename = "errorType")]
    error_type: Option<Text<'a>>,
    #[serde(borrow, default)]
    error: Option<Text<'a>>,
}

#[derive(Deserialize)]
struct Result_<'a> {
    #[serde(rename = "resultType")]
    result_type: &'a str,
    #[serde(borrow)]
    result: &'a RawValue,
}

#[derive(Deserialize)]
struct Sample<'a> {
    #[serde(borrow)]
    metric: &'a RawValue,
    #[serde(borrow)]
    value: (f64, &'a str),
}

#[derive(Deserialize)]
struct Series<'a> {
    #[serde(borrow)]
    metric: &'a RawValue,
    #[serde(borrow, default)]
    values: Vec<(f64, &'a str)>,
}

#[derive(Serialize)]
struct SampleOut<'a> {
    labels: &'a RawValue,
    value: Option<f64>,
}

#[derive(Serialize)]
struct SeriesOut<'a> {
    labels: &'a RawValue,
    first_ts: Option<i64>,
    min: Option<f64>,
    min_ts: Option<i64>,
    max: Option<f64>,
    max_ts: Option<i64>,
    avg: Option<f64>,
    last: Option<f64>,
    last_ts: Option<i64>,
    /// `first_ts` 부터 `value_step_seconds` 간격. 값이 없던 때는 null
    #[serde(skip_serializing_if = "Vec::is_empty")]
    values: Vec<Option<f64>>,
}

#[derive(Deserialize)]
struct Alerts<'a> {
    #[serde(borrow, default)]
    alerts: Vec<Alert<'a>>,
}

#[derive(Deserialize)]
struct Alert<'a> {
    #[serde(borrow)]
    labels: &'a RawValue,
    #[serde(borrow, default)]
    annotations: Option<AlertText<'a>>,
    #[serde(borrow)]
    state: Text<'a>,
    #[serde(borrow, default, rename = "activeAt")]
    active_at: Option<Text<'a>>,
}

#[derive(Deserialize)]
struct AlertLabels<'a> {
    #[serde(borrow, default)]
    alertname: Option<Text<'a>>,
    #[serde(borrow, default)]
    severity: Option<Text<'a>>,
    #[serde(borrow, default)]
    namespace: Option<Text<'a>>,
}

#[derive(Deserialize)]
struct AlertText<'a> {
    #[serde(borrow, default)]
    summary: Option<Text<'a>>,
    #[serde(borrow, default)]
    description: Option<Text<'a>>,
}

#[derive(Serialize)]
struct AlertOut<'a> {
    name: Option<Cow<'a, str>>,
    state: &'a str,
    severity: Option<Cow<'a, str>>,
    labels: &'a RawValue,
    summary: Option<&'a str>,
    active_at: Option<&'a str>,
}

/// NaN·Inf 는 null, 나머지는 소수 6자리.
fn num(v: &str) -> Option<f64> {
    let f: f64 = v.parse().ok()?;
    if !f.is_finite() {
        return None;
    }
    let r = (f * 1e6).round() / 1e6;
    Some(if r.is_finite() { r } else { f })
}

fn round6(f: f64) -> f64 {
    let r = (f * 1e6).round() / 1e6;
    if r.is_finite() { r } else { f }
}

/// 유효숫자 4자리. 추세를 보는 값 목록용 (정확한 값은 min·max·avg·last 에 있다).
fn sig4(f: f64) -> f64 {
    if f == 0.0 {
        return f;
    }
    let scale = 10f64.powf(3.0 - f.abs().log10().floor());
    let r = (f * scale).round() / scale;
    if r.is_finite() { r } else { f }
}

/// 표본을 일정한 간격에 놓는다. Prometheus 는 값이 없던 때를 빼고 주므로, 그대로 이으면 뒤의 값이 실제보다 앞선 시각으로 읽힌다.
fn on_grid(values: &[(f64, &str)], step: i64) -> Vec<Option<f64>> {
    let Some((first, _)) = values.first() else { return Vec::new() };
    let mut out = Vec::with_capacity(values.len());
    for (ts, v) in values {
        #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
        let i = ((ts - first) / step.max(1) as f64).round().clamp(0.0, 2000.0) as usize;
        out.resize(i.max(out.len()), None);
        out.push(num(v).map(sig4));
    }
    out
}

/// Prometheus 응답 봉투에서 data 를 꺼낸다. status 가 success 가 아니면 PromQL 오류를 모델에게 돌려준다.
fn data(body: &[u8]) -> Result<&RawValue, ToolError> {
    let env: Envelope = parse(body, "Prometheus")?;
    if env.status.as_str() != "success" {
        return Err(ToolError::input(format!(
            "Prometheus 오류: {}: {}",
            opt_str(&env.error_type).unwrap_or("?"),
            opt_str(&env.error).unwrap_or("?")
        )));
    }
    env.data.ok_or_else(|| ToolError::backend("Prometheus 응답에 data 가 없음"))
}

fn instant_json(body: &[u8], max_series: usize) -> ToolResult {
    let d: Result_ = parse_str(data(body)?.get(), "Prometheus")?;
    match d.result_type {
        "scalar" | "string" => {
            let (_, value): (f64, Text) = parse_str(d.result.get(), "Prometheus")?;
            to_json(&serde_json::json!({ "type": d.result_type, "value": value }))
        }
        "vector" => {
            let all: Vec<&RawValue> = parse_str(d.result.get(), "Prometheus")?;
            let series = all
                .iter()
                .take(max_series)
                .map(|r| parse_str::<Sample>(r.get(), "Prometheus").map(|s| SampleOut { labels: s.metric, value: num(s.value.1) }))
                .collect::<Result<Vec<_>, _>>()?;
            to_json_rows(serde_json::json!({ "type": "vector", "total_series": all.len(), "shown": series.len() }), "series", &series)
        }
        "matrix" => Err(ToolError::input(
            "범위 선택(예: x[5m])은 시계열 목록이라 query_instant 로 볼 수 없습니다. rate()·avg_over_time() 으로 감싸거나 query_range 를 쓰세요",
        )),
        other => Err(ToolError::backend(format!("모르는 resultType: {other}"))),
    }
}

/// 값 목록을 성기게 해서라도 모든 시계열을 보인다: 길이 한도에 들 때까지 2, 4, 8칸마다 하나, 그래도 넘치면 목록 없이 요약만.
fn range_json(body: &[u8], step: i64, minutes: i64, max_series: usize) -> ToolResult {
    let d: Result_ = parse_str(data(body)?.get(), "Prometheus")?;
    let all: Vec<&RawValue> = parse_str(d.result.get(), "Prometheus")?;
    let mut series = Vec::with_capacity(all.len().min(max_series));
    for raw in all.iter().take(max_series) {
        let s: Series = parse_str(raw.get(), "Prometheus")?;
        // 타임스탬프는 초 단위 실수. 정수로 자른다 (Python 판과 같다)
        let points: Vec<(i64, f64)> = s.values.iter().filter_map(|(ts, v)| Some((*ts as i64, num(v)?))).collect();
        let nums: Vec<f64> = points.iter().map(|p| p.1).collect();
        let (min, max) = (
            points.iter().copied().reduce(|a, b| if b.1 < a.1 { b } else { a }),
            points.iter().copied().reduce(|a, b| if b.1 > a.1 { b } else { a }),
        );
        let avg = (!nums.is_empty()).then(|| round6(nums.iter().sum::<f64>() / nums.len() as f64));
        series.push(SeriesOut {
            labels: s.metric,
            first_ts: s.values.first().map(|(ts, _)| *ts as i64),
            min: min.map(|p| p.1),
            min_ts: min.map(|p| p.0),
            max: max.map(|p| p.1),
            max_ts: max.map(|p| p.0),
            avg,
            last: s.values.last().and_then(|(_, v)| num(v)),
            last_ts: s.values.last().map(|(ts, _)| *ts as i64),
            values: on_grid(&s.values, step),
        });
    }
    let shown = series.len();
    let head = |stride: i64| {
        serde_json::json!({
            "step_seconds": step, "value_step_seconds": step * stride, "minutes": minutes, "total_series": all.len(), "shown": shown,
        })
    };
    for stride in [1i64, 2, 4, 8] {
        if stride > 1 {
            for s in &mut series {
                s.values = s.values.iter().copied().step_by(2).collect();
            }
        }
        let rows = serde_json::to_string(&series).map_err(ToolError::backend)?;
        if rows.chars().count() + 200 <= MAX_RESULT_CHARS {
            return to_json_rows(head(stride), "series", &series);
        }
    }
    for s in &mut series {
        s.values.clear();
    }
    to_json_rows(head(1), "series", &series)
}

fn alerts_json(body: &[u8], visible: &[String], only: Option<&str>) -> ToolResult {
    let a: Alerts = parse_str(data(body)?.get(), "Prometheus")?;
    let mut out = Vec::new();
    for alert in &a.alerts {
        let state = alert.state.as_str();
        if state != "firing" && state != "pending" {
            continue;
        }
        let labels: AlertLabels = parse_str(alert.labels.get(), "Prometheus")?;
        let ns = opt_str(&labels.namespace);
        if !ns.is_some_and(|n| visible.iter().any(|v| v == n)) || only.is_some_and(|o| Some(o) != ns) {
            continue;
        }
        let text = alert.annotations.as_ref();
        out.push(AlertOut {
            // 라벨 구조체는 이 반복 안에서만 산다: 값(본문을 빌린 Cow)을 옮겨 담는다
            name: labels.alertname.map(|t| t.0),
            state,
            severity: labels.severity.map(|t| t.0),
            labels: alert.labels,
            summary: text.and_then(|t| opt_str(&t.summary).filter(|s| !s.is_empty()).or(opt_str(&t.description))),
            active_at: opt_str(&alert.active_at),
        });
    }
    out.sort_by(|x, y| (x.state != "firing", x.active_at.unwrap_or("")).cmp(&(y.state != "firing", y.active_at.unwrap_or(""))));
    let count = out.len();
    out.truncate(MAX_ALERTS);
    to_json_rows(serde_json::json!({ "count": count }), "alerts", &out)
}

const MAX_RULE_ALERTS: usize = 10;
const MAX_ANNOTATION: usize = 600;

/// 규칙이 가리키는 네임스페이스: 규칙 라벨, 울린 알림의 라벨, 식 안의 `namespace="x"`.
fn rule_namespaces(rule: &serde_json::Value) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut add = |n: Option<&str>| {
        if let Some(n) = n.filter(|n| !n.is_empty())
            && !out.iter().any(|o| o == n)
        {
            out.push(n.to_string());
        }
    };
    add(rule.pointer("/labels/namespace").and_then(serde_json::Value::as_str));
    for a in rule.get("alerts").and_then(serde_json::Value::as_array).into_iter().flatten() {
        add(a.pointer("/labels/namespace").and_then(serde_json::Value::as_str));
    }
    let query = rule.get("query").and_then(serde_json::Value::as_str).unwrap_or("");
    if let Some(re) = NS_IN_EXPR.as_ref() {
        for cap in re.captures_iter(query) {
            add(cap.get(1).map(|m| m.as_str()));
        }
    }
    out
}

static NS_IN_EXPR: std::sync::LazyLock<Option<regex::Regex>> =
    std::sync::LazyLock::new(|| regex::Regex::new(r#"(?:^|[{,\s])namespace\s*=\s*"([^"]+)""#).ok());

fn clip_str(v: Option<&serde_json::Value>, n: usize) -> Option<String> {
    v.and_then(serde_json::Value::as_str).filter(|s| !s.is_empty()).map(|s| s.chars().take(n).collect())
}

/// `/api/v1/rules` → 이름이 같은 알림 규칙. 볼 수 있는 네임스페이스와 겹치는 규칙만, 울린 알림도 볼 수 있는 것만.
fn rules_json(body: &[u8], name: &str, visible: &[String], only: Option<&str>) -> ToolResult {
    let d: serde_json::Value = parse_str(data(body)?.get(), "Prometheus")?;
    let mut found = 0usize;
    let mut out = Vec::new();
    for g in d.get("groups").and_then(serde_json::Value::as_array).into_iter().flatten() {
        for r in g.get("rules").and_then(serde_json::Value::as_array).into_iter().flatten() {
            if r.get("type").and_then(serde_json::Value::as_str) != Some("alerting")
                || r.get("name").and_then(serde_json::Value::as_str) != Some(name)
            {
                continue;
            }
            found += 1;
            let ns = rule_namespaces(r);
            let seen = |n: &String| visible.iter().any(|v| v == n) && only.is_none_or(|o| o == n);
            if !ns.iter().any(seen) {
                continue;
            }
            let alerts: Vec<serde_json::Value> = r
                .get("alerts")
                .and_then(serde_json::Value::as_array)
                .into_iter()
                .flatten()
                .filter(|a| a.pointer("/labels/namespace").and_then(serde_json::Value::as_str).is_some_and(|n| seen(&n.to_string())))
                .map(|a| {
                    serde_json::json!({
                        "state": a.get("state"), "active_at": a.get("activeAt"), "value": a.get("value"), "labels": a.get("labels"),
                    })
                })
                .collect();
            let ann = r.get("annotations");
            let pick = |k: &str| clip_str(ann.and_then(|a| a.get(k)), MAX_ANNOTATION);
            out.push(serde_json::json!({
                "group": g.get("name"), "file": g.get("file"), "name": name,
                "expr": r.get("query"),
                "for_seconds": r.get("duration"), "keep_firing_for_seconds": r.get("keepFiringFor"),
                "labels": r.get("labels"),
                "title": pick("title"), "summary": pick("summary"), "description": pick("description"),
                "impact": pick("impact"), "action": pick("action"),
                "state": r.get("state"), "health": r.get("health"), "last_error": clip_str(r.get("lastError"), 300),
                "last_evaluation": r.get("lastEvaluation"),
                "active_count": alerts.len(), "active": alerts.into_iter().take(MAX_RULE_ALERTS).collect::<Vec<_>>(),
            }));
        }
    }
    if out.is_empty() {
        return Err(ToolError::input(if found == 0 {
            format!("알림 규칙 '{name}' 이 없습니다. 이름(alertname)을 확인하세요")
        } else {
            format!("알림 규칙 '{name}' 은 조회할 수 있는 네임스페이스의 것이 아닙니다. 허용: {}", visible.join(", "))
        }));
    }
    to_json(&serde_json::json!({ "count": out.len(), "rules": out }))
}

fn valid_rule_name(n: &str) -> bool {
    !n.is_empty() && n.len() <= 100 && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == ':')
}

#[tool_router]
impl Prom {
    pub fn new(http: reqwest::Client, config: PromConfig, scope: Scope, metrics: Arc<Metrics>) -> Self {
        metrics.prime(&TOOLS);
        Self { inner: Arc::new(Inner { http, config, scope, metrics }), tool_router: Self::tool_router() }
    }

    async fn api(&self, path: &str, params: &[(&str, &str)]) -> Result<Bytes, ToolError> {
        let url = format!("{}/api/v1/{path}", self.inner.config.base_url);
        let resp = self.inner.http.get(url).query(params).send().await.map_err(ToolError::backend)?;
        // 400·422 도 본문에 PromQL 오류가 있다. 상태와 무관하게 봉투를 읽는다
        read_capped(resp, MAX_BODY_BYTES).await
    }

    fn check(&self, query: &str) -> Result<(), ToolError> {
        check_query(query, &self.inner.scope.list(), &self.inner.config.metric_prefixes)
    }

    async fn instant(&self, a: &InstantArgs) -> ToolResult {
        self.check(&a.query)?;
        let time = format!("{:.3}", end_time(a.at.as_deref())?.timestamp_millis() as f64 / 1000.0);
        let body = self.api("query", &[("query", &a.query), ("time", &time), ("timeout", "15s")]).await?;
        instant_json(&body, self.inner.config.max_series)
    }

    async fn range(&self, a: &RangeArgs) -> ToolResult {
        let (max_minutes, max_points) = (self.inner.config.max_range_minutes, self.inner.config.max_points.max(1));
        if !(1..=max_minutes).contains(&a.minutes) {
            return Err(ToolError::input(format!("minutes 는 1~{max_minutes} 사이여야 합니다")));
        }
        self.check(&a.query)?;
        // 점 개수는 그대로(최대 60개)라 기간이 길수록 간격이 넓어진다
        let step = ((a.minutes * 60 + max_points - 1) / max_points).max(15);
        let end = end_time(a.end.as_deref())?.timestamp_millis() as f64 / 1000.0;
        let start = end - (a.minutes * 60) as f64;
        let (start, end, step_s) = (format!("{start:.3}"), format!("{end:.3}"), step.to_string());
        let body = self
            .api("query_range", &[("query", &a.query), ("start", &start), ("end", &end), ("step", &step_s), ("timeout", "20s")])
            .await?;
        range_json(&body, step, a.minutes, self.inner.config.max_series)
    }

    /// 알림을 볼 수 있는 네임스페이스: 허용 범위 + ALERT_NAMESPACES (이 프로젝트의 것)
    fn visible(&self) -> Vec<String> {
        let mut visible: Vec<String> = self.inner.scope.list().to_vec();
        for n in &self.inner.config.alert_namespaces {
            if !visible.contains(n) {
                visible.push(n.clone());
            }
        }
        visible
    }

    async fn alerts(&self, a: &AlertsArgs) -> ToolResult {
        let mut visible = self.visible();
        visible.sort();
        if let Some(ns) = a.namespace.as_deref()
            && !visible.iter().any(|v| v == ns)
        {
            return Err(ToolError::input(format!("namespace '{ns}' 의 알림은 조회할 수 없습니다. 허용: {}", visible.join(", "))));
        }
        let body = self.api("alerts", &[]).await?;
        alerts_json(&body, &visible, a.namespace.as_deref())
    }

    async fn rule(&self, a: &RuleArgs) -> ToolResult {
        if !valid_rule_name(&a.name) {
            return Err(ToolError::input("name 은 알림 이름(영문·숫자·_·:, 100자까지)이어야 합니다"));
        }
        let visible = self.visible();
        if let Some(ns) = a.namespace.as_deref()
            && !visible.iter().any(|v| v == ns)
        {
            return Err(ToolError::input(format!("namespace '{ns}' 의 알림 규칙은 조회할 수 없습니다. 허용: {}", visible.join(", "))));
        }
        let body = self.api("rules", &[("type", "alert"), ("rule_name[]", &a.name)]).await?;
        rules_json(&body, &a.name, &visible, a.namespace.as_deref())
    }

    #[tool(
        description = "PromQL 을 현재 시점(또는 at 의 시각)으로 조회한다.\n\n예: sum by (path, status) (rate(http_requests_total{namespace=\"shop\"}[5m]))\n결과는 최대 20개 시계열의 라벨과 값이다. 많으면 sum by / topk 로 줄여서 다시 조회한다.\n지표 선택마다 네임스페이스 조건(namespace, source_namespace, destination_namespace 를 `=` 로)이 있어야 한다. 노드 지표(node_, kube_node_)와 서버 설정에서 허용한 접두어는 예외."
    )]
    async fn query_instant(&self, Parameters(a): Parameters<InstantArgs>) -> String {
        instrumented(&self.inner.metrics, "query_instant", &a, self.instant(&a)).await
    }

    #[tool(
        description = "PromQL 을 최근 `minutes` 분(최대 1440 = 24시간, 점 개수는 그대로라 길수록 간격이 넓어진다) 동안 조회한다. 추세, 변화 시점 확인용.\n\n각 시계열마다 최소·최대(와 그 시각 min_ts·max_ts), 평균, 마지막 값과 일정 간격의 값 목록(최대 60개)을 돌려준다. values 는 first_ts 부터 value_step_seconds 간격이고 null 은 값이 없던 때다. 시계열이 많으면 간격을 넓히거나 목록을 뺀다.\n지난 일을 볼 때는 minutes 를 늘리지 말고 end 에 그 시각을 준다 (간격이 좁아 변화 시점이 보인다)."
    )]
    async fn query_range(&self, Parameters(a): Parameters<RangeArgs>) -> String {
        instrumented(&self.inner.metrics, "query_range", &a, self.range(&a)).await
    }

    #[tool(
        description = "현재 firing 또는 pending 상태인 알림 목록 (조회가 허용된 네임스페이스의 알림만). namespace 를 주면 그 네임스페이스만."
    )]
    async fn list_firing_alerts(&self, Parameters(a): Parameters<AlertsArgs>) -> String {
        instrumented(&self.inner.metrics, "list_firing_alerts", &a, self.alerts(&a)).await
    }

    #[tool(
        description = "알림 규칙 하나의 정의와 지금 상태. 알림이 왜 울렸는지, 왜 아직 안 꺼졌는지 답할 때 쓴다.\n\n돌려주는 것: 조건 식(expr), 조건이 이어져야 하는 시간(for_seconds), 조건이 풀린 뒤에도 켜 두는 시간(keep_firing_for_seconds), 라벨, 제목·설명, 규칙 상태(inactive/pending/firing), 지금 울리는 알림(시작 시각·값). 조회가 허용된 네임스페이스의 규칙만."
    )]
    async fn get_alert_rule(&self, Parameters(a): Parameters<RuleArgs>) -> String {
        instrumented(&self.inner.metrics, "get_alert_rule", &a, self.rule(&a)).await
    }
}

#[tool_handler(router = self.tool_router)]
impl ServerHandler for Prom {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_instructions("Prometheus 메트릭 조회 (읽기 전용). PromQL 로 지표를 확인하고, 발생 중인 알림을 본다.")
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, clippy::indexing_slicing)]
mod tests {
    use super::*;
    use crate::common::split_list;
    use crate::common::tests::{OUTSIDE, assert_scope_rejected};

    /// 백엔드는 닫힌 포트. 검사를 지나 백엔드까지 가면 "도구 실행 실패" 가 나서 시험이 실패한다.
    fn server() -> Prom {
        let config = PromConfig {
            base_url: "http://127.0.0.1:9".into(),
            alert_namespaces: split_list("mlops"),
            metric_prefixes: split_list("node_,kube_node_,anomaly_,demo_"),
            max_range_minutes: 1440,
            max_series: 20,
            max_points: 60,
        };
        Prom::new(crate::common::http_client().unwrap(), config, Scope::new("demo"), Arc::new(Metrics::new().unwrap()))
    }

    #[test]
    fn tools_are_scoped_or_reviewed() {
        // namespace 인자가 없는 도구는 왜 괜찮은지 적는다. 새 도구는 여기나 아래 범위 시험에 넣어야 통과한다
        let unscoped = [
            ("query_instant", "네임스페이스 인자 대신 PromQL 을 받는다. promql::check_query 가 선택마다 검사한다"),
            ("query_range", "query_instant 와 같다"),
        ];
        let scoped = ["list_firing_alerts", "get_alert_rule"];
        for t in Prom::tool_router().list_all() {
            let has_ns = t.input_schema.get("properties").and_then(|p| p.get("namespace")).is_some();
            let name = t.name.as_ref();
            if has_ns {
                assert!(scoped.contains(&name), "{name}: namespace 를 받으니 범위 시험에 넣어라");
            } else {
                assert!(unscoped.iter().any(|(n, _)| *n == name), "{name}: namespace 가 없는데 검토 이유도 없다");
            }
        }
        let mut names: Vec<String> = Prom::tool_router().list_all().into_iter().map(|t| t.name.into_owned()).collect();
        names.sort();
        assert_eq!(names, ["get_alert_rule", "list_firing_alerts", "query_instant", "query_range"]);
    }

    #[tokio::test]
    async fn alert_rule_rejects_outside_namespaces_and_bad_names() {
        let s = server();
        for ns in OUTSIDE {
            let out = s.get_alert_rule(Parameters(RuleArgs { name: "X".into(), namespace: Some(ns.into()) })).await;
            assert_scope_rejected("get_alert_rule", ns, &out);
        }
        for bad in ["", "a b", "x\"}", &"a".repeat(101)] {
            let out = s.get_alert_rule(Parameters(RuleArgs { name: bad.into(), namespace: None })).await;
            assert!(out.contains("알림 이름"), "{bad}: {out}");
        }
    }

    const RULES: &str = r#"{"status":"success","data":{"groups":[
      {"name":"anomaly","file":"/etc/rules/a.yaml","rules":[
        {"type":"alerting","name":"AnomalyBaselineDrift","query":"anomaly_baseline_shift{namespace=\"demo\"} > 3","duration":21600,"keepFiringFor":0,
         "labels":{"severity":"warning"},"annotations":{"title":"기준 이동","description":"설명"},"state":"firing","health":"ok",
         "alerts":[{"labels":{"alertname":"AnomalyBaselineDrift","namespace":"demo","feature":"error_ratio"},"state":"firing","activeAt":"2026-12-22T09:27:00Z","value":"4.2"},
                   {"labels":{"alertname":"AnomalyBaselineDrift","namespace":"sapari"},"state":"firing","activeAt":"2026-12-22T09:00:00Z","value":"9"}]},
        {"type":"recording","name":"AnomalyBaselineDrift","query":"x"}]},
      {"name":"other","file":"b.yaml","rules":[
        {"type":"alerting","name":"AnomalyBaselineDrift","query":"up{namespace=\"sapari\"} == 0","duration":60,"labels":{},"annotations":{},"state":"inactive","alerts":[]}]}]}}"#;

    #[test]
    fn alert_rule_shows_only_visible_rules_and_alerts() {
        let visible = vec!["demo".to_string(), "mlops".to_string()];
        let out: serde_json::Value =
            serde_json::from_str(&rules_json(RULES.as_bytes(), "AnomalyBaselineDrift", &visible, None).unwrap()).unwrap();
        assert_eq!(out["count"], 1, "{out}");
        let r = &out["rules"][0];
        assert_eq!(r["for_seconds"], 21600);
        assert_eq!(r["expr"], "anomaly_baseline_shift{namespace=\"demo\"} > 3");
        assert_eq!(r["title"], "기준 이동");
        assert_eq!(r["active_count"], 1, "다른 네임스페이스의 울림은 빼야 한다: {r}");
        assert_eq!(r["active"][0]["labels"]["feature"], "error_ratio");
        // 볼 수 없는 곳의 규칙만 있으면 거절, 없는 이름은 없다고
        let only_sapari = rules_json(RULES.as_bytes(), "AnomalyBaselineDrift", &visible, Some("mlops")).unwrap_err();
        let only_sapari = match only_sapari {
            ToolError::Input(m) | ToolError::Backend(m) => m,
        };
        assert!(only_sapari.contains("조회할 수 있는 네임스페이스"), "{only_sapari}");
        let (ToolError::Input(missing) | ToolError::Backend(missing)) = rules_json(RULES.as_bytes(), "Nope", &visible, None).unwrap_err();
        assert!(missing.contains("없습니다"), "{missing}");
    }

    #[tokio::test]
    async fn alerts_reject_outside_namespaces() {
        let s = server();
        for ns in OUTSIDE {
            let out = s.list_firing_alerts(Parameters(AlertsArgs { namespace: Some(ns.into()) })).await;
            assert_scope_rejected("list_firing_alerts", ns, &out);
        }
    }

    #[tokio::test]
    async fn queries_rejected_before_backend() {
        let s = server();
        for q in ["kube_pod_info", r#"kube_pod_info{namespace="sapari"}"#, r#"kube_pod_info{namespace=~"demo"}"#] {
            let a = s.query_instant(Parameters(InstantArgs { query: q.into(), at: None })).await;
            let b = s.query_range(Parameters(RangeArgs { query: q.into(), minutes: 60, end: None })).await;
            assert!(a.starts_with("입력 오류") && b.starts_with("입력 오류"), "{q}: {a} / {b}");
        }
    }

    #[tokio::test]
    async fn allowed_query_reaches_backend() {
        let out = server().query_instant(Parameters(InstantArgs { query: r#"up{namespace="demo"}"#.into(), at: None })).await;
        assert!(out.starts_with("도구 실행 실패"), "{out}");
    }

    #[test]
    fn vector_keeps_labels_verbatim_and_counts_all() {
        let mut result = String::from("[");
        for i in 0..25 {
            if i > 0 {
                result.push(',');
            }
            result.push_str(&format!(r#"{{"metric":{{"pod":"p{i}","path":"/a\"b"}},"value":[1.5,"{i}.1234567"]}}"#));
        }
        result.push(']');
        let body = format!(r#"{{"status":"success","data":{{"resultType":"vector","result":{result}}}}}"#);
        let out: serde_json::Value = serde_json::from_str(&instant_json(body.as_bytes(), 20).unwrap()).unwrap();
        assert_eq!(out["total_series"], 25);
        assert_eq!(out["shown"], 20);
        assert_eq!(out["series"][0]["labels"]["path"], "/a\"b");
        assert_eq!(out["series"][3]["value"], 3.123457);
    }

    #[test]
    fn nan_and_error_envelope() {
        let body =
            br#"{"status":"success","data":{"resultType":"matrix","result":[{"metric":{},"values":[[1,"NaN"],[16,"2"],[31,"+Inf"]]}]}}"#;
        let out: serde_json::Value = serde_json::from_str(&range_json(body, 15, 1, 20).unwrap()).unwrap();
        assert_eq!(out["series"][0]["values"], serde_json::json!([null, 2.0, null]));
        assert_eq!(out["series"][0]["first_ts"], 1);
        assert_eq!(out["series"][0]["last"], serde_json::Value::Null);
        assert_eq!((&out["series"][0]["max"], &out["series"][0]["max_ts"]), (&serde_json::json!(2.0), &serde_json::json!(16)));
        let err = br#"{"status":"error","errorType":"bad_data","error":"parse error"}"#;
        assert!(matches!(instant_json(err, 20), Err(ToolError::Input(m)) if m.contains("bad_data")));
    }

    #[test]
    fn missing_samples_keep_their_place() {
        let body = br#"{"status":"success","data":{"resultType":"matrix","result":[{"metric":{},"values":[[100,"1.23456"],[160,"9"],[190,"123456"]]}]}}"#;
        let out: serde_json::Value = serde_json::from_str(&range_json(body, 30, 5, 20).unwrap()).unwrap();
        assert_eq!(out["series"][0]["values"], serde_json::json!([1.235, null, 9.0, 123500.0]));
        assert_eq!((&out["series"][0]["last"], &out["series"][0]["last_ts"]), (&serde_json::json!(123456.0), &serde_json::json!(190)));
    }

    #[test]
    fn every_series_survives_the_length_limit() {
        let values: Vec<String> = (0..60).map(|i| format!(r#"[{},"{}.123456"]"#, 1000 + i * 60, 1000 + i)).collect();
        let series: Vec<String> = (0..20)
            .map(|i| {
                format!(r#"{{"metric":{{"pod":"web-5cffff9675-{i:05}","path":"{}"}},"values":[{}]}}"#, "x".repeat(150), values.join(","))
            })
            .collect();
        let body = format!(r#"{{"status":"success","data":{{"resultType":"matrix","result":[{}]}}}}"#, series.join(","));
        let out: serde_json::Value = serde_json::from_str(&range_json(body.as_bytes(), 60, 60, 20).unwrap()).unwrap();
        assert_eq!(out["series"].as_array().unwrap().len(), 20);
        assert!(out["value_step_seconds"].as_i64().unwrap() > 60 && out.get("omitted").is_none());
        assert_eq!(out["series"][19]["max"], 1059.123456);
    }

    #[test]
    fn alerts_are_filtered_and_sorted() {
        let body = br#"{"status":"success","data":{"alerts":[
            {"labels":{"alertname":"B","namespace":"demo"},"state":"pending","activeAt":"2026-12-11T01:00:00Z"},
            {"labels":{"alertname":"S","namespace":"kube-system"},"state":"firing","activeAt":"2026-12-11T00:00:00Z"},
            {"labels":{"alertname":"A","namespace":"mlops","severity":"warning"},"annotations":{"summary":"short summary"},"state":"firing","activeAt":"2026-12-11T02:00:00Z"},
            {"labels":{"alertname":"I","namespace":"demo"},"state":"inactive"}]}}"#;
        let visible = split_list("demo,mlops");
        let out: serde_json::Value = serde_json::from_str(&alerts_json(body, &visible, None).unwrap()).unwrap();
        assert_eq!(out["count"], 2);
        assert_eq!(out["alerts"][0]["name"], "A");
        assert_eq!(out["alerts"][0]["summary"], "short summary");
        assert_eq!(out["alerts"][1]["state"], "pending");
        let only: serde_json::Value = serde_json::from_str(&alerts_json(body, &visible, Some("demo")).unwrap()).unwrap();
        assert_eq!(only["count"], 1);
    }
}
