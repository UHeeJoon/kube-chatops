//! mcp-observe: 쿠버네티스·Prometheus·Loki 를 읽기 전용으로 조회하는 MCP 서버.
//!
//! Python 서버 셋(mcp-k8s, mcp-prometheus, mcp-loki)을 하나로 합쳤다. 엔드포인트는 셋 그대로 나눠 둔다:
//!   /k8s/mcp, /prometheus/mcp, /loki/mcp   — 에이전트의 도구 이름(`k8s__get_pod_status` 등)이 바뀌지 않게
//!   /healthz                                — 인증 없음
//!   :9090/metrics                           — 메트릭 (별도 포트)
//!
//! 보안: 토큰은 SHA-256 뒤 상수 시간 비교, Host 허용 목록(DNS rebinding 방지), 요청 본문·시간·동시 처리 상한.
//! 도구 결과의 로그·이벤트 내용은 신뢰할 수 없는 데이터다. 이 서버는 그 안의 지시를 따르지 않는다.

#![forbid(unsafe_code)]

mod common;
mod k8s;
mod loki;
mod prom;
mod promql;

use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use axum::Router;
use axum::extract::{Request, State};
use axum::http::{StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use prometheus::{Encoder, TextEncoder};
use rmcp::ServerHandler;
use rmcp::transport::streamable_http_server::session::local::LocalSessionManager;
use rmcp::transport::streamable_http_server::{StreamableHttpServerConfig, StreamableHttpService};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use tower::limit::GlobalConcurrencyLimitLayer;
use tower_http::limit::RequestBodyLimitLayer;
use tower_http::timeout::TimeoutLayer;

use common::{Metrics, Scope, split_list};

/// MCP 요청 본문 상한. 도구 인자는 몇백 바이트다
const MAX_REQUEST_BYTES: usize = 64 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_CONCURRENT: usize = 64;
const MIN_TOKEN_CHARS: usize = 32;

fn env_or(name: &str, default: &str) -> String {
    std::env::var(name).ok().filter(|v| !v.trim().is_empty()).unwrap_or_else(|| default.to_owned())
}

fn env_num(name: &str, default: i64) -> Result<i64> {
    match std::env::var(name) {
        Ok(v) if !v.trim().is_empty() => v.trim().parse().with_context(|| format!("{name} 는 정수여야 한다")),
        _ => Ok(default),
    }
}

fn digest(bytes: &[u8]) -> [u8; 32] {
    Sha256::digest(bytes).into()
}

/// `Authorization: Bearer <토큰>` 이 맞는지. 길이가 달라도 같은 시간이 걸리게 해시를 비교한다.
fn token_ok(header_value: &[u8], expected: &[u8; 32]) -> bool {
    digest(header_value).ct_eq(expected).into()
}

#[derive(Clone)]
struct Auth {
    expected: [u8; 32],
    metrics: Arc<Metrics>,
}

async fn require_token(State(auth): State<Auth>, request: Request, next: Next) -> Response {
    let got = request.headers().get(header::AUTHORIZATION).map(|v| v.as_bytes()).unwrap_or_default();
    if token_ok(got, &auth.expected) {
        next.run(request).await
    } else {
        auth.metrics.auth_failures.inc();
        (StatusCode::UNAUTHORIZED, [(header::WWW_AUTHENTICATE, "Bearer")], "unauthorized").into_response()
    }
}

/// 클러스터 DNS 이름만 받는다. 포트를 적지 않은 이름은 어느 포트든 맞는다 (rmcp 규칙).
fn allowed_hosts(service: &str, namespace: &str) -> Vec<String> {
    vec![
        service.to_owned(),
        format!("{service}.{namespace}"),
        format!("{service}.{namespace}.svc"),
        format!("{service}.{namespace}.svc.cluster.local"),
        "localhost".to_owned(),
        "127.0.0.1".to_owned(),
    ]
}

fn mcp_service<S>(server: S, hosts: &[String]) -> StreamableHttpService<S, LocalSessionManager>
where
    S: ServerHandler + Clone + Send + Sync + 'static,
{
    StreamableHttpService::new(
        move || Ok(server.clone()),
        Default::default(),
        // 요청마다 독립 (세션 없음): 재시작이나 복제본 증가에 영향이 없다
        StreamableHttpServerConfig::default()
            .with_legacy_session_mode(false)
            .with_json_response(true)
            .with_allowed_hosts(hosts.to_vec())
            // 허용 Origin 은 없다: Origin 헤더가 붙은 요청(브라우저)은 모두 거절한다 (Python SDK 와 같다)
            .enforce_origin_validation()
            .with_max_request_body_bytes(MAX_REQUEST_BYTES),
    )
}

async fn metrics_handler(State(metrics): State<Arc<Metrics>>) -> Response {
    let mut buf = Vec::new();
    if TextEncoder::new().encode(&metrics.registry.gather(), &mut buf).is_err() {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }
    ([(header::CONTENT_TYPE, "text/plain; version=0.0.4")], buf).into_response()
}

/// 라벨이 붙은 네임스페이스를 5분마다 다시 읽는다. 읽기에 실패하면 지난 목록을 그대로 둔다 (잠깐의 API 오류로 범위가 비지 않게).
async fn refresh_scope(k8s: k8s::K8s, scope: Scope, label: String) {
    let mut tick = tokio::time::interval(Duration::from_secs(300));
    tick.tick().await;
    loop {
        tick.tick().await;
        match k8s.labeled_namespaces(&label).await {
            Ok(found) => {
                let mut sorted = found.clone();
                sorted.sort();
                if sorted.as_slice() != scope.list().as_slice() {
                    tracing::info!(label = %label, namespaces = ?sorted, "조회 범위 바뀜 (라벨)");
                }
                scope.replace(found);
            }
            Err(e) => tracing::warn!(label = %label, error = ?e, "라벨 네임스페이스 목록을 못 읽어 지난 범위를 유지"),
        }
    }
}

async fn shutdown_signal() {
    match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
        Ok(mut term) => {
            tokio::select! { _ = term.recv() => {}, _ = tokio::signal::ctrl_c() => {} }
        }
        Err(_) => {
            let _ = tokio::signal::ctrl_c().await;
        }
    }
}

async fn serve() -> Result<()> {
    let token = std::env::var("MCP_TOKEN").unwrap_or_default();
    if token.chars().count() < MIN_TOKEN_CHARS {
        bail!("MCP_TOKEN 이 없거나 너무 짧습니다 ({MIN_TOKEN_CHARS}자 이상). 인증 없이 시작하지 않습니다.");
    }
    let metrics = Arc::new(Metrics::new().context("메트릭 등록")?);
    let auth = Auth { expected: digest(format!("Bearer {token}").as_bytes()), metrics: metrics.clone() };
    drop(token);

    // 조회 범위: OBSERVE_NAMESPACE_LABEL 이 있으면 그 라벨이 붙은 네임스페이스 (5분마다 다시 읽음), 없으면 ALLOWED_NAMESPACES 목록.
    // 라벨은 범위만 정한다. 실제로 읽으려면 그 네임스페이스에 이 계정의 RoleBinding 이 있어야 한다 (배포 저장소에서 사람이 머지).
    let label = env_or("OBSERVE_NAMESPACE_LABEL", "");
    let scope = Scope::new(&env_or("ALLOWED_NAMESPACES", ""));
    if label.is_empty() && scope.list().is_empty() {
        bail!("조회할 네임스페이스가 없습니다. ALLOWED_NAMESPACES(쉼표 목록)나 OBSERVE_NAMESPACE_LABEL(key=value)을 정하세요.");
    }
    // 도구가 네임스페이스 없이 불렸을 때의 값. 정하지 않았고 볼 곳이 하나뿐이면 그곳이다.
    let default_ns = env_or("DEFAULT_NAMESPACE", "");
    let only = scope.list();
    match (default_ns.is_empty(), only.as_slice()) {
        (false, _) => common::set_default_namespace(default_ns),
        (true, [one]) if label.is_empty() => common::set_default_namespace(one.clone()),
        _ => {}
    }
    let http = common::http_client().context("HTTP 클라이언트")?;

    let kube_client = kube::Client::try_default().await.context("쿠버네티스 클라이언트 (in-cluster 설정)")?;
    let k8s = k8s::K8s::new(kube_client, scope.clone(), metrics.clone()).context("k8s 도구")?;
    if !label.is_empty() {
        let found = k8s.labeled_namespaces(&label).await.map_err(|e| anyhow::anyhow!("라벨 {label} 네임스페이스 목록: {e:?}"))?;
        tracing::info!(label = %label, namespaces = ?found, "조회 범위 (라벨)");
        scope.replace(found);
        tokio::spawn(refresh_scope(k8s.clone(), scope.clone(), label));
    }
    // 주소를 주지 않은 백엔드의 엔드포인트는 열지 않는다
    let prometheus_url = env_or("PROMETHEUS_URL", "");
    let prom = prom::Prom::new(
        http.clone(),
        prom::PromConfig {
            base_url: prometheus_url.clone(),
            alert_namespaces: split_list(&env_or("ALERT_NAMESPACES", "")),
            metric_prefixes: split_list(&env_or("ALLOWED_METRIC_PREFIXES", "node_,kube_node_")),
            max_range_minutes: env_num("MCP_MAX_RANGE_MINUTES", 1440)?,
            max_series: usize::try_from(env_num("MCP_MAX_SERIES", 20)?).context("MCP_MAX_SERIES")?,
            max_points: env_num("MCP_MAX_POINTS", 60)?,
        },
        scope.clone(),
        metrics.clone(),
    );
    let loki_url = env_or("LOKI_URL", "");
    let loki = loki::Loki::new(
        http,
        loki::LokiConfig {
            base_url: loki_url.clone(),
            max_range_minutes: env_num("MCP_MAX_RANGE_MINUTES", 1440)?,
            security_max_range_minutes: env_num("MCP_SECURITY_MAX_RANGE_MINUTES", 10080)?,
            max_lines: env_num("MCP_MAX_LINES", 100)?,
            waf_selector: env_or("WAF_LOKI_SELECTOR", ""),
            tetragon_selector: env_or("TETRAGON_LOKI_SELECTOR", ""),
            judge_selector: env_or("JUDGE_LOKI_SELECTOR", ""),
            max_concurrent: u32::try_from(env_num("LOKI_MAX_CONCURRENT", 4)?).context("LOKI_MAX_CONCURRENT")?,
        },
        scope,
        metrics.clone(),
    )
    .context("loki 도구")?;

    let hosts = allowed_hosts(&env_or("SERVICE_NAME", "mcp-observe"), &env_or("POD_NAMESPACE", "mcp"));
    let mut endpoints = Router::new().nest_service("/k8s/mcp", mcp_service(k8s, &hosts));
    if !prometheus_url.is_empty() {
        endpoints = endpoints.nest_service("/prometheus/mcp", mcp_service(prom, &hosts));
    }
    if !loki_url.is_empty() {
        endpoints = endpoints.nest_service("/loki/mcp", mcp_service(loki, &hosts));
    }
    tracing::info!(prometheus = !prometheus_url.is_empty(), loki = !loki_url.is_empty(), "켠 엔드포인트");
    let protected = endpoints
        .layer(middleware::from_fn_with_state(auth, require_token))
        .layer(GlobalConcurrencyLimitLayer::new(MAX_CONCURRENT))
        .layer(TimeoutLayer::with_status_code(StatusCode::REQUEST_TIMEOUT, REQUEST_TIMEOUT))
        .layer(RequestBodyLimitLayer::new(MAX_REQUEST_BYTES));
    // /healthz 는 한도 밖에 둔다: 느린 Loki 호출로 칸이 차도 liveness 가 실패해 처리 중인 요청까지 끊기지 않게
    let api = Router::new().route("/healthz", get(|| async { "ok" })).merge(protected);
    let metrics_app = Router::new().route("/metrics", get(metrics_handler)).with_state(metrics);

    let port: u16 = env_or("PORT", "8080").parse().context("PORT")?;
    let metrics_port: u16 = env_or("METRICS_PORT", "9090").parse().context("METRICS_PORT")?;
    let api_listener = tokio::net::TcpListener::bind(SocketAddr::from(([0, 0, 0, 0], port))).await?;
    let metrics_listener = tokio::net::TcpListener::bind(SocketAddr::from(([0, 0, 0, 0], metrics_port))).await?;
    tracing::info!(port, metrics_port, "mcp-observe ready");
    tokio::select! {
        r = axum::serve(api_listener, api).with_graceful_shutdown(shutdown_signal()) => r?,
        r = axum::serve(metrics_listener, metrics_app) => r?,
    }
    Ok(())
}

fn main() -> Result<()> {
    tracing_subscriber::fmt().json().with_target(false).init();
    // 일이 가벼워 작업 스레드 둘이면 충분하다 (스레드마다 스택 메모리)
    let runtime = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().context("tokio 런타임")?;
    runtime.block_on(serve())
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, clippy::indexing_slicing)]
mod tests {
    use super::*;

    #[test]
    fn token_compare() {
        let expected = digest(b"Bearer 0123456789abcdef0123456789abcdef");
        assert!(token_ok(b"Bearer 0123456789abcdef0123456789abcdef", &expected));
        for bad in [
            &b""[..],
            b"Bearer",
            b"Bearer 0123456789abcdef0123456789abcdee",
            b"bearer 0123456789abcdef0123456789abcdef",
            b"0123456789abcdef0123456789abcdef",
        ] {
            assert!(!token_ok(bad, &expected), "{:?}", String::from_utf8_lossy(bad));
        }
    }

    #[test]
    fn hosts_are_cluster_names_only() {
        let hosts = allowed_hosts("mcp-observe", "mcp");
        assert!(hosts.contains(&"mcp-observe.mcp.svc".to_owned()));
        assert!(!hosts.is_empty(), "빈 목록은 rmcp 가 모든 Host 를 받는다");
        assert!(hosts.iter().all(|h| !h.contains('*')));
    }

    #[test]
    fn env_numbers_are_strict() {
        assert_eq!(env_num("MCP_OBSERVE_TEST_UNSET", 7).unwrap(), 7);
    }
}
