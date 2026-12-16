//! KubeScope 채널로 함께 보내기와 KubeScope 질문의 답.
//!
//! n8n 이 Slack 에 보내는 글 가운데 `kubescope` 정보(제목, 알림 라벨, 스레드)를 붙인 것만 KubeScope 의
//! 받는 주소(`/hooks/messages`)에도 보낸다. KubeScope 가 라벨로 채널을 고른다.
//! Slack 전송이 먼저이고, 여기서 실패해도 Slack 쪽 결과는 바뀌지 않는다.

use std::collections::HashMap;
use std::sync::LazyLock;

use regex::{Captures, Regex};
use serde_json::{Map, Value, json};

use crate::py;

/// KubeScope 채널의 질문은 n8n 에 channel_id 가 이 값, thread_id 가 질문 스레드(첫 질문 ID)로 간다.
/// n8n 이 이 channel 로 /slack/post·/slack/update 를 부르면 Slack 대신 KubeScope 의 그 스레드에 답으로 넣는다.
pub const CHANNEL: &str = "kubescope";

fn re(p: &str) -> Option<Regex> {
    Regex::new(p).ok()
}

// 라벨은 KubeScope 가 채널을 고르는 데만 쓴다. 이름 규칙에 맞는 것만, 값은 짧게.
static LABEL: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[a-zA-Z_][a-zA-Z0-9_]*$"));
static SLACK_LINK: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"<(https?://[^|>\s]+)(?:\|([^>]*))?>"));
static SCHEME: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^https?://"));
static MENTION: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"<[@#!][^>]*>"));
static UNKNOWN_EMOJI: LazyLock<Option<Regex>> = LazyLock::new(|| re(r":[a-z0-9_+-]+:"));
static BLANK_LINES: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"\n{3,}"));
static KEY: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^ks-([0-9]{1,18})-[0-9a-f]{12}$"));
static ACTION: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^(act|sec|mlops|policy|fix)_[a-z_]{1,40}$"));
static KS_MENTION: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"<@kubescope:([0-9a-f-]{36})>"));

fn matches(r: &Option<Regex>, s: &str) -> bool {
    r.as_ref().is_some_and(|r| r.is_match(s))
}

fn replace_all(r: &Option<Regex>, s: &str, with: &str) -> String {
    match r {
        Some(r) => r.replace_all(s, with).into_owned(),
        None => s.to_string(),
    }
}

// 알림 글의 상태 표시와 결과 표시. 없는 이름은 지워지므로 n8n 이 쓰는 것은 모두 둔다.
const EMOJI: &[(&str, &str)] = &[
    (":lock:", "🔒"),
    (":warning:", "⚠️"),
    (":red_circle:", "🔴"),
    (":large_orange_circle:", "🟠"),
    (":large_yellow_circle:", "🟡"),
    (":large_green_circle:", "🟢"),
    (":large_blue_circle:", "🔵"),
    (":white_circle:", "⚪"),
    (":white_check_mark:", "✅"),
    (":x:", "❌"),
    (":mag:", "🔍"),
    (":hourglass_flowing_sand:", "⏳"),
    (":no_entry:", "⛔"),
    (":gear:", "⚙️"),
    (":rocket:", "🚀"),
    (":shield:", "🛡️"),
    (":arrows_counterclockwise:", "🔄"),
    (":wastebasket:", "🗑️"),
    (":no_bell:", "🔕"),
];

/// n8n 이 붙이는 KubeScope 용 정보. 모양이 틀리면 보내지 않는다 (Slack 전송은 그대로).
#[derive(Clone, Debug)]
pub struct Meta {
    pub kind: String,
    pub title: String,
    pub thread: String,
    pub severity: String,
    pub labels: Map<String, Value>,
}

impl Meta {
    pub fn parse(raw: &Value) -> Result<Self, String> {
        let o = raw.as_object().ok_or("kubescope 는 객체여야 합니다")?;
        let text = |key: &str, default: Option<&str>, max: usize| -> Result<String, String> {
            match o.get(key) {
                None => default.map(str::to_string).ok_or_else(|| format!("{key}: 필요합니다")),
                Some(Value::String(s)) if py::char_len(s) <= max => Ok(s.clone()),
                Some(Value::String(_)) => Err(format!("{key}: {max}자를 넘습니다")),
                Some(_) => Err(format!("{key}: 글이어야 합니다")),
            }
        };
        let kind = text("kind", Some("bot"), usize::MAX)?;
        if kind != "bot" && kind != "answer" {
            return Err("kind: bot 또는 answer".into());
        }
        let labels = match o.get("labels") {
            None => Map::new(),
            Some(Value::Object(m)) if m.values().all(Value::is_string) => m.clone(),
            Some(_) => return Err("labels: 글 값만 받는 객체여야 합니다".into()),
        };
        Ok(Self {
            kind,
            title: text("title", None, 300)?,
            thread: text("thread", Some(""), 100)?,
            severity: text("severity", Some(""), 30)?,
            labels,
        })
    }
}

/// `(?<![\w*])\*([^*\n]+)\*(?![\w*])` 를 앞뒤 글자를 보며 지운다 (regex 크레이트에 lookaround 가 없다).
fn strip_bold(s: &str) -> String {
    let cs: Vec<char> = s.chars().collect();
    let blocks = |c: Option<&char>| c.is_some_and(|c| c.is_alphanumeric() || *c == '_' || *c == '*');
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while let Some(&c) = cs.get(i) {
        if c == '*' && !blocks(i.checked_sub(1).and_then(|p| cs.get(p))) {
            let mut j = i + 1;
            while cs.get(j).is_some_and(|c| *c != '*' && *c != '\n') {
                j += 1;
            }
            if j > i + 1 && cs.get(j) == Some(&'*') && !blocks(cs.get(j + 1)) {
                out.extend(cs.get(i + 1..j).unwrap_or_default());
                i = j + 1;
                continue;
            }
        }
        out.push(c);
        i += 1;
    }
    out
}

/// Slack mrkdwn 을 읽을 수 있는 글로 바꾸고, 링크를 따로 꺼낸다.
pub fn plain(text: &str) -> (String, Vec<Value>) {
    let mut links: Vec<(String, String)> = Vec::new();
    let out = match SLACK_LINK.as_ref() {
        Some(r) => r
            .replace_all(text, |c: &Captures| {
                let url = c.get(1).map_or("", |m| m.as_str()).to_string();
                let label = py::strip(c.get(2).map_or("", |m| m.as_str())).to_string();
                // Slack 은 도메인처럼 보이는 글(kube-chatops.io/runtime-guard)을 스스로 링크로 바꾼다. 이름이 주소 그대로면 글로만 둔다.
                if !label.is_empty() && replace_all(&SCHEME, &url, "") == label {
                    return label;
                }
                if links.len() < 10 && links.iter().all(|(_, u)| *u != url) {
                    let shown = py::take(&label, 100);
                    links.push((if shown.is_empty() { "링크".into() } else { shown }, url.clone()));
                }
                if label.is_empty() { url } else { label }
            })
            .into_owned(),
        None => text.to_string(),
    };
    let mut out = replace_all(&MENTION, &out, "");
    for (k, v) in EMOJI {
        out = out.replace(k, v);
    }
    let out = replace_all(&UNKNOWN_EMOJI, &out, ""); // 모르는 이모지 이름은 뺀다
    let out = strip_bold(&out); // *굵게* (KubeScope 는 글만 보인다)
    let out = out.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&");
    let out = replace_all(&BLANK_LINES, &out, "\n\n");
    let links = links.into_iter().map(|(label, url)| json!({"label": label, "url": url})).collect();
    (py::strip(&out).to_string(), links)
}

fn s_of(v: &Value, key: &str) -> String {
    v.get(key).map(py::pystr).unwrap_or_default()
}

/// blocks 가 있으면 section(글과 근거 칸)·context 의 글을 이어 붙이고, 없으면 text.
pub fn body_text(text: &str, blocks: Option<&[Value]>) -> String {
    let mut parts: Vec<String> = Vec::new();
    for b in blocks.unwrap_or_default() {
        let kind = b.get("type").and_then(Value::as_str);
        if kind == Some("section")
            && let Some(t) = b.get("text").filter(|t| t.is_object())
        {
            parts.push(s_of(t, "text"));
        }
        if kind == Some("section")
            && let Some(fs) = b.get("fields").and_then(Value::as_array)
        {
            // 근거 칸("*이름*\n값") → "이름: 값" 한 줄씩
            let lines: Vec<String> = fs.iter().filter(|f| f.is_object()).map(|f| s_of(f, "text").replacen('\n', ": ", 1)).collect();
            parts.push(lines.join("\n"));
        } else if kind == Some("context") {
            for e in b.get("elements").and_then(Value::as_array).into_iter().flatten() {
                if e.is_object() {
                    parts.push(s_of(e, "text"));
                }
            }
        }
    }
    let joined = parts.into_iter().filter(|p| !p.is_empty()).collect::<Vec<_>>().join("\n\n");
    if joined.is_empty() { text.to_string() } else { joined }
}

/// 답 하나의 이름. Slack 의 ts 자리에 돌려주고, 고칠 때 이 값으로 같은 답을 찾는다.
pub fn new_key(thread: &str) -> Result<String, String> {
    if !py::is_digits(thread) {
        return Err("thread 는 질문 ID".into());
    }
    let n = thread.trim_start_matches('0');
    let mut bytes = [0u8; 6];
    ring::rand::SecureRandom::fill(&ring::rand::SystemRandom::new(), &mut bytes).map_err(|_| "난수를 만들지 못했습니다".to_string())?;
    let hex: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
    Ok(format!("ks-{}-{hex}", if n.is_empty() { "0" } else { n }))
}

pub fn key_thread(key: &str) -> Result<u64, String> {
    KEY.as_ref()
        .and_then(|r| r.captures(key))
        .and_then(|c| c.get(1))
        .and_then(|m| m.as_str().parse().ok())
        .ok_or_else(|| "KubeScope 답의 key 가 아닙니다".to_string())
}

/// KubeScope 질문에 대한 답 (n8n 이 Slack 에 쓰듯 보낸 글). run 은 마지막 답에만: KubeScope 가 감사 기록에 남긴다.
pub fn answer(reply_to: u64, key: &str, text: &str, blocks: Option<&[Value]>, run: Option<Value>) -> Value {
    let (body, links) = plain(&body_text(text, blocks));
    let first = py::take(py::first_line(&body).unwrap_or("답"), 120);
    let mut out = json!({"kind": "answer", "reply_to": reply_to, "key": key, "title": if first.is_empty() { "답".to_string() } else { first },
                         "text": py::take(&body, 4000), "links": links});
    if let (Some(run), Some(o)) = (run.filter(py::is_true), out.as_object_mut()) {
        o.insert("run".into(), run);
    }
    out
}

pub const RUN_MAX: usize = 32_000;

/// Python `float(v)` 후 NaN·너무 큰 값은 0.
fn num(v: Option<&Value>) -> f64 {
    let x = match v {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::Bool(b)) => Some(if *b { 1.0 } else { 0.0 }),
        Some(Value::String(s)) => py::strip(s).replace('_', "").parse::<f64>().ok(),
        _ => None,
    };
    match x {
        Some(x) if !x.is_nan() && x.abs() < 1e9 => x,
        _ => 0.0,
    }
}

fn float(x: f64) -> Value {
    serde_json::Number::from_f64(x).map_or(Value::Null, Value::Number)
}

/// n8n 이 답에 붙인 실행 내역 (kubescope.run). 모양이 틀리면 버리고, 너무 크면 도구 인자를 뺀다 (답은 그대로 보낸다).
pub fn run_of(meta: Option<&Value>) -> Option<Value> {
    let run = meta?.get("run")?.as_object()?;
    let text = |k: &str, n: usize| py::take(&py::text_or_empty(run.get(k)), n);
    let tools: Vec<Value> = run
        .get("tools")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter(|t| t.is_object())
        .take(50)
        .map(|t| {
            json!({"tool": py::take(&py::text_or_empty(t.get("tool")), 120),
                   "args": t.get("args").filter(|a| a.is_object()).cloned().unwrap_or(json!({})),
                   "status": py::take(&py::text_or_empty(t.get("status")), 10),
                   "ms": num(t.get("ms")) as i64})
        })
        .collect();
    let denied: Vec<Value> = match run.get("denied") {
        Some(Value::Array(a)) => a.iter().map(|x| Value::String(py::take(&py::pystr(x), 120))).take(50).collect(),
        Some(Value::String(s)) => s.chars().map(|c| Value::String(c.to_string())).take(50).collect(),
        _ => vec![],
    };
    let mut out = json!({
        "result": text("result", 40),
        "seconds": float(num(run.get("seconds"))),
        "cost_usd": float(num(run.get("cost_usd"))),
        "llm_calls": num(run.get("llm_calls")) as i64,
        "tool_calls": num(run.get("tool_calls")) as i64,
        "model": text("model", 80),
        "stopped_by": text("stopped_by", 40),
        "tools": tools,
        "denied": denied,
    });
    // 인자가 큰 도구 호출이 많으면 인자를 뺀다
    if py::char_len(&py::dumps(&out, false, false)) > RUN_MAX
        && let Some(ts) = out.get_mut("tools").and_then(Value::as_array_mut)
    {
        for t in ts {
            if let Some(o) = t.as_object_mut() {
                o.insert("args".into(), json!({}));
            }
        }
    }
    Some(out)
}

/// KubeScope 도 같은 한도. 정책 제안 버튼의 값(id·틀·값 JSON)이 들어가야 한다.
pub const VALUE_MAX: usize = 500;

fn txt(x: Option<&Value>) -> String {
    match x {
        Some(v) if v.is_object() => s_of(v, "text"),
        _ => String::new(),
    }
}

/// Slack 카드의 버튼(actions 블록)을 KubeScope 버튼으로. 조치·보안·학습·정책 제안·수정안 버튼만, 확인 창 문구까지.
/// 주소로 가는 버튼(url, 예: MLflow)은 n8n 에 넘길 일이 없어 빼고, 값이 한도를 넘는 버튼도 뺀다 (잘린 값은 거절된다).
pub fn actions(blocks: Option<&[Value]>) -> Vec<Value> {
    let mut out = Vec::new();
    for b in blocks.unwrap_or_default() {
        if b.get("type").and_then(Value::as_str) != Some("actions") {
            continue;
        }
        for e in b.get("elements").and_then(Value::as_array).into_iter().flatten() {
            let id = e.get("action_id").map(py::pystr).unwrap_or_default();
            if !e.is_object()
                || e.get("type").and_then(Value::as_str) != Some("button")
                || !matches(&ACTION, &id)
                || py::truthy(e.get("url"))
            {
                continue;
            }
            let value = e.get("value").map(py::pystr).unwrap_or_default();
            if py::char_len(&value) > VALUE_MAX {
                continue;
            }
            let label = py::take(&plain(&txt(e.get("text"))).0, 75);
            let mut a = Map::new();
            a.insert("id".into(), e.get("action_id").cloned().unwrap_or(Value::Null));
            a.insert("value".into(), Value::String(value));
            a.insert(
                "label".into(),
                if label.is_empty() { e.get("action_id").cloned().unwrap_or(Value::Null) } else { Value::String(label) },
            );
            if let Some(style) = e.get("style").filter(|s| *s == "primary" || *s == "danger") {
                a.insert("style".into(), style.clone());
            }
            if let Some(c) = e.get("confirm").filter(|c| c.is_object()) {
                a.insert(
                    "confirm".into(),
                    json!({"title": py::take(&plain(&txt(c.get("title"))).0, 100), "text": py::take(&plain(&txt(c.get("text"))).0, 600),
                           "ok": py::take(&plain(&txt(c.get("confirm"))).0, 30)}),
                );
            }
            out.push(Value::Object(a));
        }
    }
    out.truncate(5);
    out
}

/// KubeScope 에 맡겼다가 버튼을 누르면 돌려받는 원래 Slack 글. n8n 이 카드를 고칠 때 원래 블록이 필요하다.
pub fn origin(channel: &str, ts: &str, thread: &str, text: &str, blocks: Option<&[Value]>) -> Value {
    json!({"channel": channel, "ts": ts, "thread": thread, "text": text, "blocks": blocks.unwrap_or_default()})
}

pub fn payload(meta: &Meta, text: &str, blocks: Option<&[Value]>, key: &str, origin: Option<&Value>) -> Value {
    let (body, links) = plain(&body_text(text, blocks));
    let labels: Map<String, Value> = meta
        .labels
        .iter()
        .take(40)
        .filter(|(k, _)| matches(&LABEL, k))
        .map(|(k, v)| (k.clone(), Value::String(py::take(&py::pystr(v), 300))))
        .collect();
    let title = py::take(&plain(&meta.title).0, 300);
    let mut out = json!({"kind": meta.kind, "thread": meta.thread, "severity": meta.severity, "title": if title.is_empty() { "챗봇".to_string() } else { title },
                         "text": py::take(&body, 4000), "labels": labels, "links": links});
    if !key.is_empty()
        && meta.kind == "bot"
        && let Some(o) = out.as_object_mut()
    {
        o.insert("key".into(), Value::String(key.to_string()));
        o.insert("actions".into(), Value::Array(actions(blocks)));
        if let Some(w) = origin.filter(|w| py::is_true(w)) {
            o.insert("origin".into(), w.clone());
        }
    }
    out
}

/// Slack 카드를 고치면 KubeScope 의 같은 글(있으면)도 고친다. 제목·라벨은 그대로 둔다.
pub fn update(key: &str, text: &str, blocks: Option<&[Value]>, origin: Value) -> Value {
    let (body, links) = plain(&body_text(text, blocks));
    json!({"kind": "bot", "title": "-", "key": key, "update_only": true, "text": py::take(&body, 4000), "links": links,
           "actions": actions(blocks), "origin": origin})
}

/// Slack 스레드에 단 글(상세 조사, 수정안 진행, 바뀌는 줄)을 KubeScope 의 같은 카드 아래 답글로. parent 는 스레드의 첫 글(ts).
/// KubeScope 는 그 key 의 챗봇 글이 있는 채널에만 넣고, 없으면 버린다. 답글의 버튼도 같이 넘겨 KubeScope 에서 누를 수 있게 한다.
pub fn reply(parent: &str, key: &str, text: &str, blocks: Option<&[Value]>, origin: Value) -> Value {
    let (body, links) = plain(&body_text(text, blocks));
    let first = py::take(body.lines().find(|l| !l.trim().is_empty()).unwrap_or("").trim(), 300);
    json!({"kind": "bot", "title": if first.is_empty() { "답글".to_string() } else { first }, "key": key, "parent": parent,
           "text": py::take(&body, 4000), "links": links, "actions": actions(blocks), "origin": origin})
}

/// n8n 이 승인한 사람을 <@user_id> 로 쓴다. KubeScope 사용자는 Slack 사용자가 아니므로 이름으로 바꾼다.
pub fn names(text: &str, known: &HashMap<String, String>) -> String {
    match KS_MENTION.as_ref() {
        Some(r) => r
            .replace_all(text, |c: &Captures| {
                let id = c.get(1).map_or("", |m| m.as_str());
                format!("*{}* (KubeScope)", known.get(id).map_or("KubeScope 사용자", String::as_str))
            })
            .into_owned(),
        None => text.to_string(),
    }
}

/// 블록 안의 글까지 names 를 적용한다.
pub fn rename(value: &Value, known: &HashMap<String, String>) -> Value {
    match value {
        Value::String(s) if s.contains("<@kubescope:") => Value::String(names(s, known)),
        Value::Array(a) => Value::Array(a.iter().map(|v| rename(v, known)).collect()),
        Value::Object(o) => Value::Object(o.iter().map(|(k, v)| (k.clone(), rename(v, known))).collect()),
        v => v.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bold_strip_follows_python_lookaround() {
        assert_eq!(strip_bold("*a* *b*"), "a b");
        assert_eq!(strip_bold("a*b*c"), "a*b*c");
        assert_eq!(strip_bold("*한글*다음"), "*한글*다음");
        assert_eq!(strip_bold("**"), "**");
        assert_eq!(strip_bold("*a**b*"), "*a**b*");
        assert_eq!(strip_bold("(*a*)"), "(a)");
        assert_eq!(strip_bold("*g\nh*"), "*g\nh*");
    }

    #[test]
    fn reply_keeps_parent_and_fix_buttons() {
        let blocks = vec![
            json!({"type": "section", "text": {"type": "mrkdwn", "text": "*수정안* · PR 을 올릴 수 있음"}}),
            json!({"type": "actions", "elements": [
                {"type": "button", "action_id": "act_fix_pr", "value": "f3a9c1aa00bb", "text": {"type": "plain_text", "text": "PR 올리기"}},
                {"type": "button", "action_id": "fix_make", "value": "812", "text": {"type": "plain_text", "text": "수정안 만들기"}},
                {"type": "button", "action_id": "other_x", "value": "1", "text": {"type": "plain_text", "text": "모름"}}]}),
        ];
        let out = reply("171.2", "171.5", "수정안", Some(&blocks), origin("C1", "171.5", "171.2", "수정안", Some(&blocks)));
        let get = |k: &str| out.get(k).and_then(Value::as_str).unwrap_or_default();
        assert_eq!(get("parent"), "171.2");
        assert_eq!(get("key"), "171.5");
        assert_eq!(get("kind"), "bot");
        assert_eq!(get("title"), "수정안 · PR 을 올릴 수 있음");
        let ids: Vec<&str> = out
            .get("actions")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(|a| a.get("id").and_then(Value::as_str))
            .collect();
        assert_eq!(ids, ["act_fix_pr", "fix_make"]);
        assert_eq!(out.get("origin").and_then(|o| o.get("thread")).and_then(Value::as_str), Some("171.2"));
    }

    #[test]
    fn new_key_round_trips() {
        let k = new_key("0042").unwrap_or_default();
        assert_eq!(key_thread(&k), Ok(42));
        assert!(new_key("4a").is_err());
        assert!(new_key("").is_err());
    }
}
