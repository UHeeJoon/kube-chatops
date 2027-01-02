//! Slack Web API. 쓰는 메서드는 일곱 개뿐이라 SDK 없이 reqwest 로 부른다:
//! auth.test, chat.postMessage, chat.postEphemeral, chat.update, conversations.history, conversations.replies, reactions.add, apps.connections.open.
//! 429 면 Retry-After 만큼 한 번 기다려 다시 보낸다. ok:false 는 Slack 의 error 와 errors 를 그대로 담아 돌려준다
//! (n8n 의 실패 알림이 원인을 보이게).

use std::fmt;
use std::time::Duration;

use reqwest::header::{AUTHORIZATION, CONTENT_TYPE, RETRY_AFTER};
use serde_json::{Value, json};

#[derive(Debug)]
pub struct SlackError(pub String);

impl fmt::Display for SlackError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for SlackError {}

pub struct Slack {
    http: reqwest::Client,
    base: String,
    bot_token: String,
    app_token: String,
}

enum Body {
    Json(Value),
    Form(Vec<(&'static str, String)>),
}

/// None 인 값은 보내지 않는다 (slack_sdk 와 같다).
fn drop_nulls(v: Value) -> Value {
    match v {
        Value::Object(m) => Value::Object(m.into_iter().filter(|(_, v)| !v.is_null()).collect()),
        v => v,
    }
}

impl Slack {
    pub fn new(http: reqwest::Client, base: &str, bot_token: &str, app_token: &str) -> Self {
        Self { http, base: base.to_string(), bot_token: bot_token.to_string(), app_token: app_token.to_string() }
    }

    async fn call(&self, method: &str, token: &str, body: Body) -> Result<Value, SlackError> {
        let url = format!("{}/{method}", self.base);
        for attempt in 0..2 {
            let req = self.http.post(&url).header(AUTHORIZATION, format!("Bearer {token}")).timeout(Duration::from_secs(30));
            let req = match &body {
                Body::Json(v) => req.header(CONTENT_TYPE, "application/json; charset=utf-8").body(v.to_string()),
                Body::Form(f) => {
                    let mut s = form_urlencoded::Serializer::new(String::new());
                    for (k, v) in f {
                        s.append_pair(k, v);
                    }
                    req.header(CONTENT_TYPE, "application/x-www-form-urlencoded").body(s.finish())
                }
            };
            let resp = req.send().await.map_err(|e| SlackError(format!("{method}: {}", without_url(&e))))?;
            let status = resp.status();
            if status.as_u16() == 429 && attempt == 0 {
                let wait =
                    resp.headers().get(RETRY_AFTER).and_then(|v| v.to_str().ok()).and_then(|v| v.trim().parse::<u64>().ok()).unwrap_or(1);
                tokio::time::sleep(Duration::from_secs(wait.clamp(1, 30))).await;
                continue;
            }
            let data: Value = resp.json().await.map_err(|_| SlackError(format!("{method}: HTTP {}", status.as_u16())))?;
            if data.get("ok") == Some(&Value::Bool(true)) {
                return Ok(data);
            }
            let error = data.get("error").and_then(Value::as_str).unwrap_or("unknown_error");
            let detail = match data.get("errors").or_else(|| data.get("response_metadata").and_then(|m| m.get("messages"))) {
                Some(e) if !e.is_null() => format!(" {}", crate::py::take(&e.to_string(), 500)),
                _ => String::new(),
            };
            return Err(SlackError(format!("{method}: {error}{detail}")));
        }
        Err(SlackError(format!("{method}: ratelimited")))
    }

    async fn bot(&self, method: &str, args: Value) -> Result<Value, SlackError> {
        self.call(method, &self.bot_token, Body::Json(drop_nulls(args))).await
    }

    pub async fn auth_test(&self) -> Result<Value, SlackError> {
        self.call("auth.test", &self.bot_token, Body::Form(vec![])).await
    }

    /// Socket Mode 로 붙을 wss 주소 (앱 토큰).
    pub async fn connections_open(&self) -> Result<String, SlackError> {
        let data = self.call("apps.connections.open", &self.app_token, Body::Form(vec![])).await?;
        data.get("url")
            .and_then(Value::as_str)
            .map(str::to_string)
            .ok_or_else(|| SlackError("apps.connections.open: url 이 없습니다".into()))
    }

    pub async fn post_message(&self, args: Value) -> Result<Value, SlackError> {
        self.bot("chat.postMessage", args).await
    }

    pub async fn update(&self, args: Value) -> Result<Value, SlackError> {
        self.bot("chat.update", args).await
    }

    pub async fn post_ephemeral(&self, channel: &str, user: &str, text: &str) -> Result<Value, SlackError> {
        self.bot("chat.postEphemeral", json!({"channel": channel, "user": user, "text": text})).await
    }

    pub async fn reactions_add(&self, channel: &str, ts: &str, name: &str) -> Result<Value, SlackError> {
        self.bot("reactions.add", json!({"channel": channel, "timestamp": ts, "name": name})).await
    }

    /// 읽기 메서드는 JSON 본문을 받지 않아 form 으로 보낸다.
    pub async fn history(&self, channel: &str, limit: u32) -> Result<Value, SlackError> {
        let form = vec![("channel", channel.to_string()), ("limit", limit.to_string()), ("include_all_metadata", "true".to_string())];
        self.call("conversations.history", &self.bot_token, Body::Form(form)).await
    }

    /// 스레드 하나의 글 한 쪽 (처음 글 포함, 오래된 순. 다음 쪽은 응답의 `response_metadata.next_cursor`). 권한은 history 와 같다 (channels:history, groups:history).
    pub async fn replies(&self, channel: &str, thread_ts: &str, limit: u32, cursor: Option<&str>) -> Result<Value, SlackError> {
        let mut form = vec![("channel", channel.to_string()), ("ts", thread_ts.to_string()), ("limit", limit.to_string())];
        if let Some(c) = cursor {
            form.push(("cursor", c.to_string()));
        }
        self.call("conversations.replies", &self.bot_token, Body::Form(form)).await
    }
}

/// reqwest 오류 글에서 주소를 뺀다 (토큰은 헤더에 있어 주소에 없지만, 로그를 짧게).
pub fn without_url(e: &reqwest::Error) -> String {
    let kind = if e.is_timeout() {
        "timeout"
    } else if e.is_connect() {
        "connect"
    } else if e.is_request() {
        "request"
    } else {
        "http"
    };
    let mut src: Option<&dyn std::error::Error> = std::error::Error::source(e);
    let mut last = String::new();
    while let Some(s) = src {
        last = s.to_string();
        src = s.source();
    }
    if last.is_empty() { kind.to_string() } else { format!("{kind}: {last}") }
}
