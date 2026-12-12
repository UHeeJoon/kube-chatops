//! Slack 글 모양: 심각도 색 띠.
//!
//! n8n·알림 함수는 블록 목록 하나만 만든다 (머리 → 영향·할 일 → 근거 칸 → 버튼 → 꼬리). 첫 블록이 상태 아이콘
//! (:red_circle: 같은)으로 시작하면 Slack 에 보낼 때만 머리는 위에 두고 나머지를 그 색의 첨부(attachment)에 넣어
//! 왼쪽 색 띠를 붙인다. 버튼을 누르면 Slack 은 첨부까지 돌려주므로 다시 블록 목록 하나로 펴서 n8n 에 넘긴다.
//! 그래서 글을 고치는 흐름(승인 표시, 해소)은 색 띠를 몰라도 된다. KubeScope 로 보내는 사본은 펴진 블록을 쓴다.

use serde_json::{Value, json};

use crate::py;

/// Slack 색 (밝은·어두운 테마 둘 다에서 보이는 값).
const COLORS: &[(&str, &str)] = &[
    (":red_circle:", "#E01E5A"),
    (":large_orange_circle:", "#E8912D"),
    (":large_yellow_circle:", "#ECB22E"),
    (":large_green_circle:", "#2EB67D"),
    (":large_blue_circle:", "#1D9BD1"),
    (":white_circle:", "#9AA0A6"),
];

fn head_color(block: &Value) -> Option<&'static str> {
    if block.get("type").and_then(Value::as_str) != Some("section") {
        return None;
    }
    let text = py::text_or_empty(block.get("text").and_then(|t| t.get("text")));
    let text = py::lstrip(&text);
    COLORS.iter().find(|(icon, _)| text.starts_with(icon)).map(|(_, color)| *color)
}

/// 블록 목록 → (본문 블록, 첨부). 색 띠를 붙일 글이 아니면 첨부는 빈 목록.
/// chat.update 에서 첨부를 생략하면 예전 첨부가 남으므로 늘 목록을 돌려준다 (빈 목록이면 지운다).
pub fn to_slack(blocks: Option<&[Value]>) -> (Option<Vec<Value>>, Vec<Value>) {
    let Some(blocks) = blocks else { return (None, vec![]) };
    let (Some(first), Some(rest)) = (blocks.first(), blocks.get(1..)) else { return (Some(blocks.to_vec()), vec![]) };
    if rest.is_empty() {
        return (Some(blocks.to_vec()), vec![]);
    }
    match head_color(first) {
        Some(color) => (Some(vec![first.clone()]), vec![json!({"color": color, "blocks": rest})]),
        None => (Some(blocks.to_vec()), vec![]),
    }
}

/// Slack 이 돌려준 글 → 블록 목록 하나 (첨부 안의 블록을 뒤에 붙인다). 글이 없으면 null.
pub fn from_slack(message: Option<&Value>) -> Value {
    let Some(msg) = message.filter(|m| py::is_true(m)) else { return Value::Null };
    let mut blocks: Vec<Value> = msg.get("blocks").and_then(Value::as_array).cloned().unwrap_or_default();
    for att in msg.get("attachments").and_then(Value::as_array).into_iter().flatten() {
        blocks.extend(att.get("blocks").and_then(Value::as_array).cloned().unwrap_or_default());
    }
    if blocks.is_empty() { msg.get("blocks").cloned().unwrap_or(Value::Null) } else { Value::Array(blocks) }
}
