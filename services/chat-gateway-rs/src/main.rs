//! chat-gateway 실행. API 8080 (n8n·Alertmanager·kubelet), 지표 9090.
//! 뜨는 순서: 설정 → 지표 → Slack auth.test(실패하면 끝낸다) → Socket Mode·저장소 연결·KubeScope 질문(배경) → API.

use std::path::Path;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use axum::Router;
use axum::http::header;
use axum::response::IntoResponse;
use chat_gateway::app::App;
use chat_gateway::config::Config;
use chat_gateway::metrics::Metrics;
use chat_gateway::repos::broker::{Block, Broker, next_check};
use chat_gateway::repos::check as repos;
use chat_gateway::slack::socket;
use chat_gateway::{events, http, log};
use serde_json::{Map, Value, json};
use tokio::net::TcpListener;

#[tokio::main]
async fn main() -> ExitCode {
    match run().await {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            log::error("exit", json!({"error": e}));
            ExitCode::FAILURE
        }
    }
}

async fn run() -> Result<(), String> {
    let cfg = Config::from_env()?;
    if std::env::var("GITHUB_TOKEN").is_ok_and(|t| !t.is_empty()) {
        log::warn("GITHUB_TOKEN is ignored", json!({"reason": "저장소 연결은 GitHub App 으로만 인증한다. 배포에서 이 변수를 빼도 된다"}));
    }
    let metrics = Metrics::new().map_err(|e| format!("지표: {e}"))?;
    let http_client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .connect_timeout(Duration::from_secs(5))
        .user_agent("kube-chatops-gateway")
        .build()
        .map_err(|e| format!("HTTP 클라이언트: {e}"))?;
    let metrics_port = cfg.metrics_port;
    let app = Arc::new(App::new(cfg, http_client, metrics));

    let metrics_listener = TcpListener::bind(("0.0.0.0", metrics_port)).await.map_err(|e| format!("지표 포트 {metrics_port}: {e}"))?;
    let for_metrics = app.clone();
    let metrics_router = Router::new().fallback(move || {
        let app = for_metrics.clone();
        async move { ([(header::CONTENT_TYPE, "text/plain; version=0.0.4")], app.metrics.render()).into_response() }
    });
    tokio::spawn(async move {
        if let Err(e) = axum::serve(metrics_listener, metrics_router).await {
            log::error("metrics server stopped", json!({"error": e.to_string()}));
        }
    });

    let auth = app.slack.auth_test().await.map_err(|e| format!("slack auth: {e}"))?;
    log::info("slack auth ok", json!({"team": auth.get("team"), "bot_user_id": auth.get("user_id")}));

    tokio::spawn(socket::run(app.clone()));
    tokio::spawn(load_repos(app.clone()));
    if app.cfg.hook_ready() {
        tokio::spawn(events::poll_questions(app.clone()));
        log::info("kubescope questions on", json!({}));
    }

    let listener = TcpListener::bind(("0.0.0.0", 8080)).await.map_err(|e| format!("API 포트 8080: {e}"))?;
    axum::serve(listener, http::router(app)).with_graceful_shutdown(shutdown()).await.map_err(|e| format!("API: {e}"))
}

/// 연결 목록을 읽고 연결마다 한 번 읽어 본다. 설정이 틀려도 Slack 쪽은 떠 있어야 하므로 여기서 죽지 않는다.
async fn load_repos(app: Arc<App>) {
    let path = app.cfg.repo_connections_file.clone();
    let conns = if path.is_empty() || !Path::new(&path).is_file() {
        vec![]
    } else {
        let parsed = std::fs::read_to_string(&path)
            .map_err(|e| e.to_string())
            .and_then(|s| serde_json::from_str::<Value>(&s).map_err(|e| e.to_string()))
            .and_then(|v| repos::parse(&v));
        parsed.unwrap_or_else(|e| {
            log::error("repo connections rejected", json!({"error": chat_gateway::py::take(&e, 300)}));
            vec![]
        })
    };
    let (id, key, api) = (&app.cfg.github_app_id, &app.cfg.github_app_private_key, &app.cfg.github_api_url);
    let (broker, key_error) = Broker::new(conns, id, key, api, app.http.clone());
    if let Some(e) = key_error {
        log::error("github app key rejected", json!({"error": e}));
    }
    let broker = Arc::new(broker);
    if let Ok(mut r) = app.repos.write() {
        *r = Some(broker.clone());
    }
    if !broker.connections.is_empty() && broker.mode() != "none" {
        let probe = broker.probe().await;
        if let Ok(mut p) = app.repo_probe.write() {
            *p = probe;
        }
    }
    let names: Map<String, Value> = broker.connections.iter().map(|c| (c.name.clone(), json!(c.repo))).collect();
    let probe = app.repo_probe.read().map(|p| json!(*p)).unwrap_or(json!({}));
    log::info("repo connections", json!({"auth": broker.mode(), "connections": names, "probe": probe}));
    if app.cfg.agent_repo_token.is_some() && broker.connections.iter().any(|c| c.role.is_some()) {
        tokio::spawn(agent_checks(app.clone(), broker));
    }
}

/// 수정안 루프가 쓰는 연결(role 있음)의 전제를 뜰 때와 1시간마다 확인한다: 기본 브랜치 규칙, 앱 권한(Checks·Actions 읽기).
/// 모자라면 그 연결은 agent 에게 닫히고(이유는 /repos 와 403 에), 지표와 경고 로그가 남는다. 고쳐지면 다음 확인에서 열린다.
/// 막힌 연결이 있으면 한 시간을 기다리지 않는다 (next_check): 뜰 때 GitHub 에 잠깐 닿지 못한 것으로 한 시간 닫히지 않게.
async fn agent_checks(app: Arc<App>, broker: Arc<Broker>) {
    let mut wait = 0;
    loop {
        let mut blocks = vec![];
        for c in broker.connections.iter().filter(|c| c.role.is_some()) {
            let why =
                if c.enabled { broker.agent_problem(c).await } else { Some(Block::fixed("연결이 꺼져 있습니다 (enabled false)")) };
            if let Ok(g) = app.metrics.repo_agent.get_metric_with_label_values(&[c.name.as_str()]) {
                g.set(i64::from(why.is_none()));
            }
            if c.enabled {
                blocks.extend(why.clone());
            }
            let changed = app.repo_agent.read().map(|m| m.get(&c.name) != Some(&why)).unwrap_or(true);
            if changed {
                match &why {
                    None => log::info("repo agent usable", json!({"connection": c.name})),
                    Some(w) => log::warn("repo agent blocked", json!({"connection": c.name, "reason": w.reason, "retry": w.retry})),
                }
            }
            if let Ok(mut m) = app.repo_agent.write() {
                m.insert(c.name.clone(), why);
            }
        }
        wait = next_check(&blocks, wait);
        tokio::time::sleep(Duration::from_secs(wait)).await;
    }
}

async fn shutdown() {
    let term = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut s) => {
                s.recv().await;
            }
            Err(_) => std::future::pending::<()>().await,
        }
    };
    tokio::select! {
        _ = term => {}
        _ = tokio::signal::ctrl_c() => {}
    }
}
