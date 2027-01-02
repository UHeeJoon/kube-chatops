//! 받은 것을 n8n 으로: Slack 멘션·DM·버튼 클릭, KubeScope 채널의 질문·버튼.
//! 판단(권한, 의도 분류)은 n8n 과 agent 가 한다. 여기서는 공통 이벤트 JSON 으로 바꿔 넘기기만 한다.

use std::sync::{Arc, LazyLock};
use std::time::Duration;

use regex::Regex;
use reqwest::header::AUTHORIZATION;
use serde_json::{Value, json};

use crate::app::App;
use crate::forward::{forward, is_link};
use crate::kubescope;
use crate::log;
use crate::metrics::Metrics;
use crate::py;
use crate::slack::api::without_url;
use crate::slack::layout;

static SLACK_MENTION: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"<@[A-Z0-9]+>").ok());

/// 멘션(<@U...>)을 지우고 공백을 정리한다.
fn clean_text(text: &str) -> String {
    let t = match SLACK_MENTION.as_ref() {
        Some(r) => r.replace_all(text, "").into_owned(),
        None => text.to_string(),
    };
    py::strip(&t).to_string()
}

fn str_of<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

const BUSY: &str = "지금은 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.";

/// Socket Mode 의 events_api 이벤트 하나.
pub async fn on_event(app: Arc<App>, event: Value) {
    match str_of(&event, "type") {
        Some("app_mention") => handle_message(&app, &event, "mention").await,
        // 채널 메시지는 app_mention 으로 따로 오므로 DM 만 처리한다
        Some("message") if str_of(&event, "channel_type") == Some("im") => handle_message(&app, &event, "dm").await,
        _ => {}
    }
}

async fn handle_message(app: &App, event: &Value, kind: &str) {
    if py::truthy(event.get("bot_id")) || py::truthy(event.get("subtype")) {
        return;
    }
    let (Some(channel), Some(ts)) = (str_of(event, "channel"), str_of(event, "ts")) else { return };
    if !app.first_time(&format!("{channel}:{ts}")) {
        return;
    }
    Metrics::inc(&app.metrics.events, &[kind]);
    let thread_ts = str_of(event, "thread_ts").filter(|t| !t.is_empty()).unwrap_or(ts);
    let text = clean_text(str_of(event, "text").unwrap_or(""));
    let user = str_of(event, "user").unwrap_or("");
    let team = str_of(event, "team").or_else(|| str_of(event, "user_team")).unwrap_or("");
    if text == LINK || text == UNLINK {
        let reply = format!(
            "{}\n다음부터는 `/kube 연결`, `/kube 해제` 로 채널에 글을 남기지 않고 할 수 있습니다.",
            link_text(app, user, team, text == UNLINK).await
        );
        if let Err(e) = app.slack.post_ephemeral(channel, user, &reply).await {
            log::warn("link reply failed", json!({"error": e.to_string()}));
        }
        return;
    }
    // 셋은 서로 기다릴 것이 없어 함께 한다.
    // - 받았다는 표시. 권한(reactions:write)이 없어도 흐름은 계속
    // - 묻는 사람의 KubeScope 권한 (계정을 연결한 사람만). 없으면 n8n·agent 가 봇 권한으로 조회한다
    // - 스레드 안에서 부르면 앞 글 (에이전트가 기억하지 못하는 알림·결과 카드·사람의 글)
    let (_, delegation, history) =
        tokio::join!(app.slack.reactions_add(channel, ts, "eyes"), app.chat_delegation(team, user, &text), async {
            if thread_ts != ts { thread_history(app, channel, thread_ts, ts).await } else { None }
        });
    let payload = json!({
        "platform": "slack",
        "type": "message",
        "source": kind,
        "user_id": event.get("user").cloned().unwrap_or(Value::Null),
        "channel_id": channel,
        "thread_id": thread_ts,
        "message_ts": ts,
        "text": text,
        "delegation": delegation.unwrap_or(Value::Null),
        "thread_history": history,
    });
    if !forward(app, &payload).await
        && let Err(e) = app.slack.post_message(json!({"channel": channel, "thread_ts": thread_ts, "text": BUSY})).await
    {
        log::warn("busy reply failed", json!({"error": e.to_string()}));
    }
}

/// 스레드를 읽는 쪽 수와 한 쪽의 글 수. Slack 은 오래된 글부터 주므로, 첫 쪽만 읽으면 긴 스레드의 최근 글이 빠진다.
const THREAD_PAGES: usize = 5;
const THREAD_PAGE_SIZE: u32 = 200;

/// 스레드의 앞 글. 5초 안에 읽은 데까지 쓰고, 하나도 못 읽으면(권한, Slack 오류) None 으로 두고 질문은 그대로 넘긴다.
async fn thread_history(app: &App, channel: &str, thread_ts: &str, current_ts: &str) -> Option<String> {
    let mut msgs: Vec<Value> = Vec::new();
    let read = async {
        let mut cursor: Option<String> = None;
        for _ in 0..THREAD_PAGES {
            let mut page = app.slack.replies(channel, thread_ts, THREAD_PAGE_SIZE, cursor.as_deref()).await.map_err(|e| e.to_string())?;
            cursor = next_cursor(&page);
            if let Some(Value::Array(more)) = page.get_mut("messages").map(Value::take) {
                msgs.extend(more);
            }
            if cursor.is_none() {
                break;
            }
        }
        Ok::<(), String>(())
    };
    let failed = match tokio::time::timeout(Duration::from_secs(5), read).await {
        Ok(Ok(())) => None,
        Ok(Err(e)) => Some(e),
        Err(_) => Some("timeout".to_string()),
    };
    if let Some(error) = failed {
        log::warn("thread history failed", json!({"error": error, "read": msgs.len()}));
    }
    crate::slack::thread::history_text(&msgs, current_ts)
}

fn next_cursor(page: &Value) -> Option<String> {
    page.pointer("/response_metadata/next_cursor").and_then(Value::as_str).filter(|c| !c.is_empty()).map(str::to_string)
}

const LINK: &str = "계정 연결";
const UNLINK: &str = "계정 연결 해제";

/// `/kube` 의 하위 명령.
#[derive(Debug, PartialEq)]
enum Command {
    Link,
    Unlink,
    Status,
    Help,
    Unknown,
}

fn parse_command(text: &str) -> Command {
    match py::strip(text).split_whitespace().next().unwrap_or("") {
        "연결" | "link" => Command::Link,
        "해제" | "연결해제" | "unlink" => Command::Unlink,
        "권한" | "상태" | "whoami" | "status" => Command::Status,
        "" | "도움" | "도움말" | "help" => Command::Help,
        _ => Command::Unknown,
    }
}

const HELP: &str = "*`/kube` 명령* (답은 본인에게만 보입니다)\n\
    • `/kube 연결` — KubeScope 계정을 연결합니다. 연결하면 질문을 본인의 KubeScope 권한으로 조회합니다.\n\
    • `/kube 해제` — 연결을 끊습니다. 질문은 봇 권한으로 조회합니다.\n\
    • `/kube 권한` — 지금 질문에 쓰이는 권한을 보여 줍니다.\n\
    질문과 조사는 지금처럼 `@봇 …` 으로 합니다.";

/// Slack 의 slash_commands 하나. 답은 response_url 로 본인에게만 보이게 보낸다 (봇이 없는 채널·DM 에서도 된다).
pub async fn on_command(app: Arc<App>, payload: Value) {
    Metrics::inc(&app.metrics.events, &["command"]);
    let user = str_of(&payload, "user_id").unwrap_or("");
    let team = str_of(&payload, "team_id").unwrap_or("");
    let text = match parse_command(str_of(&payload, "text").unwrap_or("")) {
        Command::Link => link_text(&app, user, team, false).await,
        Command::Unlink => link_text(&app, user, team, true).await,
        Command::Status => status_text(&app, user, team).await,
        Command::Help => HELP.to_string(),
        Command::Unknown => format!("모르는 명령입니다.\n{HELP}"),
    };
    let Some(url) = str_of(&payload, "response_url").filter(|u| is_response_url(u)) else {
        log::warn("command without response_url", json!({"command": str_of(&payload, "command")}));
        return;
    };
    let body = json!({"response_type": "ephemeral", "text": text});
    match app.http.post(url).timeout(app.cfg.forward_timeout).json(&body).send().await {
        Ok(r) if r.status().is_success() => {}
        Ok(r) => log::warn("command reply failed", json!({"status": r.status().as_u16()})),
        Err(e) => log::warn("command reply failed", json!({"error": without_url(&e)})),
    }
}

/// response_url 은 Slack 이 준 주소만 부른다.
fn is_response_url(url: &str) -> bool {
    url.starts_with("https://hooks.slack.com/")
}

/// 계정 연결·해제. KubeScope 가 만든 10분짜리 일회용 링크를 묻는 사람에게만 보이게 보낸다.
/// 링크를 KubeScope 에 로그인한 브라우저에서 열어 확인하면 이 Slack 계정의 질문은 그 사람의 권한으로 조회한다.
/// 링크는 Slack 사용자 ID 에 묶여 있고 본인에게만 보이므로, 다른 사람이 남의 Slack 계정을 자기 KubeScope 계정에 붙일 수 없다.
async fn link_text(app: &App, user: &str, team: &str, remove: bool) -> String {
    let body = json!({"provider": "slack", "team": team, "user": user});
    if user.is_empty() || team.is_empty() {
        "이 메시지에서 Slack 사용자 정보를 읽지 못해 계정 연결을 할 수 없습니다.".to_string()
    } else if remove {
        match app.hook_call(&format!("{}/remove", app.cfg.kubescope_chat_links_url), &body).await {
            Ok(v) if v.get("removed") == Some(&Value::Bool(true)) => {
                "KubeScope 계정 연결을 끊었습니다. 이제 질문은 봇 권한으로 조회합니다.".to_string()
            }
            Ok(_) => "연결된 KubeScope 계정이 없습니다.".to_string(),
            Err(e) => {
                log::warn("kubescope unlink failed", json!({"error": e}));
                "지금은 계정 연결을 끊을 수 없습니다. 잠시 후 다시 시도해 주세요.".to_string()
            }
        }
    } else {
        match app.hook_call(&app.cfg.kubescope_chat_links_url, &body).await {
            Ok(v) => match v.get("url").and_then(Value::as_str) {
                Some(url) => format!(
                    "KubeScope 에 로그인한 브라우저에서 10분 안에 아래 링크를 열어 확인하면 연결됩니다. \
                     연결하면 질문을 본인의 KubeScope 권한으로 조회합니다. 링크는 다른 사람에게 보내지 마세요.\n{url}"
                ),
                None => "지금은 계정 연결을 할 수 없습니다. 잠시 후 다시 시도해 주세요.".to_string(),
            },
            Err(e) => {
                log::warn("kubescope link failed", json!({"error": e}));
                "지금은 계정 연결을 할 수 없습니다. 잠시 후 다시 시도해 주세요.".to_string()
            }
        }
    }
}

/// `/kube 권한`: 이어진 KubeScope 사용자와 질문에 쓰일 범위. KubeScope 는 이 확인으로 토큰을 만들지 않는다.
async fn status_text(app: &App, user: &str, team: &str) -> String {
    if user.is_empty() || team.is_empty() {
        return "이 요청에서 Slack 사용자 정보를 읽지 못했습니다.".to_string();
    }
    let body = json!({"provider": "slack", "team": team, "user": user});
    match app.hook_call(&format!("{}/status", app.cfg.kubescope_chat_links_url), &body).await {
        Ok(v) => describe_status(&v),
        Err(e) => {
            log::warn("kubescope link status failed", json!({"error": e}));
            "지금은 권한을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.".to_string()
        }
    }
}

fn names(v: &Value, key: &str) -> Vec<String> {
    v.get(key).and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect()).unwrap_or_default()
}

fn describe_status(v: &Value) -> String {
    if v.get("linked") != Some(&Value::Bool(true)) {
        return "연결된 KubeScope 계정이 없어 질문은 봇 권한으로 조회합니다. `/kube 연결` 로 연결하면 본인의 권한으로 조회합니다."
            .to_string();
    }
    let who = str_of(v, "user").filter(|u| !u.is_empty()).unwrap_or("(이름 없음)");
    let Some(scope) = v.get("scope").filter(|s| s.is_object()) else {
        return format!(
            "KubeScope 사용자 *{who}* 에 연결되어 있습니다. 지금은 조회 범위를 정하지 못해 질문에서 아무것도 조회하지 않습니다."
        );
    };
    let list = |key: &str| {
        let n = names(scope, key);
        if n.is_empty() { "없음".to_string() } else { n.join(", ") }
    };
    format!(
        "KubeScope 사용자 *{who}* 에 연결되어 있습니다. 질문은 이 사람의 권한으로 조회합니다.\n\
         • 리소스·이벤트: {}\n• 로그: {}\n• 사용량: {}\n• 노드 같은 클러스터 리소스: {}\n\
         실제 조회는 이 가운데 봇에게 열린 네임스페이스로 한 번 더 줄어듭니다.",
        list("namespaces"),
        list("logs"),
        list("metrics"),
        if scope.get("cluster") == Some(&Value::Bool(true)) { "볼 수 있음" } else { "볼 수 없음" },
    )
}

/// Socket Mode 의 interactive(block_actions) 하나.
pub async fn on_action(app: Arc<App>, body: Value) {
    if str_of(&body, "type") != Some("block_actions") {
        return;
    }
    let action = body.get("actions").and_then(Value::as_array).and_then(|a| a.first()).cloned().unwrap_or(json!({}));
    // 링크 버튼(대응 문서, KubeScope, Grafana, MLflow)은 Slack 이 주소를 열어 준다. 받았다는 응답만 하고 n8n 에 넘기지 않는다
    let action_id = action.get("action_id").filter(|v| py::is_true(v)).map(py::pystr).unwrap_or_default();
    if py::truthy(action.get("url")) || is_link(&action_id) {
        Metrics::inc(&app.metrics.events, &["link_click"]);
        return;
    }
    let msg = body.get("message").filter(|m| py::is_true(m)).cloned().unwrap_or(json!({}));
    let channel = body.get("channel").and_then(|c| c.get("id")).cloned().unwrap_or(Value::Null);
    let user = body.get("user").and_then(|u| u.get("id")).cloned().unwrap_or(Value::Null);
    Metrics::inc(&app.metrics.events, &["button_click"]);
    let thread = msg.get("thread_ts").filter(|t| py::is_true(t)).or_else(|| msg.get("ts")).cloned().unwrap_or(Value::Null);
    let payload = json!({
        "platform": "slack",
        "type": "button_click",
        "user_id": user,
        "channel_id": channel,
        "thread_id": thread,
        "message_ts": msg.get("ts").cloned().unwrap_or(Value::Null),
        // 버튼이 달린 글의 내용. n8n 이 버튼을 누른 뒤 그 글을 고칠 때(승격 진행·완료 표시) 원래 블록이 필요하다
        "message": {"text": msg.get("text").cloned().unwrap_or(Value::Null), "blocks": layout::from_slack(Some(&msg))},
        "action": {"id": action.get("action_id").cloned().unwrap_or(Value::Null), "value": action.get("value").cloned().unwrap_or(Value::Null)},
    });
    if !forward(&app, &payload).await
        && let Some(ch) = channel.as_str().filter(|c| !c.is_empty())
        && let Err(e) = app.slack.post_ephemeral(ch, user.as_str().unwrap_or(""), "버튼 처리에 실패했습니다.").await
    {
        log::warn("ephemeral reply failed", json!({"error": e.to_string()}));
    }
}

/// KubeScope 질문 하나를 Slack 메시지와 같은 모양으로 n8n 에 넘긴다. 역할은 n8n 이 질문만(viewer) 으로 정한다.
async fn ask(app: &App, q: &Value) {
    let thread = [q.get("thread"), q.get("id")].into_iter().find(|v| py::truthy(*v)).flatten().map(py::pystr).unwrap_or_default();
    if !py::is_digits(&thread) {
        Metrics::inc(&app.metrics.questions, &["invalid"]);
        return;
    }
    let scope = q.get("scope").filter(|s| s.is_object()).cloned().unwrap_or(json!({}));
    let token = q.get("token").filter(|t| py::is_true(t)).cloned().unwrap_or(Value::Null);
    let payload = json!({
        "platform": "kubescope",
        "type": "message",
        "source": "kubescope",
        "user_id": format!("kubescope:{}", py::take(&q.get("user").map(py::pystr).unwrap_or_default(), 64)),
        "channel_id": kubescope::CHANNEL,
        "thread_id": thread,
        "message_ts": q.get("id").map(py::pystr).unwrap_or_default(),
        "text": py::take(&q.get("text").map(py::pystr).unwrap_or_default(), 4000),
        // 챗봇은 묻는 사람의 권한을 넘지 않는다: KubeScope 가 준 질문 하나짜리 토큰과 조회 범위를 그대로 넘긴다.
        // KubeScope 가 범위를 주지 않으면 빈 범위 (에이전트는 KubeScope 질문에 범위가 없으면 아무것도 조회하지 않는다)
        "delegation": {"token": token, "scope": scope},
        // KubeScope 가 스레드의 앞 글을 주면 그대로 (Slack 과 같은 길이 상한)
        "thread_history": q.get("history").and_then(Value::as_str).map(|h| py::take(h, crate::slack::thread::MAX_CHARS)),
    });
    if forward(app, &payload).await {
        Metrics::inc(&app.metrics.questions, &["forwarded"]);
        return;
    }
    Metrics::inc(&app.metrics.questions, &["forward_failed"]);
    let sent = match (kubescope::new_key(&thread), thread.parse::<u64>()) {
        (Ok(key), Ok(reply_to)) => app.kubescope_answer(reply_to, &key, BUSY, None, None).await,
        (Err(e), _) => Err(e),
        (_, Err(e)) => Err(e.to_string()),
    };
    if let Err(e) = sent {
        log::warn("kubescope answer failed", json!({"error": e}));
    }
}

/// KubeScope 화면에서 시작한 수정안 요청(비용·네트워크 정책). Slack 글이 없고, 값은 KubeScope 가 만든 인계서다.
pub const FIX_REQUEST: &str = "fix_request";

/// KubeScope 에서 누른 버튼을 n8n 에 넘길 모양으로. 채널 글의 버튼은 그 글의 Slack 자리(채널·ts)가 있어야 하고,
/// 화면에서 시작한 수정안 요청은 Slack 자리 없이 넘긴다 (진행은 KubeScope 수정안 화면에서 본다).
/// 누른 사람의 권한은 KubeScope 가 확인했으므로 operator 로 보낸다. 제안 확인·허용 대상·승인 정책은 n8n·agent 가 그대로 한다.
pub fn act_payload(a: &Value) -> Option<Value> {
    let o = a.get("origin").filter(|o| o.is_object()).cloned().unwrap_or(json!({}));
    let user = py::take(&a.get("user").map(py::pystr).unwrap_or_default(), 64);
    let action = a.get("action").map(py::pystr).unwrap_or_default();
    let page = action == FIX_REQUEST;
    if user.is_empty() || (!page && (!py::truthy(o.get("channel")) || !py::truthy(o.get("ts")))) {
        return None;
    }
    let channel = if page { Value::Null } else { o.get("channel").cloned().unwrap_or(Value::Null) };
    let ts = if page { Value::Null } else { o.get("ts").cloned().unwrap_or(Value::Null) };
    let thread = o.get("thread").filter(|t| !page && py::is_true(t)).cloned().unwrap_or_else(|| ts.clone());
    Some(json!({
        "platform": "kubescope",
        "type": "button_click",
        "user_id": format!("kubescope:{user}"),
        "kubescope_role": "operator",
        "channel_id": channel,
        "thread_id": thread,
        "message_ts": ts,
        "message": {"text": o.get("text").cloned().unwrap_or(Value::Null), "blocks": o.get("blocks").cloned().unwrap_or(Value::Null)},
        "action": {"id": action, "value": a.get("value").map(py::pystr).unwrap_or_default()},
    }))
}

async fn act(app: &App, a: &Value) {
    let Some(payload) = act_payload(a) else {
        Metrics::inc(&app.metrics.actions, &["invalid"]);
        return;
    };
    let user = py::take(&a.get("user").map(py::pystr).unwrap_or_default(), 64);
    let name = a.get("userName").filter(|n| py::is_true(n)).map(py::pystr).unwrap_or_else(|| "KubeScope 사용자".into());
    app.remember_name(&user, &py::take(&name, 60));
    if forward(app, &payload).await {
        Metrics::inc(&app.metrics.actions, &["forwarded"]);
        return;
    }
    Metrics::inc(&app.metrics.actions, &["forward_failed"]);
    let channel = payload.get("channel_id").cloned().unwrap_or(Value::Null);
    if channel.is_null() {
        return; // 화면에서 시작한 요청: 알릴 Slack 글이 없다. KubeScope 는 수정안이 생기지 않은 것으로 안다
    }
    let text = format!("KubeScope 에서 {} 님이 누른 버튼을 처리하지 못했습니다. 잠시 후 다시 눌러 주세요.", app.name_of(&user));
    let thread = payload.get("thread_id").cloned().unwrap_or(Value::Null);
    let _ = app.slack.post_message(json!({"channel": channel, "thread_ts": thread, "text": text})).await;
}

/// KubeScope 가 질문을 기다렸다 준다 (최대 20초). 실패하면 점점 늦춰 다시 묻는다.
pub async fn poll_questions(app: Arc<App>) {
    let mut backoff = 1.0_f64;
    loop {
        let got = async {
            let resp = app
                .http
                .get(&app.cfg.kubescope_questions_url)
                .query(&[("wait", "20")])
                .header(AUTHORIZATION, format!("Bearer {}", app.cfg.kubescope_hook_token))
                .timeout(Duration::from_secs(40))
                .send()
                .await
                .map_err(|e| without_url(&e))?;
            if resp.status().as_u16() != 200 {
                return Err(format!("KubeScope 응답 {}", resp.status().as_u16()));
            }
            resp.json::<Value>().await.map_err(|e| without_url(&e))
        }
        .await;
        let got = match got {
            Ok(g) => {
                backoff = 1.0;
                g
            }
            Err(e) => {
                // KubeScope 가 잠시 없어도 Slack 쪽은 계속
                Metrics::inc(&app.metrics.questions, &["poll_error"]);
                log::warn("kubescope questions failed", json!({"error": e, "retry_in": backoff}));
                tokio::time::sleep(Duration::from_secs_f64(backoff)).await;
                backoff = (backoff * 2.0).min(60.0);
                continue;
            }
        };
        for q in got.get("items").and_then(Value::as_array).into_iter().flatten().filter(|q| q.is_object()) {
            ask(&app, q).await;
        }
        for a in got.get("actions").and_then(Value::as_array).into_iter().flatten().filter(|a| a.is_object()) {
            act(&app, a).await;
        }
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn act_payload_needs_a_slack_place_except_page_fix_requests() {
        let btn = json!({"user": "u1", "action": "act_restart", "value": "x", "origin": {"channel": "C1", "ts": "1.2", "thread": "1.0"}});
        let p = act_payload(&btn).unwrap_or_default();
        assert_eq!(
            (
                p.get("channel_id").cloned().unwrap_or_default(),
                p.get("thread_id").cloned().unwrap_or_default(),
                p.get("kubescope_role").cloned().unwrap_or_default()
            ),
            (json!("C1"), json!("1.0"), json!("operator"))
        );
        assert!(act_payload(&json!({"user": "u1", "action": "act_restart", "origin": {}})).is_none());
        // 화면에서 시작한 수정안: Slack 자리 없이 넘긴다 (자리를 보내도 쓰지 않는다)
        let page = act_payload(&json!({"user": "u1", "action": "fix_request", "value": "{}", "origin": {"channel": "C9", "ts": "9.9"}}))
            .unwrap_or_default();
        assert!(
            page.is_object()
                && page.get("channel_id").cloned().unwrap_or_default().is_null()
                && page.get("message_ts").cloned().unwrap_or_default().is_null()
                && page.get("thread_id").cloned().unwrap_or_default().is_null()
        );
        assert_eq!(page.get("action").cloned().unwrap_or_default(), json!({"id": "fix_request", "value": "{}"}));
        assert!(act_payload(&json!({"action": "fix_request", "origin": {}})).is_none()); // 누른 사람이 없으면 버린다
    }

    use super::*;

    #[test]
    fn parses_commands() {
        assert_eq!(parse_command(""), Command::Help);
        assert_eq!(parse_command("  연결 "), Command::Link);
        assert_eq!(parse_command("link"), Command::Link);
        assert_eq!(parse_command("해제"), Command::Unlink);
        assert_eq!(parse_command("권한"), Command::Status);
        assert_eq!(parse_command("whoami"), Command::Status);
        assert_eq!(parse_command("도움"), Command::Help);
        assert_eq!(parse_command("삭제 pod"), Command::Unknown);
    }

    #[test]
    fn only_slack_response_urls() {
        assert!(is_response_url("https://hooks.slack.com/commands/T1/1/abc"));
        assert!(!is_response_url("http://hooks.slack.com/commands/T1/1/abc"));
        assert!(!is_response_url("https://hooks.slack.com.evil.example/x"));
        assert!(!is_response_url("http://backend.kubescope.svc:8080/hooks/delegations"));
    }

    #[test]
    fn describes_status() {
        assert!(describe_status(&json!({"linked": false})).contains("봇 권한"));
        let none = describe_status(&json!({"linked": true, "user": "김개발"}));
        assert!(none.contains("김개발") && none.contains("아무것도 조회하지 않습니다"));
        let full = describe_status(&json!({"linked": true, "user": "김개발",
            "scope": {"namespaces": ["demo", "monitoring"], "logs": ["demo"], "metrics": [], "cluster": true}}));
        assert!(full.contains("리소스·이벤트: demo, monitoring"));
        assert!(full.contains("로그: demo"));
        assert!(full.contains("사용량: 없음"));
        assert!(full.contains("클러스터 리소스: 볼 수 있음"));
    }
}
