//! kube-prometheus-stack 기본 규칙(영어) → 우리 규칙과 같은 칸: 제목·지금 값(기준)·영향·할 일.
//!
//! 차트가 만드는 규칙이라 어노테이션을 규칙마다 달 수 없어 표(catalog.json)로 둔다.
//! - 제목의 {라벨} 은 그 알림의 라벨로 채운다 (없으면 빈 칸).
//! - 지금 값: Alertmanager 가 보낸 영어 description 에는 값이 이미 들어 있다 → 정규식으로 값만 꺼내 한국어 틀의 {0} 에 넣는다.
//!   못 꺼내면 값 없이 제목만.
//!
//! 새 차트 버전에서 규칙이 늘면 Prometheus /api/v1/rules 에서 title 없는 warning·critical 을 보고 catalog.json 에 더한다.

use std::collections::HashMap;
use std::sync::LazyLock;

use regex::Regex;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::py;

#[derive(Deserialize)]
struct Raw {
    title: String,
    impact: String,
    action: String,
    value: Option<(String, String)>,
}

pub struct Entry {
    pub title: String,
    pub impact: String,
    pub action: String,
    value: Option<(Regex, String)>,
}

static CATALOG: LazyLock<HashMap<String, Entry>> = LazyLock::new(|| {
    let raw: HashMap<String, Raw> = serde_json::from_str(include_str!("catalog.json")).unwrap_or_default();
    raw.into_iter()
        .map(|(name, r)| {
            let value = r.value.and_then(|(pat, tpl)| Regex::new(&pat).ok().map(|re| (re, tpl)));
            (name, Entry { title: r.title, impact: r.impact, action: r.action, value })
        })
        .collect()
});

pub fn get(name: &str) -> Option<&'static Entry> {
    CATALOG.get(name)
}

pub fn len() -> usize {
    CATALOG.len()
}

static NUMBER: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"^[0-9]+(?:\.[0-9]+)?$").ok());
static PERCENT: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"^[0-9]+(?:\.[0-9]+)?%$").ok());

/// 제목의 {라벨} 을 채운다 (Python `str.format_map`, 없는 라벨은 빈 칸). 틀이 잘못되면 그대로. 비면 앞뒤 빈칸을 정리한다.
pub fn fill(text: &str, labels: &Map<String, Value>) -> String {
    let out = format_fields(text, |name| {
        if name.is_empty() || name.bytes().all(|b| b.is_ascii_digit()) {
            return None; // 자리 번호는 format_map 에서 오류
        }
        Some(labels.get(name).map(py::pystr).unwrap_or_default())
    })
    .unwrap_or_else(|| text.to_string());
    py::strip(&py::collapse_long_spaces(&out.replace("()", ""))).to_string()
}

/// description 에서 지금 값을 꺼내 한국어 틀에 넣는다. 못 꺼내면 "".
pub fn value_of(entry: &Entry, description: &str) -> String {
    let Some((re, tpl)) = &entry.value else { return String::new() };
    if description.is_empty() {
        return String::new();
    }
    let Some(v) = re.captures(description).and_then(|c| c.get(1)) else { return String::new() };
    let mut v = py::strip(v.as_str()).to_string();
    let is = |re: &Option<Regex>, s: &str| re.as_ref().is_some_and(|r| r.is_match(s));
    // "2.5." 처럼 문장 끝 마침표가 붙으면 숫자로 읽지 않고 그대로 쓴다
    if is(&NUMBER, &v) {
        if let Ok(f) = v.parse::<f64>() {
            v = if f == f.trunc() {
                format!("{f:.0}")
            } else if f >= 1.0 {
                py::one_decimal_trimmed(f)
            } else {
                py::format_g3(f)
            };
        }
    } else if is(&PERCENT, &v)
        && let Ok(f) = v.trim_end_matches('%').parse::<f64>()
    {
        v = format!("{}%", py::one_decimal_trimmed(f));
    }
    format_fields(tpl, |name| (name == "0").then(|| v.clone())).unwrap_or_else(|| tpl.clone())
}

/// Python 의 `{이름}` 채우기. `{{`·`}}` 는 글자 하나. 짝이 맞지 않거나 lookup 이 None 이면 None (Python 의 ValueError).
fn format_fields(text: &str, lookup: impl Fn(&str) -> Option<String>) -> Option<String> {
    let mut out = String::with_capacity(text.len());
    let mut cs = text.chars().peekable();
    while let Some(c) = cs.next() {
        match c {
            '{' if cs.peek() == Some(&'{') => {
                cs.next();
                out.push('{');
            }
            '{' => {
                let mut name = String::new();
                loop {
                    match cs.next() {
                        Some('}') => break,
                        Some('{') | None => return None,
                        Some(ch) => name.push(ch),
                    }
                }
                // 변환·형식 지정(`!r`, `:>3`)과 속성 접근은 틀에 쓰지 않는다. 이름만 본다
                let key = name.split(['!', ':', '.', '[']).next().unwrap_or_default();
                out.push_str(&lookup(key)?);
            }
            '}' if cs.peek() == Some(&'}') => {
                cs.next();
                out.push('}');
            }
            '}' => return None,
            c => out.push(c),
        }
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalog_loads_with_every_value_pattern() {
        let raw: HashMap<String, Raw> = serde_json::from_str(include_str!("catalog.json")).unwrap_or_default();
        assert_eq!(raw.len(), len());
        assert!(len() >= 100, "카탈로그 항목 {}", len());
        let with_value = raw.values().filter(|r| r.value.is_some()).count();
        assert_eq!(with_value, CATALOG.values().filter(|e| e.value.is_some()).count(), "정규식이 컴파일되지 않는 항목이 있다");
    }

    #[test]
    fn trailing_period_does_not_break_value() {
        for e in CATALOG.values() {
            let _ = value_of(e, "x 2.5. 2.5.% failed to send 2.5. is 2.5.");
        }
    }
}
