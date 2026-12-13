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
//!
//! 수정안 루프(agent)가 쓸 수 있는 연결만 아래를 더한다. role 이 없는 연결은 agent 토큰으로 쓸 수 없다.
//!   role            manifests (설정) | code (앱 코드)
//!   scope           code 의 갈래: backend | frontend (선택)
//!   enabled         agent 가 이 연결을 써도 되는가 (없으면 true). 끄면 새 수정안도, 진행 중인 수정안의 다음 단계도 막힌다
//!   llm_allowed     이 저장소의 파일을 모델(Claude API)에 보내도 되는가 (없으면 false)
//!   checks          fix/ 브랜치에서 판정할 CI 검사 이름들. code 는 기본 브랜치 규칙의 필수 검사에도 있어야 한다
//!   images          code: 이미지 저장소 → 저장소 안의 경로 ("ghcr.io/o/r/demo-app": "demo/demo-app")
//! agent 는 기본 브랜치에 쓰지 못한다: fix/ 브랜치 만들기·커밋·지우기, 그 브랜치에서 기본 브랜치로 PR, 읽기(파일, 커밋, 비교, CI 결과·로그, PR 상태)만.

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
static FIX_BRANCH: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^fix/[a-z0-9][a-z0-9-]{0,62}$"));
static CHECK_NAME: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[A-Za-z0-9][A-Za-z0-9 ._()/:-]{0,99}$"));
static IMAGE: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9._-]+)+$"));
static DIGITS: LazyLock<Option<Regex>> = LazyLock::new(|| re(r"^[0-9]{1,20}$"));
/// agent 가 만들 수 있는 브랜치의 앞부분
pub const FIX_PREFIX: &str = "fix/";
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
    pub role: Option<String>,
    pub scope: Option<String>,
    pub enabled: bool,
    pub llm_allowed: bool,
    pub checks: Vec<String>,
    pub images: Vec<(String, String)>,
    path_res: Vec<Regex>,
    deny_res: Vec<Regex>,
}

impl Connection {
    pub fn public(&self) -> Value {
        let mut v = json!({"name": self.name, "repo": self.repo, "branch": self.branch, "paths": self.paths, "file": self.file,
                           "direct_commit": self.direct_commit, "pull_request": self.pull_request, "branch_prefix": self.branch_prefix});
        // 수정안 루프 항목은 그 연결(role 있음)에만 보인다. 없는 연결은 Python 판과 같은 모양 그대로
        if let (Some(role), Some(o)) = (&self.role, v.as_object_mut()) {
            let images: Map<String, Value> = self.images.iter().map(|(k, p)| (k.clone(), json!(p))).collect();
            for (k, x) in [
                ("role", json!(role)),
                ("scope", json!(self.scope)),
                ("enabled", json!(self.enabled)),
                ("llm_allowed", json!(self.llm_allowed)),
                ("checks", json!(self.checks)),
                ("images", Value::Object(images)),
            ] {
                o.insert(k.into(), x);
            }
        }
        v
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

    /// agent 가 목록을 읽을 수 있는 폴더: 이 연결이 다루는 YAML 이 바로 아래에 올 수 있는 곳.
    /// 폴더 소스 앱에서 대상 리소스를 정의한 파일을 찾을 때 쓴다. 응답은 `dir_listing` 으로 거른다.
    pub fn allows_dir(&self, dir: &str) -> bool {
        !dir.is_empty() && !dir.ends_with('/') && ["_.yaml", "_.yml"].iter().any(|f| self.allows_path(&format!("{dir}/{f}")))
    }

    /// 폴더 목록 응답에서 이 연결이 다루는 파일만 남긴다 (이름·경로·sha·크기). 목록이 아니면(파일이면) None.
    pub fn dir_listing(&self, data: &Value) -> Option<Value> {
        let items = data.as_array()?;
        let keep: Vec<Value> = items
            .iter()
            .filter(|e| e.get("type").and_then(Value::as_str) == Some("file"))
            .filter(|e| e.get("path").and_then(Value::as_str).is_some_and(|p| self.allows_path(p)))
            .map(|e| json!({"type": "file", "name": e.get("name"), "path": e.get("path"), "sha": e.get("sha"), "size": e.get("size")}))
            .collect();
        Some(Value::Array(keep))
    }

    /// 기본 브랜치에 PR 규칙이 있어야 agent 가 쓸 수 있는가: 앱 코드, 그리고 기본 브랜치에 바로 커밋하지 않는 설정 저장소.
    /// (바로 커밋하는 설정 저장소는 롤백·증설 조치가 main 에 쓰므로 규칙 대신 agent 토큰의 범위가 main 을 지킨다)
    pub fn needs_pr_rule(&self) -> bool {
        self.role.as_deref() == Some("code") || (self.role.as_deref() == Some("manifests") && !self.direct_commit)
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

const KEYS: &[&str] = &[
    "repo",
    "branch",
    "paths",
    "deny",
    "file",
    "direct_commit",
    "pull_request",
    "branch_prefix",
    "role",
    "scope",
    "enabled",
    "llm_allowed",
    "checks",
    "images",
];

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
        let role = v.get("role").filter(|r| !r.is_null()).map(py::pystr);
        if role.as_deref().is_some_and(|r| r != "manifests" && r != "code") {
            return Err(format!("{name}: role 은 manifests 또는 code 입니다"));
        }
        let scope = v.get("scope").filter(|r| !r.is_null()).map(py::pystr);
        if scope.is_some() && (role.as_deref() != Some("code") || !matches!(scope.as_deref(), Some("backend" | "frontend"))) {
            return Err(format!("{name}: scope 는 role code 에만, backend 또는 frontend 입니다"));
        }
        let checks = strings(v.get("checks")).map_err(|e| format!("{name}: checks {e}"))?;
        if checks.iter().any(|c| !is(&CHECK_NAME, c)) || checks.len() > 10 {
            return Err(format!("{name}: checks 는 CI 검사 이름 10개까지입니다"));
        }
        if role.as_deref() == Some("code") && checks.is_empty() {
            return Err(format!("{name}: role code 는 checks (판정할 CI 검사)가 있어야 합니다"));
        }
        let mut images = Vec::new();
        match v.get("images") {
            None | Some(Value::Null) => {}
            Some(Value::Object(m)) if role.as_deref() == Some("code") => {
                for (img, path) in m {
                    let path = path.as_str().unwrap_or_default();
                    if !is(&IMAGE, img) || !is(&PATH, path) {
                        return Err(format!("{name}: images 는 이미지 저장소 → 저장소 안의 경로입니다"));
                    }
                    images.push((img.clone(), path.to_string()));
                }
            }
            Some(_) => return Err(format!("{name}: images 는 role code 에만, 객체입니다")),
        }
        let flag = |k: &str, default: bool| match v.get(k) {
            None => Ok(default),
            Some(Value::Bool(b)) => Ok(*b),
            Some(_) => Err(format!("{name}: {k} 는 true 또는 false 입니다")),
        };
        let (enabled, llm_allowed) = (flag("enabled", true)?, flag("llm_allowed", false)?);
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
            role,
            scope,
            enabled,
            llm_allowed,
            checks,
            images,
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

/// agent 가 쓸 수 있는 브랜치 (fix/<id>, fix/<id>-repro, fix/<id>-revert …).
pub fn is_fix_branch(b: &str) -> bool {
    is(&FIX_BRANCH, b)
}

/// 읽을 수 있는 ref: 기본 브랜치, 커밋, fix/ 브랜치.
fn agent_ref(conn: &Connection, r: &str) -> bool {
    r == conn.branch || is(&SHA, r) || is_fix_branch(r)
}

/// job 로그 경로면 job id.
pub fn job_log(rest: &str) -> Option<u64> {
    let id = rest.strip_prefix("actions/jobs/")?.strip_suffix("/logs")?;
    if is(&DIGITS, id) { id.parse().ok() } else { None }
}

/// agent 토큰으로 이 호출을 해도 되는가. 되면 None, 안 되면 이유.
/// n8n 의 check 와 따로 둔다: agent 는 연결이 direct_commit 이어도 기본 브랜치에 쓰지 못하고, fix/ 브랜치만 다룬다.
pub fn check_agent(conn: &Connection, method: &str, rest: &str, query: &Query, body: Option<&Map<String, Value>>) -> Option<String> {
    let empty = Map::new();
    let body = body.unwrap_or(&empty);
    let deny = |s: &str| Some(s.to_string());
    if conn.role.is_none() {
        return deny("수정안 루프가 쓸 수 있는 연결이 아닙니다 (role 없음)");
    }
    if !conn.enabled {
        return deny("이 연결은 수정안 루프에서 꺼져 있습니다 (enabled false)");
    }
    match method {
        "GET" => {
            if let Some(path) = rest.strip_prefix("contents/") {
                if !only(query, &["ref"]) || !agent_ref(conn, qs(query, "ref").unwrap_or(&conn.branch)) {
                    return deny("읽을 수 있는 것은 기본 브랜치, 커밋, fix/ 브랜치뿐입니다");
                }
                return if conn.allows_path(path) || conn.allows_dir(path) {
                    None
                } else {
                    deny("이 연결이 다루는 파일이 아닙니다")
                };
            }
            if rest == "commits" {
                let per_page = qs(query, "per_page").unwrap_or("2");
                if !only(query, &["sha", "path", "per_page"])
                    || !agent_ref(conn, qs(query, "sha").unwrap_or(&conn.branch))
                    || !py::is_digits(per_page)
                    || !per_page.parse::<u64>().is_ok_and(|n| n <= 10)
                {
                    return deny("커밋 목록은 sha(기본·fix/ 브랜치, 커밋), path, per_page(10 이하)만 받습니다");
                }
                return if conn.allows_path(qs(query, "path").unwrap_or("")) {
                    None
                } else {
                    deny("이 연결이 다루는 파일이 아닙니다")
                };
            }
            if let Some(b) = rest.strip_prefix("git/ref/heads/") {
                return if query.is_empty() && (b == conn.branch || is_fix_branch(b)) {
                    None
                } else {
                    deny("기본 브랜치와 fix/ 브랜치의 위치만 읽습니다")
                };
            }
            if let Some(spec) = rest.strip_prefix("compare/") {
                let ok = spec.split_once("...").is_some_and(|(a, b)| agent_ref(conn, a) && agent_ref(conn, b));
                return if ok && only(query, &["per_page", "page"]) {
                    None
                } else {
                    deny("비교는 기본 브랜치·커밋·fix/ 브랜치 사이만 합니다")
                };
            }
            if let Some(r) = rest.strip_prefix("commits/").and_then(|x| x.strip_suffix("/check-runs")) {
                return if (is(&SHA, r) || is_fix_branch(r)) && only(query, &["per_page", "filter", "check_name"]) {
                    None
                } else {
                    deny("CI 결과는 커밋이나 fix/ 브랜치의 것만 읽습니다")
                };
            }
            if job_log(rest).is_some() {
                return if query.is_empty() { None } else { deny("인자를 받지 않습니다") };
            }
            if let Some(n) = rest.strip_prefix("pulls/") {
                return if is(&DIGITS, n) && query.is_empty() { None } else { deny("PR 은 번호로 하나씩 읽습니다") };
            }
            deny("이 연결로는 할 수 없는 호출입니다")
        }
        "POST" if rest == "git/refs" => {
            let r = body.get("ref").map(py::pystr).unwrap_or_default();
            if !only(body, &["ref", "sha"]) || !is(&SHA, &body.get("sha").map(py::pystr).unwrap_or_default()) {
                return deny("ref 와 sha 만 받습니다");
            }
            if r.strip_prefix("refs/heads/").is_some_and(is_fix_branch) {
                None
            } else {
                deny("만들 수 있는 브랜치는 fix/ 로 시작하는 것뿐입니다")
            }
        }
        "PUT" => {
            let Some(path) = rest.strip_prefix("contents/") else { return deny("이 연결로는 할 수 없는 호출입니다") };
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
            let branch = body.get("branch").map(py::pystr).unwrap_or_default();
            if is_fix_branch(&branch) {
                None
            } else {
                deny("수정안은 fix/ 브랜치에만 커밋합니다 (기본 브랜치는 PR 로만)")
            }
        }
        "POST" if rest == "pulls" => {
            if !only(body, &["title", "head", "base", "body"]) || !py::truthy(body.get("title")) {
                return deny("title, head, base, body 만 받습니다");
            }
            let head = body.get("head").map(py::pystr).unwrap_or_default();
            if body.get("base") != Some(&Value::String(conn.branch.clone())) || !is_fix_branch(&head) {
                return deny("PR 은 fix/ 브랜치에서 기본 브랜치로만 올립니다");
            }
            None
        }
        "DELETE" => {
            let ok = rest.strip_prefix("git/refs/heads/").is_some_and(is_fix_branch) && query.is_empty() && body.is_empty();
            if ok { None } else { deny("지울 수 있는 것은 fix/ 브랜치뿐입니다") }
        }
        _ => deny("이 연결로는 할 수 없는 호출입니다"),
    }
}

/// 기본 브랜치 규칙(GitHub `rules/branches/<branch>` 응답)이 agent 가 이 연결을 쓰기에 모자라면 이유.
pub fn rule_problem(conn: &Connection, rules: &Value) -> Option<String> {
    if !conn.needs_pr_rule() {
        return None;
    }
    let rules = rules.as_array().map(Vec::as_slice).unwrap_or_default();
    if of_type(rules, "pull_request").next().is_none() {
        return Some(format!("{} 의 {} 에 PR 필수 규칙이 없습니다", conn.repo, conn.branch));
    }
    if conn.role.as_deref() == Some("code") {
        let required: Vec<&str> = of_type(rules, "required_status_checks")
            .filter_map(|r| r.pointer("/parameters/required_status_checks").and_then(Value::as_array))
            .flatten()
            .filter_map(|c| c.get("context").and_then(Value::as_str))
            .collect();
        let missing: Vec<&String> = conn.checks.iter().filter(|c| !required.contains(&c.as_str())).collect();
        if !missing.is_empty() {
            return Some(format!("{} 의 {} 규칙에 필수 검사 {missing:?} 가 없습니다", conn.repo, conn.branch));
        }
    }
    None
}

fn of_type<'a>(rules: &'a [Value], t: &'a str) -> impl Iterator<Item = &'a Value> + 'a {
    rules.iter().filter(move |r| r.get("type").and_then(Value::as_str) == Some(t))
}

/// 설치 토큰에 담을 권한: 이 호출에 필요한 만큼만.
pub fn permissions(method: &str, rest: &str) -> Value {
    if rest == "pulls" || rest.starts_with("pulls/") {
        return json!({"pull_requests": if method == "GET" { "read" } else { "write" }});
    }
    if rest.ends_with("/check-runs") {
        return json!({"checks": "read"});
    }
    if job_log(rest).is_some() {
        return json!({"actions": "read"});
    }
    if rest.starts_with("rules/") {
        return json!({"metadata": "read"});
    }
    json!({"contents": if method == "GET" { "read" } else { "write" }})
}

#[cfg(test)]
#[allow(clippy::panic)] // 시험의 실패는 panic 으로 알린다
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

    fn conns() -> Vec<Connection> {
        let raw = json!({
            "workloads": {"repo": "o/deploy", "paths": ["*/*/*.yaml"], "deny": ["aiops/*"], "direct_commit": true, "pull_request": true, "role": "manifests"},
            "democode": {"repo": "o/app", "paths": ["demo/*"], "role": "code", "scope": "backend", "checks": ["test"],
                         "images": {"ghcr.io/o/app/demo-app": "demo/demo-app"}},
            "model": {"repo": "o/deploy", "file": "mlops/x.yaml", "direct_commit": true}
        });
        match parse(&raw) {
            Ok(c) => c,
            Err(e) => panic!("{e}"),
        }
    }

    fn q(pairs: &[(&str, &str)]) -> Query {
        pairs.iter().map(|(k, v)| ((*k).to_string(), json!(v))).collect()
    }

    fn b(v: Value) -> Map<String, Value> {
        v.as_object().cloned().unwrap_or_default()
    }

    #[test]
    fn agent_writes_only_fix_branches_even_where_n8n_may_commit_to_main() {
        let cs = conns();
        let w = cs.iter().find(|c| c.name == "workloads").map(|c| c as &Connection);
        let Some(w) = w else { panic!("workloads") };
        let put = |branch: &str| b(json!({"message": "m", "content": "eA==", "branch": branch}));
        assert!(check(w, "PUT", "contents/demo/app/d.yaml", &Map::new(), Some(&put("main"))).is_none()); // n8n: 바로 커밋 허용
        assert!(check_agent(w, "PUT", "contents/demo/app/d.yaml", &Map::new(), Some(&put("main"))).is_some());
        assert!(check_agent(w, "PUT", "contents/demo/app/d.yaml", &Map::new(), Some(&put("fix/0123456789ab"))).is_none());
        assert!(check_agent(w, "PUT", "contents/aiops/agent/d.yaml", &Map::new(), Some(&put("fix/0123456789ab"))).is_some());
        let refs = |r: &str| b(json!({"ref": r, "sha": "0123456789abcdef0123456789abcdef01234567"}));
        assert!(check_agent(w, "POST", "git/refs", &Map::new(), Some(&refs("refs/heads/fix/0123456789ab-repro"))).is_none());
        assert!(check_agent(w, "POST", "git/refs", &Map::new(), Some(&refs("refs/heads/policy/x"))).is_some());
        assert!(check_agent(w, "DELETE", "git/refs/heads/fix/0123456789ab", &Map::new(), None).is_none());
        assert!(check_agent(w, "DELETE", "git/refs/heads/main", &Map::new(), None).is_some());
        let pr = |head: &str, base: &str| b(json!({"title": "t", "head": head, "base": base}));
        assert!(check_agent(w, "POST", "pulls", &Map::new(), Some(&pr("fix/0123456789ab", "main"))).is_none());
        assert!(check_agent(w, "POST", "pulls", &Map::new(), Some(&pr("main", "fix/0123456789ab"))).is_some());
    }

    #[test]
    fn agent_reads_ci_results_logs_compare_and_pr_state_only_for_its_branches() {
        let cs = conns();
        let Some(c) = cs.iter().find(|c| c.name == "democode") else { panic!("democode") };
        let none = Map::new();
        assert!(check_agent(c, "GET", "commits/fix/0123456789ab/check-runs", &q(&[("filter", "latest")]), None).is_none());
        assert!(check_agent(c, "GET", "commits/main/check-runs", &none, None).is_some());
        assert!(check_agent(c, "GET", "actions/jobs/123/logs", &none, None).is_none());
        assert!(check_agent(c, "GET", "actions/jobs/x/logs", &none, None).is_some());
        assert!(check_agent(c, "GET", "compare/main...fix/0123456789ab", &none, None).is_none());
        assert!(check_agent(c, "GET", "compare/main...other", &none, None).is_some());
        assert!(check_agent(c, "GET", "pulls/12", &none, None).is_none());
        assert!(check_agent(c, "GET", "contents/demo/app.py", &q(&[("ref", "fix/0123456789ab")]), None).is_none());
        assert!(check_agent(c, "GET", "contents/services/agent/app.py", &none, None).is_some());
        // 폴더 목록: 다루는 YAML 이 바로 아래에 올 수 있는 폴더만, 응답은 다루는 파일만
        let Some(w) = cs.iter().find(|c| c.name == "workloads") else { panic!("workloads") };
        assert!(check_agent(w, "GET", "contents/demo/app", &none, None).is_none());
        assert!(check_agent(w, "GET", "contents/aiops/agent", &none, None).is_some());
        assert!(check_agent(w, "GET", "contents/demo", &none, None).is_some());
        let listing = json!([
            {"type": "file", "name": "d.yaml", "path": "demo/app/d.yaml", "sha": "s1", "size": 10, "url": "u"},
            {"type": "file", "name": "README.md", "path": "demo/app/README.md", "sha": "s2", "size": 3},
            {"type": "dir", "name": "sub", "path": "demo/app/sub", "sha": "s3"}]);
        assert_eq!(
            w.dir_listing(&listing),
            Some(json!([{"type": "file", "name": "d.yaml", "path": "demo/app/d.yaml", "sha": "s1", "size": 10}]))
        );
        assert_eq!(w.dir_listing(&json!({"type": "file"})), None);
        assert_eq!(job_log("actions/jobs/77/logs"), Some(77));
        assert_eq!(permissions("GET", "commits/abc1234/check-runs"), json!({"checks": "read"}));
        assert_eq!(permissions("GET", "actions/jobs/1/logs"), json!({"actions": "read"}));
        assert_eq!(permissions("GET", "pulls/3"), json!({"pull_requests": "read"}));
    }

    #[test]
    fn connections_without_role_or_switched_off_are_closed_to_the_agent() {
        let cs = conns();
        let Some(m) = cs.iter().find(|c| c.name == "model") else { panic!("model") };
        assert!(check_agent(m, "GET", "contents/mlops/x.yaml", &Map::new(), None).is_some_and(|w| w.contains("role")));
        let off = json!({"x": {"repo": "o/r", "paths": ["a/*"], "role": "manifests", "enabled": false}});
        let Ok(off) = parse(&off) else { panic!("parse") };
        let Some(off) = off.first() else { panic!("one") };
        assert!(check_agent(off, "GET", "contents/a/b", &Map::new(), None).is_some_and(|w| w.contains("꺼져")));
        for bad in [
            json!({"x": {"repo": "o/r", "paths": ["a/*"], "role": "owner"}}),
            json!({"x": {"repo": "o/r", "paths": ["a/*"], "role": "code"}}), // checks 없음
            json!({"x": {"repo": "o/r", "paths": ["a/*"], "role": "manifests", "scope": "backend"}}),
            json!({"x": {"repo": "o/r", "paths": ["a/*"], "role": "manifests", "enabled": "yes"}}),
        ] {
            assert!(parse(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn rules_must_require_pr_and_the_judge_checks_for_code() {
        let cs = conns();
        let Some(code) = cs.iter().find(|c| c.name == "democode") else { panic!("democode") };
        let Some(w) = cs.iter().find(|c| c.name == "workloads") else { panic!("workloads") };
        assert!(rule_problem(w, &json!([])).is_none()); // main 에 바로 커밋하는 설정 저장소는 규칙을 요구하지 않는다
        assert!(rule_problem(code, &json!([{"type": "deletion"}])).is_some_and(|w| w.contains("PR 필수")));
        let pr_only = json!([{"type": "pull_request", "parameters": {}}]);
        assert!(rule_problem(code, &pr_only).is_some_and(|w| w.contains("test")));
        let full = json!([{"type": "pull_request"}, {"type": "required_status_checks",
                           "parameters": {"required_status_checks": [{"context": "test"}]}}]);
        assert!(rule_problem(code, &full).is_none());
    }
}
