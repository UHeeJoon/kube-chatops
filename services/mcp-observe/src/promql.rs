//! PromQL 조회 범위 검사.
//!
//! PromQL 은 문자열이라 그대로 넘기면 어느 네임스페이스의 지표든 읽힌다. 질의를 파싱해 지표 선택(`metric{...}`)마다
//! 허용된 네임스페이스로 좁혀져 있는지 확인하고, 아니면 Prometheus 에 보내지 않는다.
//!
//! 통과 조건 (선택마다 하나):
//!   - 범위 라벨 중 하나가 허용 네임스페이스와 `=` 로 일치 (정규식 `=~` 은 인정하지 않는다)
//!   - 지표 이름이 허용 접두사로 시작 (네임스페이스와 무관한 지표: 노드, 이상 탐지 등)
//!
//! 트리는 재귀 대신 명시적 스택으로 돈다 (깊은 식에서도 스택이 넘치지 않는다). 모르는 노드는 거절한다.

use promql_parser::label::{MatchOp, Matcher};
use promql_parser::parser::{self, Expr, VectorSelector};

use crate::common::ToolError;

/// 값이 네임스페이스인 라벨. source/destination 은 Hubble 의 flows_to_world 등에서 워크로드의 네임스페이스로 쓰인다.
pub const SCOPE_LABELS: [&str; 6] =
    ["namespace", "exported_namespace", "source_namespace", "destination_namespace", "source", "destination"];
pub const MAX_QUERY_CHARS: usize = 2000;

fn scoped(matchers: &[&Matcher], allowed: &[String]) -> bool {
    matchers
        .iter()
        .any(|m| SCOPE_LABELS.contains(&m.name.as_str()) && matches!(m.op, MatchOp::Equal) && allowed.iter().any(|a| *a == m.value))
}

fn metric_name<'a>(selector: &'a VectorSelector, matchers: &[&'a Matcher]) -> Option<&'a str> {
    if let Some(name) = selector.name.as_deref() {
        return Some(name);
    }
    matchers.iter().find(|m| m.name == "__name__" && matches!(m.op, MatchOp::Equal)).map(|m| m.value.as_str())
}

/// 지표 선택을 모두 모은다.
fn selectors(ast: &Expr) -> Result<Vec<&VectorSelector>, ToolError> {
    let mut stack: Vec<&Expr> = vec![ast];
    let mut out = Vec::new();
    while let Some(e) = stack.pop() {
        match e {
            Expr::Aggregate(a) => {
                stack.push(&a.expr);
                if let Some(p) = &a.param {
                    stack.push(p);
                }
            }
            Expr::Unary(u) => stack.push(&u.expr),
            Expr::Binary(b) => {
                stack.push(&b.lhs);
                stack.push(&b.rhs);
            }
            Expr::Paren(p) => stack.push(&p.expr),
            Expr::Subquery(s) => stack.push(&s.expr),
            Expr::NumberLiteral(_) | Expr::StringLiteral(_) => {}
            Expr::VectorSelector(v) => out.push(v),
            Expr::MatrixSelector(m) => out.push(&m.vs),
            Expr::Call(c) => stack.extend(c.args.args.iter().map(AsRef::as_ref)),
            Expr::Extension(_) => return Err(ToolError::input("지원하지 않는 PromQL 식입니다")),
        }
    }
    Ok(out)
}

/// 범위를 벗어난 질의면 입력 오류. 고치는 방법을 오류 문장에 적어 모델이 다시 조회하게 한다.
pub fn check_query(query: &str, allowed: &[String], prefixes: &[String]) -> Result<(), ToolError> {
    if query.chars().count() > MAX_QUERY_CHARS {
        return Err(ToolError::input(format!("query 가 너무 깁니다 (최대 {MAX_QUERY_CHARS}자)")));
    }
    let ast = parser::parse(query).map_err(|e| ToolError::input(format!("PromQL 문법 오류: {e}")))?;
    for s in selectors(&ast)? {
        let base: Vec<&Matcher> = s.matchers.matchers.iter().collect();
        // `{a="1" or b="2"}` 는 갈래마다 따로 본다 (한 갈래라도 범위 밖이면 거부)
        let branches: Vec<Vec<&Matcher>> = if s.matchers.or_matchers.is_empty() {
            vec![base]
        } else {
            s.matchers.or_matchers.iter().map(|alt| base.iter().copied().chain(alt.iter()).collect()).collect()
        };
        for matchers in &branches {
            let name = metric_name(s, matchers);
            if scoped(matchers, allowed) || name.is_some_and(|n| prefixes.iter().any(|p| n.starts_with(p.as_str()))) {
                continue;
            }
            let first = allowed.first().map_or("demo", String::as_str);
            return Err(ToolError::input(format!(
                "조회 범위 밖: `{}` 에 네임스페이스 조건이 없습니다. 선택마다 {} 라벨을 `=` 로 지정하세요 (허용: {}). \
                 예: {}{{namespace=\"{first}\"}}. 네임스페이스와 무관하게 볼 수 있는 지표 접두사: {}",
                name.unwrap_or("{...}"),
                SCOPE_LABELS.get(..3).unwrap_or(&SCOPE_LABELS).join(" 또는 "),
                allowed.join(", "),
                name.unwrap_or("metric"),
                prefixes.join(", "),
            )));
        }
    }
    Ok(())
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used, clippy::panic, clippy::indexing_slicing)]
mod tests {
    use super::*;
    use crate::common::split_list;

    const ALLOWED: [&str; 11] = [
        r#"sum by (path, status) (rate(http_requests_total{namespace="demo"}[5m]))"#,
        r#"kube_pod_info{namespace="demo"}"#,
        r#"max by (pod) (container_memory_working_set_bytes{namespace="demo", container="app"}) / max by (pod) (kube_pod_container_resource_limits{namespace="demo", resource="memory"})"#,
        "node_memory_MemAvailable_bytes",
        "anomaly_score",
        "sum(demo_chaos_active) by (kind)",
        r#"ALERTS{namespace="demo", alertstate="firing"}"#,
        r#"hubble_flows_to_world_total{source="demo"}"#,
        r#"{__name__="kube_pod_info", namespace="demo"}"#,
        "histogram_quantile(0.95, sum by (le) (rate(demo_http_request_duration_seconds_bucket[5m])))",
        r#"tetragon_policy_events_total{exported_namespace="demo"}"#,
    ];

    fn denied() -> Vec<String> {
        let mut v: Vec<String> = [
            "kube_pod_info",
            "count(kube_pod_info) by (namespace)",
            r#"kube_pod_info{namespace="sapari"}"#,
            r#"kube_pod_info{namespace=~"demo|sapari"}"#,
            r#"kube_pod_info{namespace=~"demo"}"#, // 정규식은 일치 범위를 넓힐 수 있어 = 만 받는다
            r#"kube_pod_info{namespace!="x"}"#,
            r#"kube_pod_info{namespace="demo"} or kube_pod_info"#,
            r#"kube_pod_info{namespace="demo"} / on() group_left kube_secret_info"#,
            r#"{__name__=~".+"}"#,
            r#"{__name__=~"kube_secret.*"}"#,
            r#"kube_pod_info{namespace="demo" or namespace="sapari"}"#,
            r#"kube_pod_info{namespace="demo" or pod="x"}"#,
            r#"sum(rate(container_cpu_usage_seconds_total[5m])) + sum(kube_pod_info{namespace="demo"})"#,
            r#"label_replace(kube_secret_info, "namespace", "demo", "", "")"#,
            r#"kube_pod_info{pod="demo"}"#, // 범위 라벨이 아닌 라벨의 값이 demo
            r#"absent(kube_secret_info{namespace="kube-system"})"#,
            "ALERTS",
            r#"kube_pod_info{namespace="demo"} offset 5m and on() vector(1) or up"#,
            "sum(",
        ]
        .map(str::to_owned)
        .to_vec();
        v.push("x".repeat(2001));
        v
    }

    fn check(q: &str) -> Result<(), ToolError> {
        check_query(q, &split_list("demo"), &split_list("node_,kube_node_,anomaly_,demo_"))
    }

    #[test]
    fn scoped_queries_pass() {
        for q in ALLOWED {
            assert!(check(q).is_ok(), "{q}: {:?}", check(q));
        }
    }

    #[test]
    fn unscoped_queries_are_rejected() {
        let denied = denied();
        assert_eq!(denied.len(), 20);
        for q in &denied {
            assert!(matches!(check(q), Err(ToolError::Input(_))), "{q} 가 통과했다");
        }
    }

    #[test]
    fn error_tells_how_to_fix() {
        let Err(ToolError::Input(msg)) = check("kube_pod_info") else { panic!("거절돼야 한다") };
        assert!(msg.contains(r#"kube_pod_info{namespace="demo"}"#), "{msg}");
    }

    #[test]
    fn deep_nesting_does_not_overflow() {
        let q = format!("{}kube_pod_info{{namespace=\"demo\"}}{}", "(".repeat(200), ")".repeat(200));
        // 파서가 받아들이면 통과, 못 받으면 문법 오류. 어느 쪽이든 죽지 않아야 한다
        let _ = check(&q);
    }
}
