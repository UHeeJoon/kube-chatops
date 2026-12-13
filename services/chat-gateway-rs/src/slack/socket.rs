//! Slack Socket Mode: apps.connections.open 으로 받은 wss 주소에 붙어 이벤트를 받는다 (공개 엔드포인트 없음).
//!
//! - 봉투(envelope)마다 바로 ack 하고, 처리는 따로 돌린다 (n8n 이 재시작 중이면 넘기기가 90초까지 걸린다).
//! - `disconnect` 를 받거나 연결이 끊기면 새 주소를 받아 다시 연다 (1초에서 60초까지 늘림). 다시 여는 동안 /readyz 는 503.
//! - 30초마다 ping 을 보내고, 90초 동안 아무것도 오지 않으면 끊긴 것으로 본다.

use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use tokio::time::{Instant, interval, sleep};
use tokio_tungstenite::tungstenite::Message;

use crate::app::App;
use crate::events;
use crate::log;

const PING_EVERY: Duration = Duration::from_secs(30);
const DEAD_AFTER: Duration = Duration::from_secs(90);

pub async fn run(app: Arc<App>) {
    let mut backoff = Duration::from_secs(1);
    loop {
        match session(&app).await {
            Ok(reason) => log::info("socket mode closed", json!({"reason": reason})),
            Err(e) => log::warn("socket mode failed", json!({"error": e, "retry_in": backoff.as_secs()})),
        }
        let was_up = app.socket_up.swap(false, Ordering::SeqCst);
        if was_up {
            backoff = Duration::from_secs(1);
        }
        sleep(backoff).await;
        backoff = (backoff * 2).min(Duration::from_secs(60));
    }
}

/// 연결 하나. 정상으로 끝나면 이유, 실패면 오류.
async fn session(app: &Arc<App>) -> Result<String, String> {
    let url = app.slack.connections_open().await.map_err(|e| e.to_string())?;
    let (mut ws, _) = tokio_tungstenite::connect_async(url.as_str()).await.map_err(|e| format!("connect: {e}"))?;
    let mut ping = interval(PING_EVERY);
    ping.tick().await;
    let mut last = Instant::now();
    loop {
        tokio::select! {
            msg = ws.next() => {
                last = Instant::now();
                let text = match msg {
                    None => return Ok("stream ended".into()),
                    Some(Err(e)) => return Err(format!("read: {e}")),
                    Some(Ok(Message::Text(t))) => t,
                    Some(Ok(Message::Close(_))) => return Ok("closed by slack".into()),
                    Some(Ok(_)) => continue, // ping·pong·binary
                };
                let Ok(env) = serde_json::from_str::<Value>(text.as_str()) else { continue };
                if let Some(id) = env.get("envelope_id").and_then(Value::as_str) {
                    ws.send(Message::text(json!({"envelope_id": id}).to_string())).await.map_err(|e| format!("ack: {e}"))?;
                }
                match env.get("type").and_then(Value::as_str) {
                    Some("hello") => {
                        app.socket_up.store(true, Ordering::SeqCst);
                        log::info("socket mode connected", json!({}));
                    }
                    Some("disconnect") => {
                        let reason = env.get("reason").and_then(Value::as_str).unwrap_or("").to_string();
                        let _ = ws.close(None).await;
                        return Ok(format!("disconnect: {reason}"));
                    }
                    Some("events_api") => {
                        if let Some(event) = env.get("payload").and_then(|p| p.get("event")).cloned() {
                            tokio::spawn(events::on_event(app.clone(), event));
                        }
                    }
                    Some("slash_commands") => {
                        if let Some(payload) = env.get("payload").cloned() {
                            tokio::spawn(events::on_command(app.clone(), payload));
                        }
                    }
                    Some("interactive") => {
                        if let Some(payload) = env.get("payload").cloned() {
                            tokio::spawn(events::on_action(app.clone(), payload));
                        }
                    }
                    _ => {}
                }
            }
            _ = ping.tick() => {
                if last.elapsed() > DEAD_AFTER {
                    return Err("응답 없음".into());
                }
                ws.send(Message::Ping(Vec::new().into())).await.map_err(|e| format!("ping: {e}"))?;
            }
        }
    }
}
