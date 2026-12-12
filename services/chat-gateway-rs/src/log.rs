//! JSON 한 줄 로그. 모양은 Python 판과 같다: {"ts", "level", "logger", "msg", ...필드}. Alloy → Loki 가 그대로 읽는다.
//! logger 는 "gateway"(동작)와 "audit"(감사 기록, `audit: true`) 둘.

use std::io::Write;

use serde_json::{Map, Value};

fn emit(level: &str, logger: &str, msg: &str, fields: Map<String, Value>) {
    let mut out = Map::new();
    // Python logging 의 기본 시각 모양 (UTC): 2026-12-13 02:31:00,123
    let now = jiff::Timestamp::now();
    out.insert("ts".into(), Value::String(format!("{},{:03}", now.strftime("%Y-%m-%d %H:%M:%S"), now.subsec_millisecond())));
    out.insert("level".into(), Value::String(level.into()));
    out.insert("logger".into(), Value::String(logger.into()));
    out.insert("msg".into(), Value::String(msg.into()));
    out.extend(fields); // Python 처럼 필드가 앞의 키를 덮을 수 있다
    let line = Value::Object(out).to_string();
    let mut stdout = std::io::stdout().lock();
    let _ = writeln!(stdout, "{line}");
}

pub fn info(msg: &str, fields: Value) {
    emit("info", "gateway", msg, into_map(fields));
}

pub fn warn(msg: &str, fields: Value) {
    emit("warning", "gateway", msg, into_map(fields));
}

pub fn error(msg: &str, fields: Value) {
    emit("error", "gateway", msg, into_map(fields));
}

/// 감사 기록 (logger "audit").
pub fn audit(fields: Map<String, Value>) {
    emit("info", "audit", "audit", fields);
}

fn into_map(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}
