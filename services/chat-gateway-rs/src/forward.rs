//! Slack·KubeScope → n8n 넘기기.
//!
//! n8n 이 재시작 중이라 닿지 않으면(연결 거절·끊김·502/503/504) 잠시 뒤 다시 보낸다.
//! 시간 초과는 다시 보내지 않는다: n8n 이 이미 받아 처리 중일 수 있어서 두 번 처리될 수 있다.
//! 끝내 못 넘긴 것만 실패로 센다 (알림 AiopsSlackForwardFailing). 배포로 n8n 이 잠깐 내려가는 것은 실패가 아니다.

use std::time::Duration;

use reqwest::header::{AUTHORIZATION, CONTENT_TYPE};
use serde_json::{Value, json};

use crate::app::App;
use crate::log;
use crate::slack::api::without_url;

/// 링크 버튼의 action_id (n8n·알림 함수가 url 과 함께 붙인다). Slack 이 주소를 열어 주므로 n8n 에 넘기지 않는다.
pub fn is_link(action_id: &str) -> bool {
    matches!(action_id, "mlops_link" | "policy_link") || action_id.starts_with("alert_")
}

/// 다시 넘기기 전에 기다릴 시간들: 1, 2, 4, 8, 15, 15 ... 초, 합이 total 을 넘지 않게.
/// n8n 은 Recreate 라 배포 때 1~2분 내려간다. 90초면 보통의 재시작을 덮는다.
pub fn delays(total: f64) -> Vec<f64> {
    let mut out = Vec::new();
    let mut sum = 0.0;
    let mut step = 1.0_f64;
    while sum + step <= total {
        out.push(step);
        sum += step;
        step = (step * 2.0).min(15.0);
    }
    out
}

enum Failure {
    /// 아직 받을 수 없다 (연결 안 됨, 끊김, 502/503/504). 다시 보내도 두 번 처리되지 않는다.
    Retry(String),
    Fatal(String),
}

pub async fn forward(app: &App, payload: &Value) -> bool {
    let mut what = serde_json::Map::new();
    for k in ["type", "source", "user_id", "channel_id", "thread_id"] {
        what.insert(k.into(), payload.get(k).cloned().unwrap_or(Value::Null));
    }
    what.insert("action".into(), payload.get("action").and_then(|a| a.get("id")).cloned().unwrap_or(Value::Null));
    let with = |extra: Value| {
        let mut m = what.clone();
        if let Value::Object(e) = extra {
            m.extend(e);
        }
        Value::Object(m)
    };
    let delays = delays(app.cfg.forward_retry_seconds);
    let body = payload.to_string();
    let mut attempt = 0;
    loop {
        let sent = app
            .http
            .post(&app.cfg.n8n_webhook_url)
            .header(AUTHORIZATION, format!("Bearer {}", app.cfg.n8n_webhook_token))
            .header(CONTENT_TYPE, "application/json")
            .timeout(app.cfg.forward_timeout)
            .body(body.clone())
            .send()
            .await;
        let failure = match sent {
            Ok(r) if matches!(r.status().as_u16(), 502..=504) => Failure::Retry(format!("n8n 응답 {}", r.status().as_u16())),
            Ok(r) if r.status().as_u16() >= 300 => Failure::Fatal(format!("n8n 응답 {}", r.status().as_u16())),
            Ok(_) => {
                log::info("forwarded", with(json!({"attempts": attempt + 1})));
                return true;
            }
            Err(e) if e.is_timeout() => Failure::Fatal(without_url(&e)),
            Err(e) => Failure::Retry(without_url(&e)),
        };
        let err = match failure {
            Failure::Retry(e) => match delays.get(attempt) {
                Some(wait) => {
                    log::warn("forward retry", with(json!({"attempt": attempt + 1, "error": e})));
                    tokio::time::sleep(Duration::from_secs_f64(*wait)).await;
                    attempt += 1;
                    continue;
                }
                None => e,
            },
            Failure::Fatal(e) => e,
        };
        app.metrics.forward_failures.inc();
        log::error("forward failed", with(json!({"attempts": attempt + 1, "error": err})));
        return false;
    }
}
