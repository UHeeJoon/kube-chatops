//! 저장소 연결 목록과 허용 판단. 연결 목록만 보는 순수 함수이고, GitHub 호출(broker)보다 먼저 한다.
//!
//! 연결 하나의 모양 (이름 → 값):
//!   repo            "owner/name"
//!   branch          기본 브랜치 (없으면 main)
//!   paths           고칠 수 있는 파일 (fnmatch 패턴. `*` 는 `/` 도 넘는다)
//!   deny            paths 에 맞아도 막을 파일 (선택)
//!   file            용도가 파일 하나일 때 그 경로 (선택, paths 에 자동 포함). `{name}` 을 한 번 넣으면 항목마다 파일 하나:
//!                   워크플로가 `contents/@file:<이름>` 으로 부르고(이름은 소문자·숫자·-), paths 에는 `{name}` 자리를 `*` 로 넣는다
//!   direct_commit   기본 브랜치에 바로 커밋해도 되는가 (없으면 false)
//!   pull_request    브랜치를 만들고 PR 을 올려도 되는가 (없으면 false)
//!   branch_prefix   만들 수 있는 브랜치 이름의 앞부분 (없으면 "policy/")

use std::sync::LazyLock;

use regex::Regex;
use serde_json::{Map, Value, json};

use crate::py;

fn re(p: &str) -> Option<Regex> {
    Regex::new(p).ok()
}

static NAME: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[a-z][a-z0-9-]{0,31}$"));
static REPO: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$"));
static BRANCH: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$"));
static PATH: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$"));
static SHA: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[a-f0-9]{7,40}$"));
static FILE_NAME: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[a-z0-9][a-z0-9-]{0,62}$"));
const NAME_SLOT: &str = "{name}";

fn is(r: &Option<Regex>, s: &str) -> bool {
    r.as_ref().is_some_and(|r| r.is_match(s))
}

pub struct Connection {
    pub name: String,
    pub repo: String,
    pub branch: String,
    pub paths: Vec<String>,
    pub deny: Vec<String>,
    pub file: Option<String>,
    pub direct_commit: bool,
    pub pull_request: bool,
    pub branch_prefix: String,
    path_res: Vec<Regex>,
    deny_res: Vec<Regex>,
}

impl Connection {
    pub fn public(&self) -> Value {
        json!({"name": self.name, "repo": self.repo, "branch": self.branch, "paths": self.paths, "file": self.file,
               "direct_commit": self.direct_commit, "pull_request": self.pull_request, "branch_prefix": self.branch_prefix})
    }

    pub fn allows_path(&self, path: &str) -> bool {
        if !is(&PATH, path) || path.split('/').any(|p| p == "..") {
            return false;
        }
        if self.deny_res.iter().any(|r| r.is_match(path)) {
            return false;
        }
        self.path_res.iter().any(|r| r.is_match(path))
    }

    pub fn allows_new_branch(&self, branch: &str) -> bool {
        self.pull_request
            && is(&BRANCH, branch)
            && !branch.contains("..")
            && branch != self.branch
            && branch.starts_with(&self.branch_prefix)
            && branch.len() > self.branch_prefix.len()
    }
}

/// Python `fnmatch.translate` 와 같은 뜻의 정규식 (`*` 는 `/` 도 넘는다, `[!...]` 는 부정, 닫히지 않은 `[` 는 글자).
pub fn glob(pat: &str) -> Option<Regex> {
    let cs: Vec<char> = pat.chars().collect();
    let mut out = String::from("(?s)^(?:");
    let mut i = 0;
    while let Some(&c) = cs.get(i) {
        i += 1;
        match c {
            '*' => {
                while cs.get(i) == Some(&'*') {
                    i += 1;
                }
                out.push_str(".*");
            }
            '?' => out.push('.'),
            '[' => {
                let mut j = i;
                if cs.get(j) == Some(&'!') {
                    j += 1;
                }
                if cs.get(j) == Some(&']') {
                    j += 1;
                }
                while cs.get(j).is_some_and(|c| *c != ']') {
                    j += 1;
                }
                if cs.get(j).is_none() {
                    out.push_str(r"\[");
                    continue;
                }
                let stuff: Vec<char> = cs.get(i..j).map(<[char]>::to_vec).unwrap_or_default();
                i = j + 1;
                let negate = stuff.first() == Some(&'!');
                let items: Vec<char> = stuff.into_iter().skip(usize::from(negate)).collect();
                if items.is_empty() {
                    // "[!]" 는 아무 글자 하나, "[]" 는 앞에서 걸러져 오지 않는다
                    out.push_str(if negate { "." } else { "[^\\s\\S]" });
                    continue;
                }
                let mut class = String::new();
                let mut k = 0;
                while let Some(&a) = items.get(k) {
                    if items.get(k + 1) == Some(&'-')
                        && let Some(&b) = items.get(k + 2)
                    {
                        if a <= b {
                            class.push_str(&format!("{}-{}", class_char(a), class_char(b)));
                        }
                        k += 3;
                    } else {
                        class.push_str(&class_char(a));
                        k += 1;
                    }
                }
                if class.is_empty() {
                    out.push_str(if negate { "." } else { "[^\\s\\S]" });
                } else {
                    out.push_str(&format!("[{}{class}]", if negate { "^" } else { "" }));
                }
            }
            c => out.push_str(&regex::escape(&c.to_string())),
        }
    }
    out.push_str(")$");
    Regex::new(&out).ok()
}

fn class_char(c: char) -> String {
    if c.is_ascii_alphanumeric() || !c.is_ascii() { c.to_string() } else { format!("\\{c}") }
}

const KEYS: &[&str] = &["repo", "branch", "paths", "deny", "file", "direct_commit", "pull_request", "branch_prefix"];

fn strings(v: Option<&Value>) -> Result<Vec<String>, String> {
    match v {
        None => Ok(vec![]),
        Some(Value::Array(a)) => Ok(a.iter().map(py::pystr).collect()),
        Some(Value::String(s)) => Ok(s.chars().map(String::from).collect()),
        Some(Value::Object(o)) => Ok(o.keys().cloned().collect()),
        Some(_) => Err("목록이어야 합니다".into()),
    }
}

/// 연결 목록을 읽는다. 틀린 항목이 하나라도 있으면 전체를 거절한다 (반쯤 맞는 설정으로 뜨지 않게).
pub fn parse(raw: &Value) -> Result<Vec<Connection>, String> {
    let raw = raw.as_object().ok_or("연결 목록은 객체여야 합니다")?;
    let mut out = Vec::new();
    for (name, v) in raw {
        let Some(v) = v.as_object().filter(|_| is(&NAME, name)) else {
            return Err(format!("연결 이름이 올바르지 않습니다: {name:?}"));
        };
        let mut unknown: Vec<&String> = v.keys().filter(|k| !KEYS.contains(&k.as_str())).collect();
        if !unknown.is_empty() {
            unknown.sort();
            return Err(format!("{name}: 모르는 항목 {unknown:?}"));
        }
        let repo = v.get("repo").map(py::pystr).unwrap_or_default();
        let branch = v.get("branch").map_or_else(|| "main".to_string(), py::pystr);
        if !is(&REPO, &repo) || !is(&BRANCH, &branch) {
            return Err(format!("{name}: repo 는 owner/name, branch 는 브랜치 이름이어야 합니다"));
        }
        let file = v.get("file").filter(|f| !f.is_null()).map(py::pystr);
        if let Some(f) = &file
            && (!is(&PATH, &f.replacen(NAME_SLOT, "x", 1)) || f.matches(NAME_SLOT).count() > 1)
        {
            return Err(format!("{name}: file 경로가 올바르지 않습니다"));
        }
        let file = file.filter(|f| !f.is_empty());
        let mut paths = strings(v.get("paths")).map_err(|e| format!("{name}: paths {e}"))?;
        if let Some(f) = &file {
            paths.push(f.replace(NAME_SLOT, "*"));
        }
        let deny = strings(v.get("deny")).map_err(|e| format!("{name}: deny {e}"))?;
        if paths.is_empty() || paths.iter().chain(&deny).any(|p| p.is_empty() || p.starts_with('/') || p.contains("..")) {
            return Err(format!("{name}: paths 가 비었거나 올바르지 않습니다"));
        }
        let prefix = v.get("branch_prefix").map_or_else(|| "policy/".to_string(), py::pystr);
        if !is(&BRANCH, &prefix) || !prefix.ends_with('/') {
            return Err(format!("{name}: branch_prefix 는 '/' 로 끝나는 브랜치 앞부분이어야 합니다"));
        }
        let compile = |ps: &[String]| -> Result<Vec<Regex>, String> {
            ps.iter().map(|p| glob(p).ok_or_else(|| format!("{name}: 패턴 {p:?} 를 읽지 못했습니다"))).collect()
        };
        out.push(Connection {
            name: name.clone(),
            repo,
            branch,
            path_res: compile(&paths)?,
            deny_res: compile(&deny)?,
            paths,
            deny,
            file,
            direct_commit: v.get("direct_commit") == Some(&Value::Bool(true)),
            pull_request: v.get("pull_request") == Some(&Value::Bool(true)),
            branch_prefix: prefix,
        });
    }
    Ok(out)
}

pub type Query = Map<String, Value>;

/// 워크플로가 몰라도 되는 것을 연결에서 채운다: `@file` → 연결의 파일 (`@file:<이름>` → 항목마다 파일), `@default` → 기본 브랜치.
pub fn resolve(
    conn: &Connection,
    rest: &str,
    query: Query,
    body: Option<Map<String, Value>>,
) -> (String, Query, Option<Map<String, Value>>) {
    let mut rest = rest.to_string();
    if let Some(file) = &conn.file {
        if !file.contains(NAME_SLOT) && rest == "contents/@file" {
            rest = format!("contents/{file}");
        } else if file.contains(NAME_SLOT)
            && let Some(item) = rest.strip_prefix("contents/@file:")
            && is(&FILE_NAME, item)
        {
            // 틀린 이름은 그대로 두면 check 가 거절한다
            rest = format!("contents/{}", file.replace(NAME_SLOT, item));
        }
    }
    if rest == "git/ref/heads/@default" {
        rest = format!("git/ref/heads/{}", conn.branch);
    }
    let default = |keys: &[&str], m: Map<String, Value>| -> Map<String, Value> {
        m.into_iter()
            .map(|(k, v)| if keys.contains(&k.as_str()) && v == "@default" { (k, Value::String(conn.branch.clone())) } else { (k, v) })
            .collect()
    };
    let query = default(&["ref", "sha"], query);
    let body = body.map(|b| default(&["base", "branch"], b));
    (rest, query, body)
}

fn only(keys: &Map<String, Value>, allowed: &[&str]) -> bool {
    keys.keys().all(|k| allowed.contains(&k.as_str()))
}

fn qs<'a>(q: &'a Query, key: &str) -> Option<&'a str> {
    q.get(key).and_then(Value::as_str)
}

/// 이 연결로 이 GitHub 호출을 해도 되는가. 되면 None, 안 되면 이유.
///
/// 여는 것은 워크플로가 실제로 쓰는 것뿐이다: 파일 읽기, 파일의 커밋 목록, 기본 브랜치 위치, 브랜치 만들기,
/// 파일 커밋, PR 만들기. 그 밖의 GitHub API 는 모두 거절한다.
pub fn check(conn: &Connection, method: &str, rest: &str, query: &Query, body: Option<&Map<String, Value>>) -> Option<String> {
    let empty = Map::new();
    let body = body.unwrap_or(&empty);
    let deny = |s: &str| Some(s.to_string());
    if method == "GET"
        && let Some(path) = rest.strip_prefix("contents/")
    {
        let r = qs(query, "ref").unwrap_or(&conn.branch);
        if !only(query, &["ref"]) || !(r == conn.branch || is(&SHA, r) || conn.allows_new_branch(r)) {
            return deny("읽을 수 있는 것은 기본 브랜치, 커밋, 이 연결이 만든 브랜치뿐입니다");
        }
        return if conn.allows_path(path) { None } else { deny("이 연결이 다루는 파일이 아닙니다") };
    }
    if method == "GET" && rest == "commits" {
        if !only(query, &["sha", "path", "per_page"]) || qs(query, "sha").unwrap_or(&conn.branch) != conn.branch {
            return deny("커밋 목록은 기본 브랜치의 것만 봅니다");
        }
        let per_page = qs(query, "per_page").unwrap_or("2");
        if !py::is_digits(per_page) || !per_page.parse::<u64>().is_ok_and(|n| n <= 10) {
            return deny("per_page 는 10 이하");
        }
        return if conn.allows_path(qs(query, "path").unwrap_or("")) {
            None
        } else {
            deny("이 연결이 다루는 파일이 아닙니다")
        };
    }
    if method == "GET" && rest == format!("git/ref/heads/{}", conn.branch) {
        return if query.is_empty() { None } else { deny("인자를 받지 않습니다") };
    }
    if method == "POST" && rest == "git/refs" {
        let r = body.get("ref").map(py::pystr).unwrap_or_default();
        if !only(body, &["ref", "sha"]) || !is(&SHA, &body.get("sha").map(py::pystr).unwrap_or_default()) {
            return deny("ref 와 sha 만 받습니다");
        }
        let ok = r.strip_prefix("refs/heads/").is_some_and(|b| conn.allows_new_branch(b));
        if !ok {
            return Some(if conn.pull_request {
                format!("이 연결은 '{}' 로 시작하는 브랜치만 만들 수 있습니다", conn.branch_prefix)
            } else {
                "이 연결은 브랜치를 만들 수 없습니다".to_string()
            });
        }
        return None;
    }
    if method == "PUT"
        && let Some(path) = rest.strip_prefix("contents/")
    {
        if !query.is_empty()
            || !only(body, &["message", "content", "sha", "branch"])
            || !body.get("content").is_some_and(Value::is_string)
            || !py::truthy(body.get("message"))
        {
            return deny("message, content, sha, branch 만 받습니다");
        }
        if !conn.allows_path(path) {
            return deny("이 연결이 다루는 파일이 아닙니다");
        }
        let branch = body.get("branch").map_or_else(|| conn.branch.clone(), py::pystr);
        if branch == conn.branch {
            return if conn.direct_commit {
                None
            } else {
                deny("이 연결은 기본 브랜치에 바로 커밋할 수 없습니다 (PR 로만)")
            };
        }
        return if conn.allows_new_branch(&branch) { None } else { deny("이 연결이 만들 수 있는 브랜치가 아닙니다") };
    }
    if method == "POST" && rest == "pulls" {
        if !only(body, &["title", "head", "base", "body"]) || !py::truthy(body.get("title")) {
            return deny("title, head, base, body 만 받습니다");
        }
        let head = body.get("head").map(py::pystr).unwrap_or_default();
        if body.get("base") != Some(&Value::String(conn.branch.clone())) || !conn.allows_new_branch(&head) {
            return deny("PR 은 이 연결이 만든 브랜치에서 기본 브랜치로만 올립니다");
        }
        return None;
    }
    deny("이 연결로는 할 수 없는 호출입니다")
}

/// 설치 토큰에 담을 권한: 이 호출에 필요한 만큼만.
pub fn permissions(method: &str, rest: &str) -> Value {
    if rest == "pulls" {
        return json!({"pull_requests": "write"});
    }
    json!({"contents": if method == "GET" { "read" } else { "write" }})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn glob_follows_fnmatch() {
        let m = |p: &str, s: &str| glob(p).is_some_and(|r| r.is_match(s));
        assert!(m("*/*/*.yaml", "a/b/c.yaml"));
        assert!(m("*.yaml", "a/b/c.yaml")); // * 는 / 도 넘는다
        assert!(!m("*.yaml", "a.yml"));
        assert!(m("a/?.txt", "a/b.txt"));
        assert!(m("c/[!x]y", "c/zy"));
        assert!(!m("c/[!x]y", "c/xy"));
        assert!(m("e/file[.yaml", "e/file[.yaml"));
        assert!(m("b/[ab]*.md", "b/abc.md"));
        assert!(!m("b/[ab]*.md", "b/c.md"));
        assert!(m("x.y", "x.y"));
        assert!(!m("x.y", "xzy"));
    }
}
