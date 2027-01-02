//! 세 도구 묶음이 함께 쓰는 것: 오류 종류, 조회 범위, 결과 길이 제한, 메트릭·감사 로그, 백엔드 응답 읽기.

use std::borrow::Cow;
use std::future::Future;
use std::sync::{Arc, OnceLock, RwLock};
use std::time::{Duration, Instant};

use bytes::{Bytes, BytesMut};
use prometheus::{HistogramOpts, HistogramVec, IntCounter, IntCounterVec, Opts, Registry};
use serde::ser::SerializeMap;
use serde::{Deserialize, Serialize, Serializer};

/// 도구 결과 최대 길이 (글자). 넘으면 자르고 자른 양을 적는다 (모델 컨텍스트와 비용 보호).
pub const MAX_RESULT_CHARS: usize = 12_000;
/// 백엔드 응답 한 번에 받는 최대 바이트. 넘으면 읽기를 멈추고 범위를 좁히라고 답한다 (메모리 상한).
pub const MAX_BODY_BYTES: usize = 16 * 1024 * 1024;

#[derive(Debug)]
pub enum ToolError {
    /// 모델이 범위를 벗어난 값을 넣었다. 내용을 그대로 모델에게 돌려준다.
    Input(String),
    /// 백엔드 실패. 서버는 계속 동작하고 모델은 실패했다는 것을 안다.
    Backend(String),
}

impl ToolError {
    pub fn input(msg: impl Into<String>) -> Self {
        Self::Input(msg.into())
    }
    pub fn backend(msg: impl std::fmt::Display) -> Self {
        Self::Backend(msg.to_string())
    }
}

pub type ToolResult = Result<String, ToolError>;

/// JSON 문자열을 복사하지 않고 빌려 읽는다. 이스케이프가 있는 값만 새로 만든다.
/// 맵·벡터 안에서도 빌리게 하려고 새 타입으로 감싼다 (serde 의 기본 `Cow` 구현은 늘 복사한다).
#[derive(Debug, Clone, Default, PartialEq, Eq, PartialOrd, Ord, Hash, Deserialize, Serialize)]
#[serde(transparent)]
pub struct Text<'a>(#[serde(borrow)] pub Cow<'a, str>);

impl Text<'_> {
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

pub fn opt_str<'s>(t: &'s Option<Text<'_>>) -> Option<&'s str> {
    t.as_ref().map(Text::as_str)
}

/// 앞에서 n 글자 (바이트가 아니라 글자 단위라 한글이 깨지지 않는다).
pub fn cut(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => s.get(..i).unwrap_or(s),
        None => s,
    }
}

pub fn clip(text: String, limit: usize) -> String {
    let total = text.chars().count();
    if total <= limit {
        return text;
    }
    format!("{}\n...[{}자 생략. 범위를 좁혀 다시 조회하세요]", cut(&text, limit), total - limit)
}

pub fn to_json<T: Serialize + ?Sized>(value: &T) -> ToolResult {
    serde_json::to_string(value).map(|s| clip(s, MAX_RESULT_CHARS)).map_err(ToolError::backend)
}

/// `head` 의 항목 뒤에 `key: [행…]` 을 붙인 JSON. 길이 한도에 드는 만큼만 행을 넣고, 뺀 수를 `omitted` 에 적는다.
/// 글자 수로 중간을 자르면 JSON 이 깨지고 뒤의 행이 소리 없이 사라진다. 행은 중요한 것부터 정렬해 넘긴다.
pub fn to_json_rows<T: Serialize>(mut head: serde_json::Value, key: &str, rows: &[T]) -> ToolResult {
    let text = |v: &serde_json::Value| serde_json::to_string(v).map_err(ToolError::backend);
    let mut left = MAX_RESULT_CHARS.saturating_sub(text(&head)?.chars().count() + key.len() + 120);
    let mut kept = Vec::with_capacity(rows.len());
    for row in rows {
        let row = serde_json::to_string(row).map_err(ToolError::backend)?;
        let n = row.chars().count() + 1;
        if n > left && !kept.is_empty() {
            break;
        }
        left = left.saturating_sub(n);
        kept.push(row);
    }
    if kept.len() < rows.len()
        && let Some(o) = head.as_object_mut()
    {
        o.insert("omitted".into(), format!("길이 한도로 뒤 {}개를 뺌. 범위를 좁히면 모두 보임", rows.len() - kept.len()).into());
    }
    let head = text(&head)?;
    let open = head.strip_suffix('}').unwrap_or(&head);
    let comma = if open.len() > 1 { "," } else { "" };
    Ok(clip(format!("{open}{comma}{}:[{}]}}", quote_key(key), kept.join(",")), MAX_RESULT_CHARS))
}

fn quote_key(key: &str) -> String {
    format!("\"{key}\"")
}

/// 조회 끝 시각. 생략하면 지금. 지난 일을 그때의 간격으로 보려고 받는다 (없으면 기간을 넓혀야 해서 간격이 벌어진다).
pub fn end_time(end: Option<&str>) -> Result<chrono::DateTime<chrono::Utc>, ToolError> {
    let now = chrono::Utc::now();
    match end.map(str::trim).filter(|e| !e.is_empty()) {
        None => Ok(now),
        Some(e) => chrono::DateTime::parse_from_rfc3339(e)
            .map(|t| t.to_utc().min(now))
            .map_err(|_| ToolError::input("end 는 시차가 붙은 RFC 3339 시각이어야 합니다 (예: 2026-12-11T18:30:00+09:00)")),
    }
}

/// 백엔드의 시각을 밀리초까지의 UTC(`…Z`)로. 글자 수로 자르면 시차가 떨어져 어느 시간대인지 알 수 없게 된다.
pub fn utc_millis(t: &str) -> String {
    chrono::DateTime::parse_from_rfc3339(t)
        .map(|t| t.to_utc().to_rfc3339_opts(chrono::SecondsFormat::Millis, true))
        .unwrap_or_else(|_| cut(t, 30).to_owned())
}

/// 백엔드 응답을 빌려 읽는다. 모양이 다르면 백엔드 오류.
pub fn parse<'a, T: Deserialize<'a>>(body: &'a [u8], what: &str) -> Result<T, ToolError> {
    serde_json::from_slice(body).map_err(|e| ToolError::backend(format!("{what} 응답을 읽지 못함: {e}")))
}

pub fn parse_str<'a, T: Deserialize<'a>>(body: &'a str, what: &str) -> Result<T, ToolError> {
    serde_json::from_str(body).map_err(|e| ToolError::backend(format!("{what} 응답을 읽지 못함: {e}")))
}

/// 횟수 세기용 순서 있는 표. 작아서(규칙 10여 개, User-Agent 몇 개) 선형 탐색으로 충분하다. JSON 객체로 나간다.
#[derive(Debug, Default)]
pub struct Counts(pub Vec<(String, u64)>);

impl Counts {
    pub fn add(&mut self, key: &str) {
        match self.0.iter_mut().find(|(k, _)| k == key) {
            Some((_, n)) => *n += 1,
            None => self.0.push((key.to_owned(), 1)),
        }
    }

    /// 많은 것부터 n 개 (같으면 먼저 본 것이 앞).
    pub fn top(&mut self, n: usize) {
        self.0.sort_by_key(|a| std::cmp::Reverse(a.1));
        self.0.truncate(n);
    }
}

impl Serialize for Counts {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        let mut map = s.serialize_map(Some(self.0.len()))?;
        for (k, v) in &self.0 {
            map.serialize_entry(k, v)?;
        }
        map.end()
    }
}

/// 조회를 허용한 네임스페이스. 쿠버네티스 권한과 별개로 코드에서도 막는다 (이중 제한).
/// 라벨로 정할 때(OBSERVE_NAMESPACE_LABEL)는 main 이 주기적으로 `replace` 한다. 복제본은 같은 목록을 본다.
#[derive(Clone, Debug)]
pub struct Scope {
    allowed: Arc<RwLock<Arc<Vec<String>>>>,
}

impl Scope {
    pub fn new(list: &str) -> Self {
        Self { allowed: Arc::new(RwLock::new(Arc::new(split_list(list)))) }
    }

    /// 지금 목록. 잠금을 쥐지 않도록 목록 자체(Arc)를 돌려준다.
    pub fn list(&self) -> Arc<Vec<String>> {
        match self.allowed.read() {
            Ok(g) => Arc::clone(&g),
            Err(p) => Arc::clone(&p.into_inner()),
        }
    }

    pub fn replace(&self, mut list: Vec<String>) {
        list.sort();
        list.dedup();
        let list = Arc::new(list);
        match self.allowed.write() {
            Ok(mut g) => *g = list,
            Err(p) => *p.into_inner() = list,
        }
    }

    pub fn check<'n>(&self, ns: &'n str) -> Result<&'n str, ToolError> {
        let list = self.list();
        if list.iter().any(|a| a == ns) {
            Ok(ns)
        } else {
            Err(ToolError::input(format!("namespace '{ns}' 는 조회할 수 없습니다. 허용: {}", list.join(", "))))
        }
    }
}

pub fn split_list(list: &str) -> Vec<String> {
    list.split(',').map(str::trim).filter(|s| !s.is_empty()).map(str::to_owned).collect()
}

#[derive(Clone, Debug)]
pub struct Metrics {
    pub registry: Registry,
    calls: IntCounterVec,
    seconds: HistogramVec,
    pub auth_failures: IntCounter,
}

impl Metrics {
    pub fn new() -> prometheus::Result<Self> {
        let registry = Registry::new();
        let calls = IntCounterVec::new(Opts::new("mcp_tool_calls_total", "MCP 도구 호출 수"), &["tool", "status"])?;
        let seconds = HistogramVec::new(
            HistogramOpts::new("mcp_tool_duration_seconds", "MCP 도구 실행 시간")
                .buckets(vec![0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0]),
            &["tool"],
        )?;
        let auth_failures = IntCounter::new("mcp_auth_failures_total", "Bearer 토큰 인증 실패 수")?;
        registry.register(Box::new(calls.clone()))?;
        registry.register(Box::new(seconds.clone()))?;
        registry.register(Box::new(auth_failures.clone()))?;
        Ok(Self { registry, calls, seconds, auth_failures })
    }

    /// 0 으로 미리 만든다 (increase() 가 첫 호출을 놓치지 않게).
    pub fn prime(&self, tools: &[&str]) {
        for tool in tools {
            for status in ["ok", "invalid", "error"] {
                let _ = self.calls.with_label_values(&[*tool, status]);
            }
        }
    }
}

/// 도구 하나를 실행하고 메트릭·감사 로그를 남긴다. 오류는 모델이 읽을 수 있는 글로 바꾼다.
pub async fn instrumented<A, F>(metrics: &Metrics, tool: &'static str, args: &A, fut: F) -> String
where
    A: Serialize,
    F: Future<Output = ToolResult>,
{
    let start = Instant::now();
    let (status, out) = match fut.await {
        Ok(s) => ("ok", s),
        Err(ToolError::Input(e)) => ("invalid", format!("입력 오류: {e}")),
        Err(ToolError::Backend(e)) => {
            tracing::error!(tool, error = %e, "tool failed");
            ("error", format!("도구 실행 실패: {e}"))
        }
    };
    let elapsed = start.elapsed().as_secs_f64();
    metrics.calls.with_label_values(&[tool, status]).inc();
    metrics.seconds.with_label_values(&[tool]).observe(elapsed);
    let args = serde_json::to_string(args).unwrap_or_default();
    tracing::info!(tool, status, seconds = (elapsed * 1000.0).round() / 1000.0, args = %args, "tool call");
    out
}

/// 응답 본문을 상한까지만 읽어 한 덩어리로 돌려준다. 이 덩어리에서 필요한 필드만 빌려 읽는다.
pub async fn read_capped(mut resp: reqwest::Response, cap: usize) -> Result<Bytes, ToolError> {
    let hint = resp.content_length().and_then(|n| usize::try_from(n).ok());
    if hint.is_some_and(|n| n > cap) {
        return Err(too_big(cap));
    }
    let mut buf = BytesMut::with_capacity(hint.unwrap_or(8 * 1024).min(cap));
    while let Some(chunk) = resp.chunk().await.map_err(ToolError::backend)? {
        if buf.len().saturating_add(chunk.len()) > cap {
            return Err(too_big(cap));
        }
        buf.extend_from_slice(&chunk);
    }
    Ok(buf.freeze())
}

pub fn too_big(cap: usize) -> ToolError {
    ToolError::input(format!("응답이 너무 큽니다 (최대 {}MiB). 기간이나 대상을 좁혀 다시 조회하세요", cap / 1024 / 1024))
}

/// 백엔드용 HTTP 클라이언트: 시간 제한, 리다이렉트·프록시 없음.
pub fn http_client() -> reqwest::Result<reqwest::Client> {
    reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(25))
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .pool_max_idle_per_host(4)
        .user_agent("mcp-observe")
        .build()
}

static DEFAULT_NAMESPACE: OnceLock<String> = OnceLock::new();

/// 도구가 namespace 없이 불렸을 때 쓸 값을 뜰 때 한 번 정한다.
pub fn set_default_namespace(ns: String) {
    let _ = DEFAULT_NAMESPACE.set(ns);
}

/// 도구 인자의 기본값. 정하지 않았으면 빈 값이고, 범위 검사가 볼 수 있는 곳을 적어 거절한다.
pub fn default_namespace() -> String {
    DEFAULT_NAMESPACE.get().cloned().unwrap_or_default()
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, clippy::indexing_slicing)]
pub mod tests {
    use super::*;

    /// 범위 밖 값. 대소문자, 공백, 와일드카드, 정규식, 선택자 주입.
    pub const OUTSIDE: [&str; 10] =
        ["kube-system", "sapari", "", "demo2", "Demo", "demo ", "*", ".*", "demo|kube-system", r#"demo"} or {namespace="kube-system"#];

    /// 범위 검사로 거절됐는지 (백엔드까지 가면 "도구 실행 실패" 가 된다).
    pub fn assert_scope_rejected(tool: &str, ns: &str, out: &str) {
        assert!(out.starts_with("입력 오류") && out.contains("조회할 수 없습니다"), "{tool}(namespace={ns:?}) 가 거절되지 않았다: {out}");
    }

    #[test]
    fn scope_replace_is_seen_by_clones() {
        let s = Scope::new("demo");
        let c = s.clone();
        assert!(c.check("demo").is_ok() && c.check("monitoring").is_err());
        s.replace(vec!["monitoring".into(), "demo".into(), "demo".into()]);
        assert_eq!(c.list().as_slice(), ["demo", "monitoring"]);
        assert!(c.check("monitoring").is_ok());
        s.replace(Vec::new());
        assert!(c.check("demo").is_err());
    }

    #[test]
    fn cut_counts_characters_not_bytes() {
        assert_eq!(cut("가나다라", 2), "가나");
        assert_eq!(cut("ab", 5), "ab");
    }

    #[test]
    fn clip_marks_what_was_dropped() {
        let out = clip("가".repeat(15), 10);
        assert!(out.starts_with(&"가".repeat(10)));
        assert!(out.ends_with("[5자 생략. 범위를 좁혀 다시 조회하세요]"));
        assert_eq!(clip("짧다".into(), 10), "짧다");
    }

    #[test]
    fn rows_are_dropped_whole_and_counted() {
        let rows: Vec<String> = (0..100).map(|i| format!("{i}-{}", "가".repeat(500))).collect();
        let text = to_json_rows(serde_json::json!({"count": 100}), "rows", &rows).unwrap();
        assert!(text.chars().count() <= MAX_RESULT_CHARS);
        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
        let kept = v["rows"].as_array().unwrap().len();
        assert!(kept > 10 && kept < 100 && v["omitted"].as_str().unwrap().contains(&format!("뒤 {}개", 100 - kept)), "{text}");
        assert_eq!(to_json_rows(serde_json::json!({}), "rows", &[1, 2]).unwrap(), r#"{"rows":[1,2]}"#);
        assert_eq!(to_json_rows::<i32>(serde_json::json!({"n": 0}), "rows", &[]).unwrap(), r#"{"n":0,"rows":[]}"#);
    }

    #[test]
    fn end_time_needs_an_offset_and_never_looks_ahead() {
        assert_eq!(end_time(Some("2026-12-11T18:30:00+09:00")).unwrap().to_rfc3339(), "2026-12-11T09:30:00+00:00");
        assert!(end_time(Some("2999-01-01T00:00:00Z")).unwrap() <= chrono::Utc::now());
        assert!(end_time(None).is_ok() && end_time(Some(" ")).is_ok());
        for bad in ["2026-12-11T18:30:00", "어제", "1797000000"] {
            assert!(matches!(end_time(Some(bad)), Err(ToolError::Input(_))), "{bad}");
        }
    }

    #[test]
    fn times_keep_their_zone_when_shortened() {
        assert_eq!(utc_millis("2026-12-11T09:55:00.123456789Z"), "2026-12-11T09:55:00.123Z");
        assert_eq!(utc_millis("2026-12-11T18:55:00+09:00"), "2026-12-11T09:55:00.000Z");
        assert_eq!(utc_millis(""), "");
    }

    #[test]
    fn scope_is_exact() {
        let s = Scope::new("demo, mlops");
        for bad in OUTSIDE {
            assert!(s.check(bad).is_err(), "{bad:?}");
        }
        assert!(s.check("mlops").is_ok());
    }

    #[test]
    fn text_borrows_when_no_escape() {
        let src = r#"["plain","esc\"aped"]"#;
        let v: Vec<Text> = serde_json::from_str(src).unwrap();
        assert!(matches!(v[0].0, Cow::Borrowed(_)));
        assert_eq!(v[1].as_str(), "esc\"aped");
    }

    #[test]
    fn counts_keep_first_seen_order_on_ties() {
        let mut c = Counts::default();
        for k in ["b", "a", "a", "c", "b"] {
            c.add(k);
        }
        c.top(2);
        assert_eq!(serde_json::to_string(&c).unwrap(), r#"{"b":2,"a":2}"#);
    }
}

/// 정수 인자를 Python(pydantic lax) 처럼 받는다: 60, 60.0, "60" 은 60. 60.5 나 "abc" 는 거절한다.
/// 모델이 숫자를 문자열로 보내는 일이 있어, 엄격하게 받으면 "입력 오류" 안내 없이 JSON-RPC 오류가 된다.
pub fn lax_i64<'de, D: serde::Deserializer<'de>>(d: D) -> Result<i64, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Lax {
        Int(i64),
        Float(f64),
        Str(String),
    }
    let bad = || serde::de::Error::custom("정수여야 합니다");
    match Lax::deserialize(d)? {
        Lax::Int(n) => Ok(n),
        Lax::Float(f) if f.fract() == 0.0 && f.abs() < 9.0e15 => Ok(f as i64),
        Lax::Float(_) => Err(bad()),
        Lax::Str(s) => s.trim().parse().map_err(|_| bad()),
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used)]
mod lax_tests {
    #[derive(serde::Deserialize)]
    struct A {
        #[serde(deserialize_with = "super::lax_i64")]
        n: i64,
    }

    fn n(json: &str) -> Result<i64, serde_json::Error> {
        serde_json::from_str::<A>(json).map(|a| a.n)
    }

    #[test]
    fn integers_like_pydantic_lax() {
        assert_eq!(n(r#"{"n": 60}"#).unwrap(), 60);
        assert_eq!(n(r#"{"n": 60.0}"#).unwrap(), 60);
        assert_eq!(n(r#"{"n": "60"}"#).unwrap(), 60);
        assert_eq!(n(r#"{"n": " -5 "}"#).unwrap(), -5);
        for bad in [r#"{"n": 60.5}"#, r#"{"n": "abc"}"#, r#"{"n": null}"#, r#"{"n": true}"#, r#"{"n": 1e300}"#] {
            assert!(n(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn tool_args_take_string_numbers() {
        let a: crate::loki::WafArgs = serde_json::from_str(r#"{"minutes": "1440", "limit": 5.0}"#).unwrap();
        assert_eq!((a.minutes, a.limit), (1440, 5));
        let a: crate::loki::WafArgs = serde_json::from_str("{}").unwrap();
        assert_eq!((a.minutes, a.limit), (60, 10));
    }
}
