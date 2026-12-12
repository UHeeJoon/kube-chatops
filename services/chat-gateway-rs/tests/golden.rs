//! Python 판이 낸 출력(tests/golden/*.json, python/golden.py 가 뜬 것)과 같은 입력에 같은 JSON 을 내는지.
//! 사례 하나가 {"fn", "args", "out"} 이다. 비교는 JSON 값으로 한다 (키 순서는 보지 않는다).

use std::collections::HashMap;

use chat_gateway::{alerts, forward, kubescope, py, repos::check as repos, slack::layout};
use chrono::{DateTime, Utc};
use serde_json::{Map, Value, json};

fn cases(name: &str) -> Vec<Value> {
    let path = format!("{}/tests/golden/{name}.json", env!("CARGO_MANIFEST_DIR"));
    let text = std::fs::read_to_string(&path).unwrap_or_default();
    let v: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
    let out = v.as_array().cloned().unwrap_or_default();
    assert!(!out.is_empty(), "{path} 를 읽지 못했다");
    out
}

fn arg(c: &Value, i: usize) -> &Value {
    c.get("args").and_then(|a| a.get(i)).unwrap_or(&Value::Null)
}

fn s(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}

fn blocks(v: &Value) -> Option<&[Value]> {
    v.as_array().map(Vec::as_slice)
}

fn time(v: &Value) -> DateTime<Utc> {
    DateTime::parse_from_rfc3339(s(v)).map(|d| d.with_timezone(&Utc)).unwrap_or_default()
}

fn obj(v: &Value) -> Map<String, Value> {
    v.as_object().cloned().unwrap_or_default()
}

fn known(v: &Value) -> HashMap<String, String> {
    obj(v).into_iter().map(|(k, v)| (k, s(&v).to_string())).collect()
}

/// 다른 사례를 모아 실패로 보인다 (처음 몇 개만 자세히).
fn run(name: &str, eval: impl Fn(&str, &Value) -> Option<Value>) {
    let all = cases(name);
    let mut bad = Vec::new();
    let mut seen = 0;
    for c in &all {
        let f = s(c.get("fn").unwrap_or(&Value::Null));
        let Some(got) = eval(f, c) else { continue };
        seen += 1;
        let want = c.get("out").cloned().unwrap_or(Value::Null);
        if got != want {
            bad.push(format!(
                "{f}({})\n  기대: {want}\n  실제: {got}",
                py::take(&c.get("args").map(Value::to_string).unwrap_or_default(), 400)
            ));
        }
    }
    assert!(seen == all.len(), "{name}: 처리하지 않은 fn 이 있다 ({seen}/{})", all.len());
    assert!(
        bad.is_empty(),
        "{name}: {}/{} 사례가 다르다\n{}",
        bad.len(),
        all.len(),
        bad.iter().take(8).cloned().collect::<Vec<_>>().join("\n")
    );
}

#[test]
fn alerts_match_python() {
    run("alerts", |f, c| {
        Some(match f {
            "describe" => alerts::describe(arg(c, 0)).to_value(),
            "render" => alerts::render(arg(c, 0), s(arg(c, 1)), s(arg(c, 2)), time(arg(c, 3))),
            "thread_note" => json!(alerts::thread_note(arg(c, 0), time(arg(c, 1)))),
            "details" => json!(alerts::details(arg(c, 0))),
            "group_id" => json!(alerts::group_id(arg(c, 0))),
            "value_fields" => json!(alerts::value_fields(s(arg(c, 0))).into_iter().map(|(k, v)| json!([k, v])).collect::<Vec<_>>()),
            "one_line" => json!(alerts::one_line(s(arg(c, 0)), arg(c, 1).as_u64().unwrap_or(300) as usize)),
            "kst" => json!(alerts::kst(arg(c, 0).as_str(), arg(c, 1).as_bool().unwrap_or(true))),
            "fill" => json!(alerts::catalog::fill(s(arg(c, 0)), &obj(arg(c, 1)))),
            "value_of" => json!(alerts::catalog::get(s(arg(c, 0))).map(|e| alerts::catalog::value_of(e, s(arg(c, 1)))).unwrap_or_default()),
            _ => return None,
        })
    });
}

#[test]
fn slack_and_kubescope_match_python() {
    run("slack", |f, c| {
        Some(match f {
            "to_slack" => {
                let (b, att) = layout::to_slack(blocks(arg(c, 0)));
                json!([b, att])
            }
            "from_slack" => layout::from_slack(Some(arg(c, 0)).filter(|v| !v.is_null())),
            "body_text" => json!(kubescope::body_text(s(arg(c, 0)), blocks(arg(c, 1)))),
            "actions" => json!(kubescope::actions(blocks(arg(c, 0)))),
            "plain" => {
                let (t, links) = kubescope::plain(s(arg(c, 0)));
                json!([t, links])
            }
            "names" => json!(kubescope::names(s(arg(c, 0)), &known(arg(c, 1)))),
            "rename" => kubescope::rename(arg(c, 0), &known(arg(c, 1))),
            "payload" => {
                let meta = if arg(c, 0).is_null() { None } else { kubescope::Meta::parse(arg(c, 0)).ok() };
                match meta {
                    None => json!("invalid"),
                    Some(m) => {
                        kubescope::payload(&m, s(arg(c, 1)), blocks(arg(c, 2)), s(arg(c, 3)), Some(arg(c, 4)).filter(|w| !w.is_null()))
                    }
                }
            }
            "update" => kubescope::update(s(arg(c, 0)), s(arg(c, 1)), blocks(arg(c, 2)), arg(c, 3).clone()),
            "answer" => {
                let run = Some(arg(c, 4).clone()).filter(|r| !r.is_null());
                kubescope::answer(arg(c, 0).as_u64().unwrap_or(0), s(arg(c, 1)), s(arg(c, 2)), blocks(arg(c, 3)), run)
            }
            "run_of" => kubescope::run_of(Some(arg(c, 0)).filter(|v| !v.is_null())).unwrap_or(Value::Null),
            "key_thread" => match kubescope::key_thread(s(arg(c, 0))) {
                Ok(n) => json!({"ok": n}),
                Err(_) => json!({"err": "ValueError"}),
            },
            "py_len" => json!(py::char_len(&py::dumps(arg(c, 0), false, false))),
            "py_dumps_sorted_ascii" => json!(py::dumps(arg(c, 0), true, true)),
            _ => return None,
        })
    });
}

#[test]
fn repos_match_python() {
    let all = cases("repos");
    let raw = all.iter().find(|c| c.get("fn") == Some(&json!("parse"))).map(|c| arg(c, 0).clone()).unwrap_or(Value::Null);
    let conns = repos::parse(&raw).unwrap_or_default();
    assert!(!conns.is_empty(), "고정 사례의 연결 목록을 읽지 못했다");
    let conn = |name: &Value| conns.iter().find(|c| c.name == s(name));
    run("repos", |f, c| {
        Some(match f {
            "parse" => match repos::parse(arg(c, 0)) {
                Ok(cs) => json!({"ok": cs.iter().map(|c| (c.name.clone(), c.public())).collect::<Map<_, _>>()}),
                Err(_) => json!({"err": "ValueError"}),
            },
            "resolve" => {
                let conn = conn(arg(c, 0))?;
                let body = arg(c, 3).as_object().cloned();
                let (rest, query, body) = repos::resolve(conn, s(arg(c, 1)), obj(arg(c, 2)), body);
                json!([rest, query, body])
            }
            "check" => {
                let conn = conn(arg(c, 0))?;
                let body = arg(c, 4).as_object().cloned();
                json!(repos::check(conn, s(arg(c, 1)), s(arg(c, 2)), &obj(arg(c, 3)), body.as_ref()))
            }
            "is_link" => json!(forward::is_link(s(arg(c, 0)))),
            "delays" => json!(forward::delays(arg(c, 0).as_f64().unwrap_or(0.0))),
            _ => return None,
        })
    });
}
