//! 보내기 전 블록 검사. Slack 이 글 전체를 `invalid_blocks`·`invalid_attachments` 로 거부하면 어느 블록이 왜 틀렸는지
//! 보이지 않는다 (12-13 00:19: 한 actions 블록에 같은 action_id 가 둘). Slack 이 분명히 거부하는 규칙만 미리 보고,
//! 어긋나면 보내지 않고 "몇 번째 블록의 무엇" 을 돌려준다. Slack 이 받아 주는 글을 여기서 막지 않도록 규칙은 좁게 둔다.

use std::collections::HashSet;

use serde_json::Value;

use crate::py;

const MAX_BLOCKS: usize = 50;
const SECTION_TEXT: usize = 3000;
const FIELDS: usize = 10;
const FIELD_TEXT: usize = 2000;
const HEADER_TEXT: usize = 150;
const BUTTON_TEXT: usize = 75;
const BUTTON_VALUE: usize = 2000;
const URL: usize = 3000;
const ACTION_ID: usize = 255;
const ACTIONS_ELEMENTS: usize = 25;
const CONTEXT_ELEMENTS: usize = 10;

fn text_of(v: Option<&Value>) -> Option<&str> {
    v.and_then(|t| t.get("text")).and_then(Value::as_str)
}

/// 블록 목록(색 띠로 나누기 전, n8n 이 보낸 그대로)과 대체 글을 본다. 맞으면 Ok, 아니면 사람이 읽을 이유.
pub fn check(text: &str, blocks: Option<&[Value]>) -> Result<(), String> {
    let Some(blocks) = blocks else {
        return if text.is_empty() { Err("text 와 blocks 가 모두 비었습니다".into()) } else { Ok(()) };
    };
    if blocks.is_empty() && text.is_empty() {
        return Err("text 와 blocks 가 모두 비었습니다".into());
    }
    if blocks.len() > MAX_BLOCKS {
        return Err(format!("블록이 {}개입니다 (Slack 한도 {MAX_BLOCKS}개)", blocks.len()));
    }
    let mut block_ids = HashSet::new();
    for (i, b) in blocks.iter().enumerate() {
        let n = i + 1;
        let Some(kind) = b.get("type").and_then(Value::as_str) else {
            return Err(format!("{n}번째 블록에 type 이 없습니다"));
        };
        let at = |what: String| format!("{n}번째 블록({kind}): {what}");
        if let Some(id) = b.get("block_id").and_then(Value::as_str)
            && !block_ids.insert(id.to_string())
        {
            return Err(at(format!("block_id '{}' 가 글 안에 두 번 있습니다", py::take(id, 60))));
        }
        match kind {
            "section" => {
                let text = b.get("text");
                let fields = b.get("fields").and_then(Value::as_array);
                if text.is_none() && fields.is_none() {
                    return Err(at("text 와 fields 가 모두 없습니다".into()));
                }
                if let Some(t) = text {
                    let s = text_of(Some(t)).unwrap_or("");
                    if s.is_empty() {
                        return Err(at("text 가 비었습니다".into()));
                    }
                    if py::char_len(s) > SECTION_TEXT {
                        return Err(at(format!("text 가 {}자입니다 (한도 {SECTION_TEXT}자)", py::char_len(s))));
                    }
                }
                if let Some(fs) = fields {
                    if fs.len() > FIELDS {
                        return Err(at(format!("fields 가 {}개입니다 (한도 {FIELDS}개)", fs.len())));
                    }
                    for (j, f) in fs.iter().enumerate() {
                        let s = text_of(Some(f)).unwrap_or("");
                        if s.is_empty() {
                            return Err(at(format!("{}번째 field 가 비었습니다", j + 1)));
                        }
                        if py::char_len(s) > FIELD_TEXT {
                            return Err(at(format!("{}번째 field 가 {}자입니다 (한도 {FIELD_TEXT}자)", j + 1, py::char_len(s))));
                        }
                    }
                }
            }
            "header" => {
                let s = text_of(b.get("text")).unwrap_or("");
                if s.is_empty() || py::char_len(s) > HEADER_TEXT {
                    return Err(at(format!("머리 글은 1~{HEADER_TEXT}자입니다 (지금 {}자)", py::char_len(s))));
                }
            }
            "actions" => {
                let els = b.get("elements").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default();
                if els.is_empty() || els.len() > ACTIONS_ELEMENTS {
                    return Err(at(format!("버튼은 1~{ACTIONS_ELEMENTS}개입니다 (지금 {}개)", els.len())));
                }
                let mut ids = HashSet::new();
                for e in els {
                    check_element(e, &mut ids).map_err(at)?;
                }
            }
            "context" => {
                let els = b.get("elements").and_then(Value::as_array).map_or(0, Vec::len);
                if els == 0 || els > CONTEXT_ELEMENTS {
                    return Err(at(format!("요소는 1~{CONTEXT_ELEMENTS}개입니다 (지금 {els}개)")));
                }
            }
            _ => {}
        }
        if let Some(acc) = b.get("accessory") {
            check_element(acc, &mut HashSet::new()).map_err(at)?;
        }
    }
    Ok(())
}

fn check_element(e: &Value, ids: &mut HashSet<String>) -> Result<(), String> {
    if let Some(id) = e.get("action_id").and_then(Value::as_str) {
        if py::char_len(id) > ACTION_ID {
            return Err(format!("action_id 가 {}자입니다 (한도 {ACTION_ID}자)", py::char_len(id)));
        }
        if !ids.insert(id.to_string()) {
            return Err(format!("action_id '{}' 가 같은 블록에 두 번 있습니다", py::take(id, 60)));
        }
    }
    if e.get("type").and_then(Value::as_str) != Some("button") {
        return Ok(());
    }
    let label = text_of(e.get("text")).unwrap_or("");
    let id = e.get("action_id").and_then(Value::as_str).unwrap_or("?");
    if label.is_empty() || py::char_len(label) > BUTTON_TEXT {
        return Err(format!("버튼 '{}' 의 글은 1~{BUTTON_TEXT}자입니다 (지금 {}자)", py::take(id, 60), py::char_len(label)));
    }
    if let Some(v) = e.get("value").and_then(Value::as_str)
        && py::char_len(v) > BUTTON_VALUE
    {
        return Err(format!("버튼 '{}' 의 value 가 {}자입니다 (한도 {BUTTON_VALUE}자)", py::take(id, 60), py::char_len(v)));
    }
    if let Some(u) = e.get("url").and_then(Value::as_str)
        && py::char_len(u) > URL
    {
        return Err(format!("버튼 '{}' 의 url 이 {}자입니다 (한도 {URL}자)", py::take(id, 60), py::char_len(u)));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn button(id: &str, text: &str) -> Value {
        json!({"type": "button", "action_id": id, "value": "v", "text": {"type": "plain_text", "text": text}})
    }

    fn section(text: &str) -> Value {
        json!({"type": "section", "text": {"type": "mrkdwn", "text": text}})
    }

    fn ok(text: &str, blocks: Vec<Value>) -> bool {
        check(text, Some(blocks.as_slice())).is_ok()
    }

    #[test]
    fn rejects_what_slack_rejects() {
        // 12-13 00:19: 격리된 파드 둘의 지우기 버튼이 한 블록에
        let dup = vec![
            section(":red_circle: *격리*"),
            json!({"type": "actions", "elements": [button("sec_delete_pod", "지우기 a"), button("sec_delete_pod", "지우기 b")]}),
        ];
        let err = check("t", Some(dup.as_slice())).err().unwrap_or_default();
        assert!(err.contains("2번째 블록(actions)") && err.contains("sec_delete_pod"), "{err}");
        assert!(!ok("", vec![]));
        assert!(!ok("t", vec![section(&"가".repeat(3001))]));
        assert!(!ok("t", vec![section("")]));
        assert!(!ok("t", vec![json!({"type": "section"})]));
        let fields: Vec<Value> = (0..11).map(|i| json!({"type": "mrkdwn", "text": format!("f{i}")})).collect();
        assert!(!ok("t", vec![json!({"type": "section", "fields": fields})]));
        assert!(!ok("t", vec![json!({"type": "section", "fields": [{"type": "mrkdwn", "text": "x".repeat(2001)}]})]));
        assert!(!ok("t", vec![json!({"type": "actions", "elements": [button("a", &"x".repeat(76))]})]));
        assert!(!ok("t", (0..51).map(|_| section("x")).collect()));
        assert!(!ok("t", vec![json!({"type": "header", "text": {"type": "plain_text", "text": "x".repeat(151)}})]));
        assert!(!ok("t", vec![json!({"type": "context", "elements": []})]));
        assert!(!ok("t", vec![json!({"block_id": "a", "type": "divider"}), json!({"block_id": "a", "type": "divider"})]));
        assert!(!ok("t", vec![json!({"text": "x"})]));
        assert!(!ok("t", vec![json!({"type": "actions", "elements": []})]));
    }

    #[test]
    fn passes_what_slack_accepts() {
        assert!(ok("t", vec![]));
        assert!(check("t", None).is_ok());
        assert!(ok("", vec![section("x")]));
        assert!(ok("t", vec![section(&"가".repeat(3000))]));
        // 같은 action_id 라도 다른 블록이면 된다 (#10 에서 둘째 지우기 버튼을 다른 블록으로 옮긴 모양)
        assert!(ok(
            "t",
            vec![
                json!({"type": "actions", "elements": [button("sec_delete_pod", "a")]}),
                json!({"type": "actions", "elements": [button("sec_delete_pod", "b")]})
            ]
        ));
        assert!(ok("t", vec![json!({"type": "actions", "elements": [button("a", &"x".repeat(75)), button("b", "y")]})]));
        assert!(ok("t", vec![json!({"type": "divider"}), json!({"type": "image", "image_url": "https://x", "alt_text": "y"})]));
        assert!(ok("t", (0..50).map(|_| section("x")).collect()));
        let fields: Vec<Value> = (0..10).map(|i| json!({"type": "mrkdwn", "text": format!("f{i}")})).collect();
        assert!(ok("t", vec![json!({"type": "section", "fields": fields})]));
        assert!(ok("t", vec![json!({"type": "context", "elements": [{"type": "mrkdwn", "text": "x"}]})]));
        assert!(ok(
            "t",
            vec![
                json!({"type": "actions", "elements": [{"type": "button", "action_id": "alert_x", "url": "https://x", "text": {"type": "plain_text", "text": "열기"}}]})
            ]
        ));
    }
}
