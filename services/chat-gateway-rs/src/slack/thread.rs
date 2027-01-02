//! 스레드의 앞 글을 분류기·에이전트에게 줄 짧은 글로 만든다.
//!
//! 에이전트는 자기가 답한 스레드만 대화를 기억한다. 알림 글, 반복 알림 안내, 결과 카드, 사람끼리 나눈 글에서 봇을 부르면
//! 앞 글을 몰라 "그 파드는?" 같은 말을 새 질문으로 다뤘다. 그래서 봇을 부른 글이 스레드 안에 있으면 앞 글을 함께 넘긴다.
//! 사람 이름과 ID 는 넣지 않는다 (`사람`, `봇` 으로만 적는다).

use std::sync::LazyLock;

use jiff::Timestamp;
use jiff::tz::{Offset, TimeZone};
use regex::Regex;
use serde_json::Value;

use crate::py;

/// 멘션(<@U…>, <@U…|이름>)은 사람 ID 라 지운다.
static MENTION: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"<@[A-Z0-9]+(\|[^>]*)?>").ok());

/// 넘기는 앞 글의 최대 길이 (글자). 넘치면 첫 글과 마지막 글들을 남긴다.
pub const MAX_CHARS: usize = 8000;
/// 글 하나의 최대 길이. 긴 보고서 하나가 다른 글을 다 밀어내지 않게 한다.
const MAX_ONE: usize = 1500;

/// 블록(section, fields, context, header, rich_text)의 글을 모은다. 봇 카드는 `text` 가 제목뿐이다.
fn block_text(block: &Value, out: &mut Vec<String>) {
    let mut push = |v: Option<&Value>| {
        if let Some(s) = v.and_then(|t| t.get("text")).and_then(Value::as_str) {
            let s = py::strip(s);
            if !s.is_empty() {
                out.push(s.to_string());
            }
        }
    };
    match block.get("type").and_then(Value::as_str) {
        Some("section") | Some("header") => {
            push(block.get("text"));
            for f in block.get("fields").and_then(Value::as_array).into_iter().flatten() {
                push(Some(f));
            }
        }
        Some("context") => {
            for e in block.get("elements").and_then(Value::as_array).into_iter().flatten() {
                push(Some(e));
            }
        }
        Some("rich_text") => {
            let mut s = String::new();
            collect_rich(block, &mut s);
            let s = py::strip(&s);
            if !s.is_empty() {
                out.push(s.to_string());
            }
        }
        _ => {}
    }
}

fn collect_rich(v: &Value, s: &mut String) {
    if let Some(t) = v.get("text").and_then(Value::as_str) {
        s.push_str(t);
    }
    for e in v.get("elements").and_then(Value::as_array).into_iter().flatten() {
        collect_rich(e, s);
    }
}

/// 글 하나를 한 줄로. 블록이 있으면 블록의 글, 없으면 `text`.
pub fn message_text(msg: &Value) -> String {
    let mut parts = Vec::new();
    for b in msg.get("blocks").and_then(Value::as_array).into_iter().flatten() {
        block_text(b, &mut parts);
    }
    // 사람의 글은 rich_text 와 text 가 같다. 봇 카드는 text 가 제목이라 블록에 없으면 앞에 둔다.
    let text = py::strip(msg.get("text").and_then(Value::as_str).unwrap_or("")).to_string();
    if !text.is_empty() && !parts.iter().any(|p| p.contains(&text)) {
        parts.insert(0, text);
    }
    let joined = parts.join(" / ");
    let joined = match MENTION.as_ref() {
        Some(r) => r.replace_all(&joined, "").into_owned(),
        None => joined,
    };
    py::take(py::strip(&py::collapse_spaces(&joined)), MAX_ONE)
}

/// `conversations.replies` 의 글들 → `봇(01-02 14:03): …` / `사람(…): …` 줄 (한국 시각. 어느 일이 먼저였는지, 조회 시각과 견주려면 있어야 한다). 지금 글(current_ts)과 그 뒤 글은 뺀다. 앞 글이 없으면 None.
pub fn history_text(messages: &[Value], current_ts: &str) -> Option<String> {
    let lines: Vec<String> = messages
        .iter()
        .filter(|m| m.get("ts").and_then(Value::as_str).is_some_and(|ts| ts_before(ts, current_ts)))
        .filter_map(|m| {
            let text = message_text(m);
            if text.is_empty() {
                return None;
            }
            let who = if py::truthy(m.get("bot_id")) || m.get("subtype").and_then(Value::as_str) == Some("bot_message") {
                "봇"
            } else {
                "사람"
            };
            Some(format!("{who}{}: {text}", posted_at(m)))
        })
        .collect();
    if lines.is_empty() {
        return None;
    }
    Some(fit(&lines, MAX_CHARS))
}

/// 글을 올린 시각 `(01-02 14:03)`. 읽지 못하면 빈 글.
fn posted_at(m: &Value) -> String {
    let secs = m.get("ts").and_then(Value::as_str).and_then(|ts| ts.split('.').next()).and_then(|s| s.parse::<i64>().ok());
    match secs.and_then(|s| Timestamp::from_second(s).ok()) {
        Some(t) => t.to_zoned_datetime(TimeZone::fixed(Offset::constant(9))).strftime("(%m-%d %H:%M)").to_string(),
        None => String::new(),
    }
}

/// Slack ts("1797516107.956069")끼리 비교. 숫자로 읽지 못하면 글자 비교.
fn ts_before(a: &str, b: &str) -> bool {
    match (a.parse::<f64>(), b.parse::<f64>()) {
        (Ok(x), Ok(y)) => x < y,
        _ => a < b,
    }
}

/// 첫 글(스레드를 연 글)은 늘 남기고, 나머지는 뒤에서부터 들어가는 만큼.
fn fit(lines: &[String], max: usize) -> String {
    let all = lines.join("\n");
    if py::char_len(&all) <= max {
        return all;
    }
    let Some((head, rest)) = lines.split_first() else { return all };
    let first = py::take(head, max / 3);
    let mut budget = max.saturating_sub(py::char_len(&first) + 20);
    let mut tail: Vec<&String> = Vec::new();
    for l in rest.iter().rev() {
        let n = py::char_len(l) + 1;
        if n > budget {
            break;
        }
        budget -= n;
        tail.push(l);
    }
    tail.reverse();
    let skipped = rest.len() - tail.len();
    let mut out = vec![first];
    if skipped > 0 {
        out.push(format!("(중간 글 {skipped}개 생략)"));
    }
    out.extend(tail.into_iter().cloned());
    out.join("\n")
}

#[cfg(test)]
#[allow(clippy::panic)] // 시험의 실패는 panic 으로 알린다
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn bot_card_reads_blocks_and_people_stay_anonymous() {
        let msgs = vec![
            json!({"ts": "100.1", "bot_id": "B1", "text": "경고 · demo-app 재시작",
                   "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "*경고 · demo-app 재시작*"},
                               "fields": [{"type": "mrkdwn", "text": "*재시작:* 5회"}]},
                              {"type": "context", "elements": [{"type": "mrkdwn", "text": "demo/demo-app"}]}]}),
            json!({"ts": "100.2", "user": "U123", "text": "<@U999> OOM 같은데"}),
            json!({"ts": "100.3", "user": "U123", "text": "<@UBOT> 그럼 한도 올리면 돼?"}),
        ];
        let Some(h) = history_text(&msgs, "100.3") else { panic!("앞 글이 있어야 한다") };
        assert!(h.starts_with("봇(01-01 09:01): "), "{h}");
        assert!(h.contains("재시작:* 5회") && h.contains("demo/demo-app"), "{h}");
        assert!(h.contains("사람(01-01 09:01): OOM 같은데"), "{h}");
        assert!(!h.contains("한도 올리면"), "지금 글은 빠진다: {h}");
        assert!(!h.contains("U123") && !h.contains("U999"), "사람 ID 는 넣지 않는다: {h}");
    }

    #[test]
    fn first_message_in_thread_has_no_history() {
        let msgs = vec![json!({"ts": "100.1", "user": "U1", "text": "<@UBOT> 왜 느려?"})];
        assert_eq!(history_text(&msgs, "100.1"), None);
    }

    #[test]
    fn long_thread_keeps_opening_message_and_latest() {
        let mut msgs = vec![json!({"ts": "1.0", "bot_id": "B", "text": "알림 첫 글"})];
        for i in 1..200 {
            msgs.push(json!({"ts": format!("{i}.5"), "user": "U", "text": format!("글 {i} {}", "가".repeat(100))}));
        }
        let Some(h) = history_text(&msgs, "999.0") else { panic!("앞 글이 있어야 한다") };
        assert!(py::char_len(&h) <= MAX_CHARS, "{}", py::char_len(&h));
        assert!(h.starts_with("봇(01-01 09:00): 알림 첫 글"));
        assert!(h.contains("글 199"));
        assert!(h.contains("생략"));
    }

    #[test]
    fn rich_text_of_people_is_not_doubled() {
        let m = json!({"ts": "1.0", "user": "U", "text": "파드 왜 죽어",
                       "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "파드 왜 죽어"}]}]}]});
        assert_eq!(message_text(&m), "파드 왜 죽어");
    }
}
