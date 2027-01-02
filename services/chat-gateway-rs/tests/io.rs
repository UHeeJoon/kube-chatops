//! 연결 부분 시험: 가짜 n8n·가짜 Slack(Web API + Socket Mode wss)을 127.0.0.1 에 띄워 실제로 주고받는다.
//! - n8n 계약: 워크플로 JSON 이 부르는 gateway 경로가 라우터에 모두 있는지 (토큰 없이 부르면 404·405 가 아니라 401)
//! - n8n 다시 보내기: 503 → 다시, 연결 거절 → 다시, 시간 초과 → 다시 보내지 않음, 400 → 다시 보내지 않음
//! - Socket Mode: hello → 이벤트 → ack 가 처리보다 먼저, 멘션 정리, 👀, disconnect 뒤 다시 연결, 같은 이벤트 두 번은 한 번만
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, clippy::indexing_slicing)]

use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::State;
use axum::http::{Request, StatusCode};
use axum::routing::post;
use chat_gateway::app::App;
use chat_gateway::config::Config;
use chat_gateway::metrics::Metrics;
use chat_gateway::repos::broker::{Block, Broker};
use chat_gateway::repos::check::parse;
use chat_gateway::slack::socket;
use chat_gateway::{forward, http};
use futures_util::{SinkExt, StreamExt};
use regex::Regex;
use serde_json::{Value, json};
use tokio::net::TcpListener;
use tokio_tungstenite::tungstenite::Message;
use tower::ServiceExt;

fn config(n8n: &str, slack: &str) -> Config {
    Config {
        slack_app_token: "xapp-test".into(),
        slack_bot_token: "xoxb-test".into(),
        n8n_webhook_url: n8n.into(),
        n8n_webhook_token: "n".repeat(32),
        api_token: "a".repeat(32),
        agent_repo_token: Some("g".repeat(32)),
        alert_channel: String::new(),
        kubescope_hook_url: String::new(),
        kubescope_hook_token: String::new(),
        kubescope_questions_url: String::new(),
        kubescope_chat_links_url: String::new(),
        kubescope_delegations_url: String::new(),
        kubescope_fixes_url: String::new(),
        repo_connections_file: String::new(),
        github_app_id: String::new(),
        github_app_private_key: String::new(),
        github_api_url: "http://127.0.0.1:9".into(),
        platform_alert_channel: String::new(),
        alertmanager_token: None,
        grafana_url: String::new(),
        kubescope_url: String::new(),
        metrics_port: 0,
        forward_timeout: Duration::from_millis(300),
        forward_retry_seconds: 1.0,
        slack_api_url: slack.into(),
    }
}

fn app(cfg: Config) -> Arc<App> {
    let http = reqwest::Client::builder().no_proxy().build().unwrap();
    Arc::new(App::new(cfg, http, Metrics::new().unwrap()))
}

async fn serve(router: Router) -> String {
    let l = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = l.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(l, router).await.unwrap() });
    format!("http://{addr}")
}

/// 받은 본문을 적어 두고, 정해 둔 응답 코드를 차례로 돌려주는 가짜 n8n. delay 만큼 늦게 답한다.
#[derive(Clone, Default)]
struct FakeN8n {
    hits: Arc<Mutex<Vec<Value>>>,
    codes: Arc<Mutex<VecDeque<u16>>>,
    delay: Duration,
}

async fn n8n_hook(State(f): State<FakeN8n>, body: Bytes) -> StatusCode {
    f.hits.lock().unwrap().push(serde_json::from_slice(&body).unwrap_or(Value::Null));
    tokio::time::sleep(f.delay).await;
    StatusCode::from_u16(f.codes.lock().unwrap().pop_front().unwrap_or(200)).unwrap()
}

async fn fake_n8n(codes: &[u16], delay: Duration) -> (String, FakeN8n) {
    let f = FakeN8n { codes: Arc::new(Mutex::new(codes.iter().copied().collect())), delay, ..Default::default() };
    let url = serve(Router::new().route("/hook", post(n8n_hook)).with_state(f.clone())).await;
    (format!("{url}/hook"), f)
}

#[tokio::test]
async fn forward_retries_while_n8n_restarts() {
    let (url, n8n) = fake_n8n(&[503, 200], Duration::ZERO).await;
    let app = app(config(&url, "http://127.0.0.1:9"));
    assert!(forward::forward(&app, &json!({"type": "message"})).await);
    assert_eq!(n8n.hits.lock().unwrap().len(), 2);
    assert_eq!(app.metrics.forward_failures.get(), 0);
}

#[tokio::test]
async fn forward_retries_refused_connection_then_counts_failure() {
    let free = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = free.local_addr().unwrap();
    drop(free);
    let app = app(config(&format!("http://{addr}/hook"), "http://127.0.0.1:9"));
    let started = std::time::Instant::now();
    assert!(!forward::forward(&app, &json!({"type": "message"})).await);
    assert!(started.elapsed() >= Duration::from_millis(900), "1초 기다렸다가 다시 보내야 한다");
    assert_eq!(app.metrics.forward_failures.get(), 1);
}

#[tokio::test]
async fn forward_does_not_retry_timeout_or_client_error() {
    // 시간 초과: n8n 이 이미 받아 처리 중일 수 있어 다시 보내면 두 번 처리된다
    let (url, n8n) = fake_n8n(&[], Duration::from_secs(2)).await;
    let a = app(config(&url, "http://127.0.0.1:9"));
    assert!(!forward::forward(&a, &json!({"type": "message"})).await);
    assert_eq!(n8n.hits.lock().unwrap().len(), 1);
    assert_eq!(a.metrics.forward_failures.get(), 1);
    let (url, n8n) = fake_n8n(&[400], Duration::ZERO).await;
    let a = app(config(&url, "http://127.0.0.1:9"));
    assert!(!forward::forward(&a, &json!({"type": "message"})).await);
    assert_eq!(n8n.hits.lock().unwrap().len(), 1);
}

async fn call(router: &Router, method: &str, path: &str, token: Option<&str>, body: &str) -> (StatusCode, Value) {
    let mut req = Request::builder().method(method).uri(path).header("content-type", "application/json");
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = router.clone().oneshot(req.body(Body::from(body.to_string())).unwrap()).await.unwrap();
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), 1 << 20).await.unwrap();
    (status, serde_json::from_slice(&bytes).unwrap_or(Value::Null))
}

#[tokio::test]
async fn n8n_calls_only_paths_the_router_has() {
    let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/../../n8n/workflows");
    let url = Regex::new(r"__KC_GATEWAY_URL__(/[^\x22]*)").unwrap();
    let concat_mid = Regex::new(r"' \+ .*? \+ '").unwrap();
    let concat_end = Regex::new(r"' \+ .*$").unwrap();
    let mut paths = std::collections::BTreeSet::new();
    for entry in std::fs::read_dir(dir).unwrap() {
        let text = std::fs::read_to_string(entry.unwrap().path()).unwrap();
        for c in url.captures_iter(&text) {
            // n8n 식의 문자열 이어 붙이기('...' + 식 + '...')는 x 로, 쿼리와 식의 끝은 버린다
            let p = concat_mid.replace_all(&c[1], "x");
            let p = concat_end.replace(&p, "x");
            let p = p.split(['?', '\'', ' ', '}', '`', '\\']).next().unwrap_or_default().to_string();
            paths.insert(p);
        }
    }
    assert!(paths.contains("/slack/post") && paths.contains("/audit"), "워크플로에서 gateway 호출을 찾지 못했다: {paths:?}");
    let router = http::router(app(config("http://127.0.0.1:9/hook", "http://127.0.0.1:9")));
    for p in &paths {
        let mut codes = vec![];
        for m in ["POST", "GET", "PUT"] {
            codes.push(call(&router, m, p, None, "{}").await.0);
        }
        assert!(codes.contains(&StatusCode::UNAUTHORIZED), "워크플로가 부르는 {p} 를 라우터가 받지 않는다: {codes:?}");
    }
}

#[tokio::test]
async fn api_checks_token_body_and_blocks() {
    let router = http::router(app(config("http://127.0.0.1:9/hook", "http://127.0.0.1:9")));
    let token = "a".repeat(32);
    assert_eq!(call(&router, "GET", "/healthz", None, "").await.0, StatusCode::OK);
    assert_eq!(call(&router, "GET", "/readyz", None, "").await.0, StatusCode::SERVICE_UNAVAILABLE);
    let (s, body) = call(&router, "POST", "/slack/post", Some("wrong"), "{}").await;
    assert_eq!((s, body), (StatusCode::UNAUTHORIZED, json!({"detail": "unauthorized"})));
    assert_eq!(call(&router, "POST", "/slack/post", Some(&token), "{}").await.0, StatusCode::UNPROCESSABLE_ENTITY);
    assert_eq!(call(&router, "POST", "/slack/post", Some(&token), &"x".repeat(300 * 1024)).await.0, StatusCode::PAYLOAD_TOO_LARGE);
    // 00:19 글: 한 actions 블록에 같은 action_id 둘 → Slack 에 보내지 않고 422
    let dup = json!({"channel": "C1", "text": "t", "blocks": [{"type": "actions", "elements": [
        {"type": "button", "action_id": "sec_delete_pod", "value": "a", "text": {"type": "plain_text", "text": "a"}},
        {"type": "button", "action_id": "sec_delete_pod", "value": "b", "text": {"type": "plain_text", "text": "b"}}]}]});
    let (s, body) = call(&router, "POST", "/slack/post", Some(&token), &dup.to_string()).await;
    assert_eq!(s, StatusCode::UNPROCESSABLE_ENTITY);
    assert!(body["detail"].as_str().unwrap_or("").contains("sec_delete_pod"), "{body}");
    // 채널 없음, ALERT_CHANNEL 없음
    assert_eq!(call(&router, "POST", "/slack/post", Some(&token), r#"{"text": "t"}"#).await.0, StatusCode::BAD_REQUEST);
    // KubeScope 답인데 thread_ts 가 질문 ID 가 아님
    let (s, body) =
        call(&router, "POST", "/slack/post", Some(&token), r#"{"channel": "kubescope", "thread_ts": "1.2", "text": "t"}"#).await;
    assert_eq!((s, body), (StatusCode::BAD_REQUEST, json!({"detail": "kubescope: thread_ts 는 질문 ID"})));
    // 고칠 글이 없는 진행 글 고치기 (KubeScope 화면에서 시작한 수정안): Slack 을 부르지 않고 422 (n8n 은 그대로 다음 노드로)
    let (s, body) = call(&router, "POST", "/slack/update", Some(&token), r#"{"channel": null, "ts": null, "text": "t"}"#).await;
    assert_eq!((s, body), (StatusCode::UNPROCESSABLE_ENTITY, json!({"detail": "channel 과 ts 가 필요합니다"})));
    assert_eq!(call(&router, "POST", "/audit", Some(&token), r#"{"flow": "wf-01", "result": "ok"}"#).await.0, StatusCode::OK);
    // 수정안을 KubeScope 로: 객체만 받고, KubeScope 를 쓰지 않으면 보내지 않고 200 (n8n 흐름을 멈추지 않는다)
    assert_eq!(call(&router, "POST", "/kubescope/fixes", None, "{}").await.0, StatusCode::UNAUTHORIZED);
    assert_eq!(call(&router, "POST", "/kubescope/fixes", Some(&token), "[1]").await.0, StatusCode::UNPROCESSABLE_ENTITY);
    let (s, body) = call(&router, "POST", "/kubescope/fixes", Some(&token), r#"{"id": "0123456789ab"}"#).await;
    assert_eq!((s, body), (StatusCode::OK, json!({"ok": true, "sent": false})));
    assert_eq!(call(&router, "POST", "/kubescope/fixes", Some(&token), "null").await.1, json!({"ok": true, "sent": false}));
    // 저장소 연결 목록을 아직 읽지 않았으면 503
    assert_eq!(call(&router, "GET", "/repos", Some(&token), "").await.0, StatusCode::SERVICE_UNAVAILABLE);
    // agent 토큰은 /repos 와 수정안 다시 보내기만 (Slack·감사에는 쓰지 못한다)
    let agent = "g".repeat(32);
    assert_eq!(call(&router, "GET", "/repos", Some(&agent), "").await.0, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(call(&router, "POST", "/slack/post", Some(&agent), r#"{"channel": "C1", "text": "t"}"#).await.0, StatusCode::UNAUTHORIZED);
    assert_eq!(call(&router, "POST", "/audit", Some(&agent), r#"{"flow": "x"}"#).await.0, StatusCode::UNAUTHORIZED);
    assert_eq!(call(&router, "POST", "/kubescope/fixes", Some(&agent), "{}").await.1, json!({"ok": true, "sent": false}));
    assert_eq!(call(&router, "POST", "/kubescope/fixes", Some(&"h".repeat(32)), "{}").await.0, StatusCode::UNAUTHORIZED);
}

/// 수정안 루프: 아직 확인하지 못한 연결은 503(다시), 규칙·권한 문제는 403(거절). 403 이면 에이전트가 수정안을 끝낸다.
#[tokio::test]
async fn a_connection_not_checked_yet_is_not_a_refusal() {
    let app = app(config("http://127.0.0.1:9/hook", "http://127.0.0.1:9"));
    let conns = parse(&json!({"deploy": {"repo": "o/deploy", "paths": ["apps/*"], "role": "manifests"}})).unwrap();
    *app.repos.write().unwrap() = Some(Arc::new(Broker::new(conns, "", "", "http://127.0.0.1:9", app.http.clone()).0));
    let router = http::router(app.clone());
    let agent = "g".repeat(32);
    let path = "/repos/deploy/github/contents/apps/a.yaml";
    assert_eq!(call(&router, "GET", path, Some(&agent), "").await.0, StatusCode::SERVICE_UNAVAILABLE);
    let listed = call(&router, "GET", "/repos", Some(&agent), "").await.1;
    assert_eq!(
        (&listed["connections"]["deploy"]["agent"]["usable"], &listed["connections"]["deploy"]["agent"]["retry"]),
        (&json!(false), &json!(true))
    );
    // 연결이 다루지 않는 파일은 확인 전에도 거절이다
    assert_eq!(call(&router, "GET", "/repos/deploy/github/contents/x/a.yaml", Some(&agent), "").await.0, StatusCode::FORBIDDEN);
    app.repo_agent.write().unwrap().insert("deploy".into(), Some(Block::fixed("main 에 규칙이 없습니다")));
    assert_eq!(call(&router, "GET", path, Some(&agent), "").await.0, StatusCode::FORBIDDEN);
    let listed = call(&router, "GET", "/repos", Some(&agent), "").await.1;
    assert_eq!(listed["connections"]["deploy"]["agent"], json!({"usable": false, "retry": false, "reason": "main 에 규칙이 없습니다"}));
}

/// 가짜 Slack: Web API(apps.connections.open, reactions.add, chat.postMessage)와 wss.
#[derive(Clone, Default)]
struct FakeSlack {
    calls: Arc<Mutex<Vec<(String, String)>>>,
    ws_url: Arc<Mutex<String>>,
    acks: Arc<Mutex<Vec<Value>>>,
}

async fn slack_api(State(f): State<FakeSlack>, axum::extract::Path(method): axum::extract::Path<String>, body: Bytes) -> axum::Json<Value> {
    f.calls.lock().unwrap().push((method.clone(), String::from_utf8_lossy(&body).to_string()));
    axum::Json(match method.as_str() {
        "apps.connections.open" => json!({"ok": true, "url": f.ws_url.lock().unwrap().clone()}),
        "chat.postMessage" => json!({"ok": true, "channel": "C1", "ts": "9.9"}),
        _ => json!({"ok": true}),
    })
}

#[tokio::test]
async fn socket_mode_acks_forwards_and_reconnects() {
    let (n8n_url, n8n) = fake_n8n(&[], Duration::ZERO).await;
    let slack = FakeSlack::default();
    let api = serve(Router::new().route("/api/{method}", post(slack_api)).with_state(slack.clone())).await;
    let ws = TcpListener::bind("127.0.0.1:0").await.unwrap();
    *slack.ws_url.lock().unwrap() = format!("ws://{}/", ws.local_addr().unwrap());
    let acks = slack.acks.clone();
    tokio::spawn(async move {
        loop {
            let (s, _) = ws.accept().await.unwrap();
            let acks = acks.clone();
            tokio::spawn(async move {
                let mut ws = tokio_tungstenite::accept_async(s).await.unwrap();
                ws.send(Message::text(r#"{"type": "hello"}"#)).await.unwrap();
                let event = json!({"envelope_id": "e1", "type": "events_api", "payload": {"type": "event_callback",
                    "event": {"type": "app_mention", "channel": "C1", "ts": "1.0", "user": "U1", "text": "<@UBOT> 파드 상태 알려줘"}}});
                ws.send(Message::text(event.to_string())).await.unwrap();
                if let Some(Ok(Message::Text(t))) = ws.next().await {
                    acks.lock().unwrap().push(serde_json::from_str(t.as_str()).unwrap_or(Value::Null));
                }
                let _ = ws.send(Message::text(r#"{"type": "disconnect", "reason": "refresh_requested"}"#)).await;
                while ws.next().await.is_some() {}
            });
        }
    });
    let app = app(config(&n8n_url, &format!("{api}/api")));
    let task = tokio::spawn(socket::run(app.clone()));
    // 두 번째 연결까지 (disconnect 뒤 다시 열고, 같은 이벤트를 다시 받는다)
    for _ in 0..100 {
        if slack.acks.lock().unwrap().len() >= 2 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    tokio::time::sleep(Duration::from_millis(300)).await;
    task.abort();
    let acks = slack.acks.lock().unwrap().clone();
    assert!(acks.len() >= 2, "ack {acks:?}");
    assert_eq!(acks[0], json!({"envelope_id": "e1"}));
    let hits = n8n.hits.lock().unwrap().clone();
    assert_eq!(hits.len(), 1, "같은 이벤트는 한 번만 넘긴다: {hits:?}");
    assert_eq!(hits[0]["source"], "mention");
    assert_eq!(hits[0]["text"], "파드 상태 알려줘");
    assert_eq!(hits[0]["thread_id"], "1.0");
    let calls = slack.calls.lock().unwrap().clone();
    assert!(calls.iter().filter(|(m, _)| m == "apps.connections.open").count() >= 2, "{calls:?}");
    assert!(calls.iter().any(|(m, b)| m == "reactions.add" && b.contains("eyes")), "{calls:?}");
}

/// 쪽마다 글 하나씩, 세 쪽짜리 스레드를 주는 가짜 Slack. 네 번째 쪽부터는 오류.
async fn paged_replies(axum::extract::Path(method): axum::extract::Path<String>, body: Bytes) -> axum::Json<Value> {
    let body = String::from_utf8_lossy(&body).to_string();
    axum::Json(match (method.as_str(), body.contains("cursor=p2"), body.contains("cursor=p3")) {
        ("conversations.replies", false, false) => {
            json!({"ok": true, "messages": [{"ts": "1.0", "bot_id": "B", "text": "알림 첫 글"}], "response_metadata": {"next_cursor": "p2"}})
        }
        ("conversations.replies", true, _) => {
            json!({"ok": true, "messages": [{"ts": "2.0", "user": "U", "text": "가운데 글"}], "response_metadata": {"next_cursor": "p3"}})
        }
        ("conversations.replies", _, true) => {
            json!({"ok": true, "messages": [{"ts": "3.0", "bot_id": "B", "text": "승인되어 재시작함"}], "response_metadata": {"next_cursor": ""}})
        }
        _ => json!({"ok": true}),
    })
}

#[tokio::test]
async fn long_thread_is_read_to_the_latest_message() {
    let (n8n_url, n8n) = fake_n8n(&[], Duration::ZERO).await;
    let api = serve(Router::new().route("/api/{method}", post(paged_replies))).await;
    let app = app(config(&n8n_url, &format!("{api}/api")));
    let event =
        json!({"type": "app_mention", "channel": "C1", "ts": "4.0", "thread_ts": "1.0", "user": "U1", "text": "<@UBOT> 이제 됐어?"});
    chat_gateway::events::on_event(app, event).await;
    let hits = n8n.hits.lock().unwrap().clone();
    let history = hits[0]["thread_history"].as_str().unwrap();
    let at = |s: &str| history.find(s).unwrap_or_else(|| panic!("{s} 가 없다: {history}"));
    assert!(at("알림 첫 글") < at("가운데 글") && at("가운데 글") < at("승인되어 재시작함"), "{history}");
}
