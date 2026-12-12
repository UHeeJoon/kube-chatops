//! Python 과 같은 결과를 내야 하는 작은 동작들. 알림 글·KubeScope 변환·저장소 판단을 Python 판과 1:1 로 옮겼고,
//! 고정 사례(tests/golden)가 Python 의 출력이라 문자열 자르기·공백·숫자 표기까지 맞춘다.

use serde_json::Value;

/// Python 의 참·거짓 (`if x:`).
pub fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// 값 하나의 참·거짓.
pub fn is_true(v: &Value) -> bool {
    truthy(Some(v))
}

/// Python 의 `str(x)`.
pub fn pystr(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => repr(other),
    }
}

/// `str(x or "")`: 거짓이면 빈 글.
pub fn text_or_empty(v: Option<&Value>) -> String {
    match v {
        Some(v) if is_true(v) => pystr(v),
        _ => String::new(),
    }
}

fn repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => number(n),
        Value::String(s) => format!("'{}'", s.replace('\\', "\\\\").replace('\'', "\\'")),
        Value::Array(a) => format!("[{}]", a.iter().map(repr).collect::<Vec<_>>().join(", ")),
        Value::Object(o) => {
            format!(
                "{{{}}}",
                o.iter().map(|(k, v)| format!("{}: {}", repr(&Value::String(k.clone())), repr(v))).collect::<Vec<_>>().join(", ")
            )
        }
    }
}

fn number(n: &serde_json::Number) -> String {
    if n.is_f64() { n.as_f64().map(float_repr).unwrap_or_default() } else { n.to_string() }
}

/// 앞에서 n 글자 (`s[:n]`, 코드 포인트 단위).
pub fn take(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

pub fn char_len(s: &str) -> usize {
    s.chars().count()
}

/// `str.isspace()` 의 글자.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `str.strip()`.
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `str.lstrip()`.
pub fn lstrip(s: &str) -> &str {
    s.trim_start_matches(is_space)
}

/// `re.sub(r"\s+", " ", s)`.
pub fn collapse_spaces(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut in_space = false;
    for c in s.chars() {
        if is_space(c) {
            if !in_space {
                out.push(' ');
            }
            in_space = true;
        } else {
            out.push(c);
            in_space = false;
        }
    }
    out
}

/// `re.sub(r"\s{2,}", " ", s)`: 두 글자 이상 이어진 공백만 하나로.
pub fn collapse_long_spaces(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut run = String::new();
    let flush = |run: &mut String, out: &mut String| {
        if run.chars().count() >= 2 {
            out.push(' ');
        } else {
            out.push_str(run);
        }
        run.clear();
    };
    for c in s.chars() {
        if is_space(c) {
            run.push(c);
        } else {
            flush(&mut run, &mut out);
            out.push(c);
        }
    }
    flush(&mut run, &mut out);
    out
}

/// `str.isdigit()` (ASCII 숫자만 본다. 다른 문자의 숫자는 받지 않는다).
pub fn is_digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

/// `str.splitlines()[0]` (빈 글이면 None).
pub fn first_line(s: &str) -> Option<&str> {
    if s.is_empty() {
        return None;
    }
    let end = s.find(['\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}', '\u{2029}']).unwrap_or(s.len());
    s.get(..end)
}

/// Python `repr(float)`: 가장 짧게 되돌아오는 숫자, 지수가 -4 미만이거나 16 이상이면 과학 표기.
pub fn float_repr(f: f64) -> String {
    if f.is_nan() {
        return "NaN".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "Infinity".into() } else { "-Infinity".into() };
    }
    let (neg, digits, exp) = decompose(&format!("{f:e}"));
    let sign = if neg { "-" } else { "" };
    if (-4..16).contains(&exp) {
        format!("{sign}{}", fixed(&digits, exp, true))
    } else {
        let (head, rest) = split_first(&digits);
        let mant = if rest.is_empty() { head } else { format!("{head}.{rest}") };
        format!("{sign}{mant}e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.unsigned_abs())
    }
}

/// Python `format(f, ".3g")`.
pub fn format_g3(f: f64) -> String {
    if f == 0.0 {
        return "0".into();
    }
    let (neg, digits, exp) = decompose(&format!("{f:.2e}"));
    let sign = if neg { "-" } else { "" };
    let digits = digits.trim_end_matches('0').to_string();
    let digits = if digits.is_empty() { "0".to_string() } else { digits };
    if (-4..3).contains(&exp) {
        format!("{sign}{}", fixed(&digits, exp, false))
    } else {
        let (head, rest) = split_first(&digits);
        let mant = if rest.is_empty() { head } else { format!("{head}.{rest}") };
        format!("{sign}{mant}e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.unsigned_abs())
    }
}

/// `f"{f:.1f}".rstrip("0").rstrip(".")`.
pub fn one_decimal_trimmed(f: f64) -> String {
    let s = format!("{f:.1}");
    s.trim_end_matches('0').trim_end_matches('.').to_string()
}

fn split_first(digits: &str) -> (String, String) {
    let mut cs = digits.chars();
    let head = cs.next().map(String::from).unwrap_or_else(|| "0".into());
    (head, cs.collect())
}

/// "1.2345e-5" → (음수?, "12345", -5).
fn decompose(e: &str) -> (bool, String, i32) {
    let (mant, exp) = e.split_once('e').unwrap_or((e, "0"));
    let neg = mant.starts_with('-');
    let digits: String = mant.chars().filter(char::is_ascii_digit).collect();
    (neg, digits, exp.parse().unwrap_or(0))
}

/// 유효 숫자 digits 와 지수 exp → 고정 소수점. keep_point 면 정수도 ".0" 을 붙인다 (repr), 아니면 붙이지 않는다 (g).
fn fixed(digits: &str, exp: i32, keep_point: bool) -> String {
    let n = digits.chars().count();
    if exp < 0 {
        let zeros = "0".repeat(exp.unsigned_abs() as usize - 1);
        return format!("0.{zeros}{digits}");
    }
    let int_len = exp as usize + 1;
    if n <= int_len {
        let int = format!("{digits}{}", "0".repeat(int_len - n));
        return if keep_point { format!("{int}.0") } else { int };
    }
    let int: String = digits.chars().take(int_len).collect();
    let frac: String = digits.chars().skip(int_len).collect();
    format!("{int}.{frac}")
}

/// Python `json.dumps(v, ensure_ascii=..., sort_keys=...)` (기본 구분자 ", " 와 ": ").
pub fn dumps(v: &Value, ensure_ascii: bool, sort_keys: bool) -> String {
    let mut out = String::new();
    write_json(&mut out, v, ensure_ascii, sort_keys);
    out
}

fn write_json(out: &mut String, v: &Value, ascii: bool, sort: bool) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&number(n)),
        Value::String(s) => write_str(out, s, ascii),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_json(out, x, ascii, sort);
            }
            out.push(']');
        }
        Value::Object(o) => {
            let mut items: Vec<(&String, &Value)> = o.iter().collect();
            if sort {
                items.sort_by(|a, b| a.0.cmp(b.0));
            }
            out.push('{');
            for (i, (k, x)) in items.into_iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_str(out, k, ascii);
                out.push_str(": ");
                write_json(out, x, ascii, sort);
            }
            out.push('}');
        }
    }
}

fn write_str(out: &mut String, s: &str, ascii: bool) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 || (ascii && (c as u32) > 0x7e) => {
                // Python: 공백~`~` 밖은 모두 (\x7f 포함)
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Python `urllib.parse.quote(s)` (safe="/").
pub fn quote(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-' | b'~' | b'/') {
            out.push(char::from(b));
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn float_repr_matches_python() {
        assert_eq!(float_repr(1.5), "1.5");
        assert_eq!(float_repr(1.0), "1.0");
        assert_eq!(float_repr(1e-5), "1e-05");
        assert_eq!(float_repr(1e16), "1e+16");
        assert_eq!(float_repr(123_456_789.125), "123456789.125");
        assert_eq!(float_repr(0.0001), "0.0001");
        assert_eq!(float_repr(-2.5), "-2.5");
        assert_eq!(float_repr(1.5e16), "1.5e+16");
        assert_eq!(float_repr(0.1), "0.1");
    }

    #[test]
    fn g3_matches_python() {
        assert_eq!(format_g3(0.25), "0.25");
        assert_eq!(format_g3(0.000_456_7), "0.000457");
        assert_eq!(format_g3(0.000_012_34), "1.23e-05");
        assert_eq!(format_g3(0.999_51), "1");
        assert_eq!(format_g3(0.5), "0.5");
    }

    #[test]
    fn dumps_matches_python() {
        let v = serde_json::json!({"b": [1, 2.0, "가\n\"", null, true], "a": {"y": 1e16}});
        assert_eq!(dumps(&v, true, true), "{\"a\": {\"y\": 1e+16}, \"b\": [1, 2.0, \"\\uac00\\n\\\"\", null, true]}");
        assert_eq!(dumps(&v, false, false), "{\"b\": [1, 2.0, \"가\\n\\\"\", null, true], \"a\": {\"y\": 1e+16}}");
    }

    #[test]
    fn quote_matches_python() {
        assert_eq!(quote("Kube Pod/x~가"), "Kube%20Pod/x~%EA%B0%80");
    }
}
