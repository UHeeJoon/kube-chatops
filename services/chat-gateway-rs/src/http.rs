//! n8n·Alertmanager·kubelet 이 부르는 HTTP API. 경로·JSON·응답 코드는 Python 판과 같다.
//!
//! - `/slack/post`, `/slack/update`: n8n → Slack (보내기 전 블록 검사, 색 띠, KubeScope 사본). channel 이 kubescope 면 KubeScope 질문의 답.
//! - `/alerts/platform`: Alertmanager webhook → 묶음마다 Slack 글 하나 (처음엔 새 글, 다시 오면 고치고, 해소면 머리를 "해소" 로).
//! - `/repos`, `/repos/<연결>/github/...`: 연결 목록이 허용한 GitHub 호출만 대신 한다 (repos/).
//! - `/audit`: n8n 이 흐름이 끝날 때 보낸 결과를 JSON 한 줄로 남긴다 → Alloy → Loki.
//!
//! 오류 본문은 FastAPI 처럼 {"detail": "..."}, 저장소 경로는 GitHub 처럼 {"message": "..."}.

use std::sync::Arc;
use std::time::Duration;

use axum::Router;
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Path, RawQuery, State};
use axum::http::{HeaderMap, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use serde_json::{Map, Value, json};
use subtle::ConstantTimeEq;
use tower::limit::GlobalConcurrencyLimitLayer;
use tower_http::timeout::TimeoutLayer;

use crate::alerts;
use crate::app::{ALERT_POSTS_MAX, AlertPost, App};
use crate::kubescope;
use crate::log;
use crate::metrics::Metrics;
use crate::py;
use crate::repos::broker::Block;
use crate::repos::check as repos;
use crate::slack::{check, layout};

const SLACK_BODY: usize = 256 * 1024;
const REPO_BODY: usize = 256 * 1024;
const ALERT_BODY: usize = 1024 * 1024;
const AUDIT_BODY: usize = 64 * 1024;
const FIX_BODY: usize = 256 * 1024;

pub fn router(app: Arc<App>) -> Router {
    Router::new()
        .route("/healthz", get(healthz))
        .route("/readyz", get(readyz))
        .route("/slack/post", post(slack_post).layer(DefaultBodyLimit::max(SLACK_BODY)))
        .route("/slack/update", post(slack_update).layer(DefaultBodyLimit::max(SLACK_BODY)))
        .route("/alerts/platform", post(platform_alert).layer(DefaultBodyLimit::max(ALERT_BODY)))
        .route("/repos", get(repo_list))
        .route(
            "/repos/{name}/github/{*rest}",
            get(repo_call).put(repo_call).post(repo_call).delete(repo_call).layer(DefaultBodyLimit::max(REPO_BODY)),
        )
        .route("/audit", post(audit).layer(DefaultBodyLimit::max(AUDIT_BODY)))
        .route("/kubescope/fixes", post(kubescope_fix).layer(DefaultBodyLimit::max(FIX_BODY)))
        .layer(TimeoutLayer::with_status_code(StatusCode::REQUEST_TIMEOUT, Duration::from_secs(60)))
        .layer(GlobalConcurrencyLimitLayer::new(64))
        .with_state(app)
}

fn detail(status: StatusCode, msg: &str) -> Response {
    (status, axum::Json(json!({"detail": msg}))).into_response()
}

fn message(status: u16, msg: String) -> Response {
    reply(status, json!({"message": msg}))
}

fn reply(status: u16, body: Value) -> Response {
    let status = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
    if matches!(status, StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED) {
        return status.into_response();
    }
    (status, axum::Json(body)).into_response()
}

fn bearer_ok(headers: &HeaderMap, token: &str) -> bool {
    let got = headers.get(header::AUTHORIZATION).map(|v| v.as_bytes()).unwrap_or_default();
    let expected = format!("Bearer {token}");
    bool::from(got.ct_eq(expected.as_bytes()))
}

/// n8n 의 API_TOKEN 확인. 틀리면 401 과 지표.
fn require_token(app: &App, headers: &HeaderMap, route: &str) -> Result<(), Response> {
    if bearer_ok(headers, &app.cfg.api_token) {
        return Ok(());
    }
    Metrics::inc(&app.metrics.auth_failures, &[route]);
    Err(detail(StatusCode::UNAUTHORIZED, "unauthorized"))
}

/// /repos 를 부른 쪽. 토큰으로 가린다: n8n(API_TOKEN) 과 agent(AGENT_REPO_TOKEN) 는 범위가 다르다.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Caller {
    N8n,
    Agent,
}

impl Caller {
    fn name(self) -> &'static str {
        match self {
            Self::N8n => "n8n",
            Self::Agent => "agent",
        }
    }
}

fn repo_caller(app: &App, headers: &HeaderMap) -> Result<Caller, Response> {
    if bearer_ok(headers, &app.cfg.api_token) {
        return Ok(Caller::N8n);
    }
    if let Some(t) = &app.cfg.agent_repo_token
        && bearer_ok(headers, t)
    {
        return Ok(Caller::Agent);
    }
    Metrics::inc(&app.metrics.auth_failures, &["repos"]);
    Err(detail(StatusCode::UNAUTHORIZED, "unauthorized"))
}

/// 로그 끝부분으로 돌려주는 양 (실패한 job 의 마지막 출력)
const LOG_TAIL: usize = 64 * 1024;

fn json_body(body: &Bytes) -> Result<Value, Response> {
    serde_json::from_slice(body).map_err(|_| detail(StatusCode::UNPROCESSABLE_ENTITY, "본문은 JSON 이어야 합니다"))
}

async fn healthz() -> Response {
    axum::Json(json!({"status": "ok"})).into_response()
}

async fn readyz(State(app): State<Arc<App>>) -> Response {
    let up = app.socket_up.load(std::sync::atomic::Ordering::SeqCst);
    (if up { StatusCode::OK } else { StatusCode::SERVICE_UNAVAILABLE }, axum::Json(json!({"socket": up}))).into_response()
}

// ---- n8n → Slack ----

struct Outgoing {
    channel: Option<String>,
    ts: Option<String>,
    thread_ts: Option<String>,
    text: String,
    blocks: Option<Vec<Value>>,
    kubescope: Option<Value>,
}

const TEXT_MAX: usize = 4000;

/// PostIn·UpdateIn (pydantic) 과 같은 검사. update 면 channel·ts 가 꼭 있어야 한다.
fn outgoing(v: &Value, update: bool) -> Result<Outgoing, String> {
    let o = v.as_object().ok_or("본문은 JSON 객체여야 합니다")?;
    let opt_str = |k: &str| -> Result<Option<String>, String> {
        match o.get(k) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(s)) => Ok(Some(s.clone())),
            Some(_) => Err(format!("{k}: 글이어야 합니다")),
        }
    };
    let text = match o.get("text") {
        Some(Value::String(s)) if py::char_len(s) <= TEXT_MAX => s.clone(),
        Some(Value::String(_)) => return Err(format!("text: {TEXT_MAX}자를 넘습니다")),
        Some(_) => return Err("text: 글이어야 합니다".into()),
        None => return Err("text: 필요합니다".into()),
    };
    let blocks = match o.get("blocks") {
        None | Some(Value::Null) => None,
        Some(Value::Array(a)) if a.iter().all(Value::is_object) => Some(a.clone()),
        Some(_) => return Err("blocks: 객체의 목록이어야 합니다".into()),
    };
    let kubescope = match o.get("kubescope") {
        None | Some(Value::Null) => None,
        Some(v @ Value::Object(_)) => Some(v.clone()),
        Some(_) => return Err("kubescope: 객체여야 합니다".into()),
    };
    let out = Outgoing { channel: opt_str("channel")?, ts: opt_str("ts")?, thread_ts: opt_str("thread_ts")?, text, blocks, kubescope };
    if update && (out.channel.is_none() || out.ts.is_none()) {
        return Err("channel 과 ts 가 필요합니다".into());
    }
    Ok(out)
}

fn str_field(v: &Value, key: &str) -> String {
    v.get(key).and_then(Value::as_str).unwrap_or("").to_string()
}

async fn slack_post(State(app): State<Arc<App>>, headers: HeaderMap, body: Bytes) -> Response {
    if let Err(r) = require_token(&app, &headers, "slack_post") {
        return r;
    }
    let body = match json_body(&body).and_then(|v| outgoing(&v, false).map_err(|e| detail(StatusCode::UNPROCESSABLE_ENTITY, &e))) {
        Ok(b) => b,
        Err(r) => return r,
    };
    let (text, blocks) = app.named(&body.text, body.blocks);
    if body.channel.as_deref() == Some(kubescope::CHANNEL) {
        // KubeScope 채널의 질문에 대한 답
        let thread = body.thread_ts.unwrap_or_default();
        let (Ok(key), Ok(reply_to)) = (kubescope::new_key(&thread), thread.parse::<u64>()) else {
            return detail(StatusCode::BAD_REQUEST, "kubescope: thread_ts 는 질문 ID");
        };
        if let Err(e) = app.kubescope_answer(reply_to, &key, &text, blocks.as_deref(), None).await {
            Metrics::inc(&app.metrics.answers, &["post", "error"]);
            return detail(StatusCode::BAD_GATEWAY, &format!("kubescope: {e}"));
        }
        Metrics::inc(&app.metrics.answers, &["post", "ok"]);
        return axum::Json(json!({"ok": true, "channel": kubescope::CHANNEL, "ts": key})).into_response();
    }
    let channel = body.channel.filter(|c| !c.is_empty()).unwrap_or_else(|| app.cfg.alert_channel.clone());
    if channel.is_empty() {
        return detail(StatusCode::BAD_REQUEST, "channel 이 없고 ALERT_CHANNEL 도 설정되지 않았습니다");
    }
    if let Err(why) = check::check(&text, blocks.as_deref()) {
        Metrics::inc(&app.metrics.posts, &["post", "invalid"]);
        log::warn("slack blocks rejected", json!({"method": "post", "channel": channel, "error": why}));
        return detail(StatusCode::UNPROCESSABLE_ENTITY, &format!("slack: 보내기 전 검사에서 거절: {why}"));
    }
    let (out_blocks, attachments) = layout::to_slack(blocks.as_deref());
    let args = json!({"channel": channel, "thread_ts": body.thread_ts, "text": text, "blocks": out_blocks,
                      "attachments": if attachments.is_empty() { Value::Null } else { Value::Array(attachments) },
                      "unfurl_links": false, "unfurl_media": false});
    let resp = match app.slack.post_message(args).await {
        Ok(r) => r,
        Err(e) => {
            Metrics::inc(&app.metrics.posts, &["post", "error"]);
            return detail(StatusCode::BAD_GATEWAY, &format!("slack: {e}"));
        }
    };
    Metrics::inc(&app.metrics.posts, &["post", "ok"]);
    let (ch, ts) = (str_field(&resp, "channel"), str_field(&resp, "ts"));
    let parent = body.thread_ts.clone().filter(|t| !t.is_empty());
    let thread = body.thread_ts.filter(|t| !t.is_empty()).unwrap_or_else(|| ts.clone());
    let (bg, ks) = (app.clone(), body.kubescope.filter(|r| !r.is_null()));
    let (mch, mts) = (ch.clone(), ts.clone());
    // KubeScope 정보가 있으면 새 글로, 없고 스레드에 단 글이면 그 스레드 첫 글의 답글로 (상세 조사, 수정안 진행, 바뀌는 줄)
    tokio::spawn(async move {
        match (ks, parent) {
            (Some(raw), _) => bg.mirror(Some(raw), text, blocks, thread, mch, mts).await,
            (None, Some(p)) => bg.mirror_reply(mch, p, mts, text, blocks).await,
            (None, None) => {}
        }
    });
    axum::Json(json!({"ok": true, "channel": ch, "ts": ts})).into_response()
}

async fn slack_update(State(app): State<Arc<App>>, headers: HeaderMap, body: Bytes) -> Response {
    if let Err(r) = require_token(&app, &headers, "slack_update") {
        return r;
    }
    let body = match json_body(&body).and_then(|v| outgoing(&v, true).map_err(|e| detail(StatusCode::UNPROCESSABLE_ENTITY, &e))) {
        Ok(b) => b,
        Err(r) => return r,
    };
    let (channel, ts) = (body.channel.unwrap_or_default(), body.ts.unwrap_or_default());
    let (text, blocks) = app.named(&body.text, body.blocks);
    if channel == kubescope::CHANNEL {
        let Ok(reply_to) = kubescope::key_thread(&ts) else {
            return detail(StatusCode::BAD_REQUEST, "kubescope: ts 가 답의 key 가 아닙니다");
        };
        let run = kubescope::run_of(body.kubescope.as_ref());
        if let Err(e) = app.kubescope_answer(reply_to, &ts, &text, blocks.as_deref(), run).await {
            Metrics::inc(&app.metrics.answers, &["update", "error"]);
            return detail(StatusCode::BAD_GATEWAY, &format!("kubescope: {e}"));
        }
        Metrics::inc(&app.metrics.answers, &["update", "ok"]);
        return axum::Json(json!({"ok": true, "channel": kubescope::CHANNEL, "ts": ts})).into_response();
    }
    if let Err(why) = check::check(&text, blocks.as_deref()) {
        Metrics::inc(&app.metrics.posts, &["update", "invalid"]);
        log::warn("slack blocks rejected", json!({"method": "update", "channel": channel, "error": why}));
        return detail(StatusCode::UNPROCESSABLE_ENTITY, &format!("slack: 보내기 전 검사에서 거절: {why}"));
    }
    let (out_blocks, attachments) = layout::to_slack(blocks.as_deref());
    let args = json!({"channel": channel, "ts": ts, "text": text, "blocks": out_blocks, "attachments": attachments});
    let resp = match app.slack.update(args).await {
        Ok(r) => r,
        Err(e) => {
            Metrics::inc(&app.metrics.posts, &["update", "error"]);
            return detail(StatusCode::BAD_GATEWAY, &format!("slack: {e}"));
        }
    };
    Metrics::inc(&app.metrics.posts, &["update", "ok"]);
    let (rch, rts) = (str_field(&resp, "channel"), str_field(&resp, "ts"));
    let bg = app.clone();
    let mch = rch.clone();
    match body.kubescope {
        Some(raw) => {
            tokio::spawn(async move { bg.mirror(Some(raw), text, blocks, ts.clone(), mch, ts).await });
        }
        None => {
            tokio::spawn(async move { bg.mirror_update(mch, ts, text, blocks).await });
        }
    }
    axum::Json(json!({"ok": true, "channel": rch, "ts": rts})).into_response()
}

// ---- 플랫폼 알림 (Alertmanager webhook) ----
// 묶음(groupKey)마다 Slack 글 하나. 처음 울리면 새 글, 다시 오면 같은 글을 고치고, 해소되면 머리를 "해소" 로 고친다.
// 글 위치는 메모리에 두고, gateway 가 재시작해 잊었으면 채널의 최근 글에서 메타데이터(묶음 해시)로 찾는다.
// 그래도 못 찾으면 새 글을 올린다 (해소 알림이 사라지는 것보다 낫다).

async fn find_alert_post(app: &App, channel: &str, gid: &str) -> Option<AlertPost> {
    let resp = match app.slack.history(channel, 200).await {
        Ok(r) => r,
        Err(e) => {
            // 권한(channels:history)이 없으면 새 글로
            log::warn("alert post lookup failed", json!({"error": e.to_string()}));
            return None;
        }
    };
    resp.get("messages").and_then(Value::as_array).into_iter().flatten().find_map(|msg| {
        let md = msg.get("metadata")?;
        let same = md.get("event_type").and_then(Value::as_str) == Some("platform_alert")
            && md.get("event_payload").and_then(|p| p.get("group")).and_then(Value::as_str) == Some(gid);
        same.then(|| AlertPost { channel: channel.to_string(), ts: str_field(msg, "ts"), fired: None })
    })
}

fn fired_of(group: &Value) -> String {
    let mut fired: Vec<String> = group
        .get("alerts")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter(|a| a.get("status").and_then(Value::as_str) == Some("firing"))
        .map(|a| a.get("fingerprint").map(py::pystr).unwrap_or_else(|| "None".into()))
        .collect();
    fired.sort();
    fired.join(",")
}

async fn platform_alert(State(app): State<Arc<App>>, headers: HeaderMap, body: Bytes) -> Response {
    // 토큰이 없으면 네트워크 정책이 Alertmanager 만 들여보낸다
    if let Some(token) = &app.cfg.alertmanager_token
        && !bearer_ok(&headers, token)
    {
        Metrics::inc(&app.metrics.auth_failures, &["alerts_platform"]);
        return detail(StatusCode::UNAUTHORIZED, "unauthorized");
    }
    let group = match json_body(&body) {
        Ok(g) if g.is_object() => g,
        Ok(_) => return detail(StatusCode::BAD_REQUEST, "본문은 JSON 객체여야 합니다"),
        Err(r) => return r,
    };
    let status = if group.get("status").and_then(Value::as_str) == Some("resolved") { "resolved" } else { "firing" };
    let channel =
        if app.cfg.platform_alert_channel.is_empty() { app.cfg.alert_channel.clone() } else { app.cfg.platform_alert_channel.clone() };
    if channel.is_empty() {
        return detail(StatusCode::BAD_REQUEST, "PLATFORM_ALERT_CHANNEL/ALERT_CHANNEL 이 없습니다");
    }
    let now = jiff::Timestamp::now();
    let msg = alerts::render(&group, &app.cfg.grafana_url, &app.cfg.kubescope_url, now);
    let gid = alerts::group_id(&group);
    let cached = app.alert_posts.lock().ok().and_then(|p| p.get(&gid).cloned());
    let found = match cached {
        Some(w) => Some(w),
        None => find_alert_post(&app, &channel, &gid).await,
    };
    let metadata = json!({"event_type": "platform_alert", "event_payload": {"group": gid, "status": status}});
    let blocks_in: Vec<Value> = msg.get("blocks").and_then(Value::as_array).cloned().unwrap_or_default();
    let (blocks, attachments) = layout::to_slack(Some(blocks_in.as_slice()));
    let text = str_field(&msg, "text");
    let fired = fired_of(&group);
    let outcome: Result<(AlertPost, &str), String> = async {
        if let Some(w) = found {
            app.slack
                .update(json!({"channel": w.channel, "ts": w.ts, "text": text, "blocks": blocks, "attachments": attachments, "metadata": metadata}))
                .await
                .map_err(|e| e.to_string())?;
            if status == "resolved" || w.fired.as_deref() != Some(fired.as_str()) {
                app.slack
                    .post_message(json!({"channel": w.channel, "thread_ts": w.ts, "text": alerts::thread_note(&group, now)}))
                    .await
                    .map_err(|e| e.to_string())?;
            }
            Ok((AlertPost { fired: Some(fired.clone()), ..w }, "updated"))
        } else {
            let att = if attachments.is_empty() { Value::Null } else { Value::Array(attachments.clone()) };
            let resp = app
                .slack
                .post_message(json!({"channel": channel, "text": text, "blocks": blocks, "attachments": att, "metadata": metadata,
                                     "unfurl_links": false, "unfurl_media": false}))
                .await
                .map_err(|e| e.to_string())?;
            let w = AlertPost { channel: str_field(&resp, "channel"), ts: str_field(&resp, "ts"), fired: Some(fired.clone()) };
            let more = alerts::details(&group);
            if !more.is_empty()
                && let Err(e) =
                    app.slack.post_message(json!({"channel": w.channel, "thread_ts": w.ts, "text": more, "unfurl_links": false})).await
            {
                // 본 글은 이미 올라갔다
                log::warn("alert details failed", json!({"error": e.to_string()}));
            }
            Ok((w, "posted"))
        }
    }
    .await;
    let (w, result) = match outcome {
        Ok(x) => x,
        Err(e) => {
            Metrics::inc(&app.metrics.platform, &[status, "error"]);
            return detail(StatusCode::BAD_GATEWAY, &format!("slack: {e}"));
        }
    };
    if let Ok(mut posts) = app.alert_posts.lock() {
        if status == "resolved" {
            posts.shift_remove(&gid);
        } else {
            posts.insert(gid, w.clone());
            while posts.len() > ALERT_POSTS_MAX {
                posts.shift_remove_index(0);
            }
        }
    }
    Metrics::inc(&app.metrics.platform, &[status, result]);
    axum::Json(json!({"ok": true, "result": result, "ts": w.ts})).into_response()
}

// ---- 저장소 연결 ----

async fn repo_list(State(app): State<Arc<App>>, headers: HeaderMap) -> Response {
    if let Err(r) = repo_caller(&app, &headers) {
        return r;
    }
    let Some(broker) = app.broker() else {
        return detail(StatusCode::SERVICE_UNAVAILABLE, "저장소 연결을 아직 읽지 못했습니다");
    };
    let probe = app.repo_probe.read().map(|p| p.clone()).unwrap_or_default();
    let agent = app.repo_agent.read().map(|p| p.clone()).unwrap_or_default();
    let mut conns = Map::new();
    for c in &broker.connections {
        let mut p = c.public();
        if let Some(o) = p.as_object_mut() {
            o.insert("probe".into(), probe.get(&c.name).map_or(Value::Null, |code| json!(code)));
            if c.role.is_some() {
                let why = agent_block(c, &agent);
                o.insert(
                    "agent".into(),
                    json!({"usable": why.is_none(), "retry": why.as_ref().is_some_and(|b| b.retry), "reason": why.map(|b| b.reason)}),
                );
            }
        }
        conns.insert(c.name.clone(), p);
    }
    axum::Json(json!({"auth": broker.mode(), "connections": conns})).into_response()
}

/// agent 가 이 연결을 쓸 수 없는 이유 (꺼짐, 아직 확인 전, 규칙·권한 문제).
fn agent_block(c: &repos::Connection, checked: &std::collections::HashMap<String, Option<Block>>) -> Option<Block> {
    if !c.enabled {
        return Some(Block::fixed("연결이 꺼져 있습니다 (enabled false)"));
    }
    match checked.get(&c.name) {
        None => Some(Block::retry("기본 브랜치 규칙과 앱 권한을 아직 확인하지 못했습니다")),
        Some(why) => why.clone(),
    }
}

/// GitHub 응답 코드와 본문을 그대로 돌려준다. 연결이 허용하지 않는 호출은 403 과 이유.
async fn repo_call(
    State(app): State<Arc<App>>,
    method: Method,
    headers: HeaderMap,
    Path((name, rest)): Path<(String, String)>,
    RawQuery(raw_query): RawQuery,
    body: Bytes,
) -> Response {
    let caller = match repo_caller(&app, &headers) {
        Ok(c) => c,
        Err(r) => return r,
    };
    let Some(broker) = app.broker() else {
        return detail(StatusCode::SERVICE_UNAVAILABLE, "저장소 연결을 아직 읽지 못했습니다");
    };
    let method = method.as_str();
    let Some(conn) = broker.get(&name) else {
        Metrics::inc(&app.metrics.repo_calls, &["unknown", method, "no_connection"]);
        return message(404, format!("저장소 연결 '{}' 이 없습니다. 연결 목록(repos.json)에 더하세요.", py::take(&name, 40)));
    };
    let mut query = Map::new();
    for (k, v) in form_urlencoded::parse(raw_query.unwrap_or_default().as_bytes()) {
        query.insert(k.into_owned(), Value::String(v.into_owned()));
    }
    let body = if method == "GET" {
        None
    } else {
        match serde_json::from_slice::<Value>(&body) {
            Ok(Value::Object(m)) => Some(m),
            _ => return message(400, "본문은 JSON 객체여야 합니다".into()),
        }
    };
    let (rest, query, body) = repos::resolve(conn, &rest, query, body);
    let denied = match caller {
        Caller::N8n => repos::check(conn, method, &rest, &query, body.as_ref()).map(Block::fixed),
        Caller::Agent => repos::check_agent(conn, method, &rest, &query, body.as_ref()).map(Block::fixed).or_else(|| {
            let checked = app.repo_agent.read().map(|p| p.clone()).unwrap_or_default();
            agent_block(conn, &checked)
        }),
    };
    if let Some(Block { reason, retry: true }) = &denied {
        // 거절이 아니다: agent 는 미뤘다 다시 부른다 (403 이면 수정안을 끝낸다)
        Metrics::inc(&app.metrics.repo_calls, &[name.as_str(), method, "not_ready"]);
        return message(503, format!("저장소 연결 '{name}' 을 아직 쓸 수 없습니다: {reason}"));
    }
    if let Some(Block { reason: why, .. }) = denied {
        Metrics::inc(&app.metrics.repo_calls, &[name.as_str(), method, "denied"]);
        let mut fields = Map::new();
        for (k, v) in [
            ("audit", json!(true)),
            ("flow", json!("gateway-repos")),
            ("result", json!("denied")),
            ("caller", json!(caller.name())),
            ("connection", json!(name)),
            ("repo", json!(conn.repo)),
            ("method", json!(method)),
            ("path", json!(py::take(&rest, 200))),
            ("reason", json!(why)),
        ] {
            fields.insert(k.into(), v);
        }
        log::audit(fields);
        return message(403, format!("저장소 연결 '{name}' 이 허용하지 않습니다: {why}"));
    }
    let job = if caller == Caller::Agent && method == "GET" { repos::job_log(&rest) } else { None };
    let result = match job {
        Some(id) => broker.log_tail(conn, id, LOG_TAIL).await,
        None => broker.call(conn, method, &rest, &query, body.as_ref()).await,
    };
    let (status, data) = match result {
        Ok(r) => r,
        Err(e) => {
            Metrics::inc(&app.metrics.repo_calls, &[name.as_str(), method, "error"]);
            return message(502, format!("GitHub 에 닿지 못했습니다: {}", e.0));
        }
    };
    Metrics::inc(&app.metrics.repo_calls, &[name.as_str(), method, status.to_string().as_str()]);
    // agent 의 폴더 목록: 다루는 파일만 돌려준다. 파일 규칙에 맞지 않는 경로가 폴더가 아니라 파일이었으면 내용을 주지 않는다
    let data = match rest.strip_prefix("contents/") {
        Some(p) if caller == Caller::Agent && method == "GET" && status == 200 && !conn.allows_path(p) => match conn.dir_listing(&data) {
            Some(d) => d,
            None => return message(403, format!("저장소 연결 '{name}' 이 허용하지 않습니다: 이 연결이 다루는 파일이 아닙니다")),
        },
        _ => data,
    };
    if method != "GET" {
        // 쓰기는 모두 남긴다
        let b = body.unwrap_or_default();
        let branch = ["branch", "ref", "head"]
            .into_iter()
            .find_map(|k| b.get(k).filter(|v| py::is_true(v)).map(py::pystr))
            .unwrap_or_else(|| conn.branch.clone());
        let mut fields = Map::new();
        for (k, v) in [
            ("audit", json!(true)),
            ("flow", json!("gateway-repos")),
            ("result", json!(format!("github:{status}"))),
            ("caller", json!(caller.name())),
            ("connection", json!(name)),
            ("repo", json!(conn.repo)),
            ("method", json!(method)),
            ("path", json!(py::take(&rest, 200))),
            ("branch", json!(py::take(&branch, 100))),
        ] {
            fields.insert(k.into(), v);
        }
        log::audit(fields);
    }
    reply(status, data)
}

/// n8n WF-07 → KubeScope 수정안 화면. 본문(수정안 한 줄)을 그대로 KubeScope /hooks/fixes 에 넘긴다 (모양은 KubeScope 가 확인).
/// KubeScope 를 쓰지 않거나(토큰 없음) 본문이 null(진행 글이 아직 없음)이면 보내지 않는다.
/// KubeScope 가 받지 못해도 200 으로 답한다: 이 화면은 Slack 진행 글의 사본이라 n8n 흐름(진행 글, diff 댓글)을 멈추지 않는다.
async fn kubescope_fix(State(app): State<Arc<App>>, headers: HeaderMap, body: Bytes) -> Response {
    // n8n(진행 이벤트마다) 과 agent(뜰 때 최근 수정안을 다시 보내 채우기). 내용은 둘 다 agent 의 수정안이다
    let agent = app.cfg.agent_repo_token.as_ref().is_some_and(|t| bearer_ok(&headers, t));
    if !agent && let Err(r) = require_token(&app, &headers, "kubescope_fixes") {
        return r;
    }
    let fix = match json_body(&body) {
        Ok(v @ Value::Object(_)) => v,
        Ok(Value::Null) => return axum::Json(json!({"ok": true, "sent": false})).into_response(),
        Ok(_) => return detail(StatusCode::UNPROCESSABLE_ENTITY, "본문은 JSON 객체여야 합니다"),
        Err(r) => return r,
    };
    if !app.cfg.hook_ready() {
        return axum::Json(json!({"ok": true, "sent": false})).into_response();
    }
    match app.hook_call(&app.cfg.kubescope_fixes_url, &fix).await {
        Ok(_) => {
            Metrics::inc(&app.metrics.mirrors, &["fix_ok"]);
            axum::Json(json!({"ok": true, "sent": true})).into_response()
        }
        Err(e) => {
            Metrics::inc(&app.metrics.mirrors, &["fix_error"]);
            log::warn("kubescope fix failed", json!({"error": e}));
            axum::Json(json!({"ok": false, "sent": false})).into_response()
        }
    }
}

async fn audit(State(app): State<Arc<App>>, headers: HeaderMap, body: Bytes) -> Response {
    if let Err(r) = require_token(&app, &headers, "audit") {
        return r;
    }
    let record = match json_body(&body) {
        Ok(Value::Object(m)) => m,
        Ok(_) => return detail(StatusCode::UNPROCESSABLE_ENTITY, "본문은 JSON 객체여야 합니다"),
        Err(r) => return r,
    };
    let label = |k: &str| py::take(&record.get(k).map_or_else(|| "unknown".to_string(), py::pystr), 40);
    Metrics::inc(&app.metrics.audits, &[label("flow").as_str(), label("result").as_str()]);
    let mut fields = Map::new();
    fields.insert("audit".into(), json!(true));
    fields.extend(record);
    log::audit(fields);
    axum::Json(json!({"ok": true})).into_response()
}
