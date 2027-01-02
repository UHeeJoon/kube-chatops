//! 집행: 허용된 호출을 GitHub 에 보내고 응답 코드와 본문을 그대로 돌려준다.
//!
//! 인증은 GitHub App 하나뿐이다 (설치한 저장소에만, 요청마다 1시간짜리 토큰을 그 저장소 하나와 필요한 권한으로 좁혀 받는다).
//! 예전의 토큰 하나(PAT) 방식은 없앴다. JWT(RS256)는 ring 으로 직접 서명한다.

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use base64::Engine;
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use reqwest::Method;
use reqwest::header::{ACCEPT, AUTHORIZATION, HeaderMap, HeaderValue, USER_AGENT};
use ring::rand::SystemRandom;
use ring::signature::{RSA_PKCS1_SHA256, RsaKeyPair};
use serde_json::{Map, Value, json};

use super::check::{Connection, permissions, rule_problem};
use crate::slack::api::without_url;

/// GitHub 이 준 응답 (코드, 본문).
pub type Reply = (u16, Value);

/// GitHub 에 닿지 못했다 (연결·시간 초과).
pub struct Unreachable(pub String);

/// agent 가 연결을 쓸 수 없는 이유. retry 는 지금 확인하지 못했을 뿐이라 곧 풀릴 수 있는 것 (규칙·권한 문제가 아님).
#[derive(Clone, Debug, PartialEq)]
pub struct Block {
    pub reason: String,
    pub retry: bool,
}

impl Block {
    pub fn fixed(reason: impl Into<String>) -> Self {
        Self { reason: reason.into(), retry: false }
    }
    pub fn retry(reason: impl Into<String>) -> Self {
        Self { reason: reason.into(), retry: true }
    }
}

/// 막힌 연결이 있으면 다음 확인까지 기다릴 초. 닿지 못한 것은 1분마다, 규칙·권한 문제는 1분에서 1시간까지 늘려 가며.
pub fn next_check(blocks: &[Block], last: u64) -> u64 {
    if blocks.iter().any(|b| b.retry) {
        60
    } else if blocks.is_empty() {
        3600
    } else {
        (last * 2).clamp(60, 3600)
    }
}

pub struct Broker {
    pub connections: Vec<Connection>,
    app: Option<(String, RsaKeyPair)>,
    api: String,
    http: reqwest::Client,
    installs: Mutex<HashMap<String, u64>>,
    tokens: Mutex<HashMap<(String, String), (String, Instant)>>,
}

/// PEM(PKCS#1 "RSA PRIVATE KEY" 또는 PKCS#8 "PRIVATE KEY") → 서명 키.
fn key_pair(pem: &str) -> Result<RsaKeyPair, String> {
    let body: String = pem.lines().map(str::trim).filter(|l| !l.is_empty() && !l.starts_with("-----")).collect();
    let der = STANDARD.decode(body.as_bytes()).map_err(|_| "GITHUB_APP_PRIVATE_KEY 를 PEM 으로 읽지 못했습니다".to_string())?;
    if pem.contains("BEGIN RSA PRIVATE KEY") {
        RsaKeyPair::from_der(&der).map_err(|e| format!("GITHUB_APP_PRIVATE_KEY: {e}"))
    } else {
        RsaKeyPair::from_pkcs8(&der).map_err(|e| format!("GITHUB_APP_PRIVATE_KEY: {e}"))
    }
}

fn headers(token: &str) -> HeaderMap {
    let mut h = HeaderMap::new();
    h.insert(ACCEPT, HeaderValue::from_static("application/vnd.github+json"));
    h.insert("X-GitHub-Api-Version", HeaderValue::from_static("2022-11-28"));
    h.insert(USER_AGENT, HeaderValue::from_static("kube-chatops-gateway"));
    if let Ok(v) = HeaderValue::from_str(&format!("Bearer {token}")) {
        h.insert(AUTHORIZATION, v);
    }
    h
}

impl Broker {
    /// app_id·key 가 비거나 키를 읽지 못하면 인증 없음 (호출은 503). 키 오류는 함께 돌려준다 (로그에 남긴다).
    pub fn new(connections: Vec<Connection>, app_id: &str, key: &str, api: &str, http: reqwest::Client) -> (Self, Option<String>) {
        let (app, err) = if app_id.is_empty() || key.is_empty() {
            (None, None)
        } else {
            match key_pair(key) {
                Ok(k) => (Some((app_id.to_string(), k)), None),
                Err(e) => (None, Some(e)),
            }
        };
        let broker =
            Self { connections, app, api: api.to_string(), http, installs: Mutex::new(HashMap::new()), tokens: Mutex::new(HashMap::new()) };
        (broker, err)
    }

    pub fn mode(&self) -> &'static str {
        if self.app.is_some() { "app" } else { "none" }
    }

    pub fn get(&self, name: &str) -> Option<&Connection> {
        self.connections.iter().find(|c| c.name == name)
    }

    fn jwt(&self) -> Result<String, String> {
        let (app_id, key) = self.app.as_ref().ok_or("GitHub App 이 설정되지 않았습니다")?;
        let now = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
        let header = URL_SAFE_NO_PAD.encode(br#"{"alg":"RS256","typ":"JWT"}"#);
        let claims = URL_SAFE_NO_PAD.encode(json!({"iat": now.saturating_sub(30), "exp": now + 540, "iss": app_id}).to_string());
        let signing = format!("{header}.{claims}");
        let mut sig = vec![0u8; key.public().modulus_len()];
        key.sign(&RSA_PKCS1_SHA256, &SystemRandom::new(), signing.as_bytes(), &mut sig)
            .map_err(|_| "JWT 서명에 실패했습니다".to_string())?;
        Ok(format!("{signing}.{}", URL_SAFE_NO_PAD.encode(sig)))
    }

    /// 이 저장소 하나와 이 권한만 담은 설치 토큰. 만료 5분 전까지는 다시 쓴다.
    async fn app_token(&self, conn: &Connection, perms: &Value) -> Result<Result<String, String>, Unreachable> {
        let key = (conn.repo.clone(), crate::py::dumps(perms, true, true));
        if let Some((token, until)) = self.tokens.lock().ok().and_then(|t| t.get(&key).cloned())
            && until.saturating_duration_since(Instant::now()) > Duration::from_secs(300)
        {
            return Ok(Ok(token));
        }
        let jwt = match self.jwt() {
            Ok(j) => j,
            Err(e) => return Ok(Err(e)),
        };
        let install = self.installs.lock().ok().and_then(|i| i.get(&conn.repo).copied());
        let install = match install {
            Some(id) => id,
            None => {
                let r = self
                    .http
                    .get(format!("{}/repos/{}/installation", self.api, conn.repo))
                    .headers(headers(&jwt))
                    .timeout(Duration::from_secs(20))
                    .send()
                    .await
                    .map_err(|e| Unreachable(without_url(&e)))?;
                let status = r.status().as_u16();
                let id = if status == 200 { r.json::<Value>().await.ok().and_then(|v| v.get("id").and_then(Value::as_u64)) } else { None };
                let Some(id) = id else {
                    return Ok(Err(format!("GitHub App 이 저장소 {} 에 설치되어 있지 않습니다 (GitHub {status})", conn.repo)));
                };
                if let Ok(mut i) = self.installs.lock() {
                    i.insert(conn.repo.clone(), id);
                }
                id
            }
        };
        let name = conn.repo.split_once('/').map_or(conn.repo.as_str(), |(_, n)| n);
        let r = self
            .http
            .post(format!("{}/app/installations/{install}/access_tokens", self.api))
            .headers(headers(&jwt))
            .timeout(Duration::from_secs(20))
            .json(&json!({"repositories": [name], "permissions": perms}))
            .send()
            .await
            .map_err(|e| Unreachable(without_url(&e)))?;
        let status = r.status().as_u16();
        let token = if status == 201 {
            r.json::<Value>().await.ok().and_then(|v| v.get("token").and_then(Value::as_str).map(str::to_string))
        } else {
            None
        };
        let Some(token) = token else {
            if let Ok(mut i) = self.installs.lock() {
                i.remove(&conn.repo);
            }
            return Ok(Err(format!(
                "저장소 {} 의 토큰({}) 을 받지 못했습니다 (GitHub {status}). 앱 권한을 확인하세요",
                conn.repo,
                crate::py::dumps(perms, true, true)
            )));
        };
        if let Ok(mut t) = self.tokens.lock() {
            t.insert(key, (token.clone(), Instant::now() + Duration::from_secs(3300)));
        }
        Ok(Ok(token))
    }

    pub async fn call(
        &self,
        conn: &Connection,
        method: &str,
        rest: &str,
        query: &Map<String, Value>,
        body: Option<&Map<String, Value>>,
    ) -> Result<Reply, Unreachable> {
        if self.app.is_none() {
            return Ok((503, json!({"message": "GitHub 인증이 설정되지 않았습니다 (GitHub App)"})));
        }
        let token = match self.app_token(conn, &permissions(method, rest)).await? {
            Ok(t) => t,
            Err(e) => return Ok((502, json!({"message": e}))),
        };
        let m = Method::from_bytes(method.as_bytes()).unwrap_or(Method::GET);
        let pairs: Vec<(String, String)> = query.iter().map(|(k, v)| (k.clone(), crate::py::pystr(v))).collect();
        let mut req = self
            .http
            .request(m, format!("{}/repos/{}/{rest}", self.api, conn.repo))
            .headers(headers(&token))
            .query(&pairs)
            .timeout(Duration::from_secs(20));
        if method != "GET"
            && let Some(b) = body
        {
            req = req.json(b);
        }
        let r = req.send().await.map_err(|e| Unreachable(without_url(&e)))?;
        let status = r.status().as_u16();
        let bytes = r.bytes().await.map_err(|e| Unreachable(without_url(&e)))?;
        let text = String::from_utf8_lossy(&bytes);
        let data = if text.trim().is_empty() {
            Value::Null
        } else {
            serde_json::from_slice(&bytes).unwrap_or_else(|_| json!({"message": crate::py::take(&text, 300)}))
        };
        Ok((status, data))
    }

    /// CI job 로그의 끝부분 (agent 가 실패 이유를 모델에 돌려줄 때). GitHub 은 서명된 주소로 넘겨주므로(302) 그 주소를
    /// 토큰 없이 한 번 더 받는다. 주소는 https 이고 GitHub 이 로그를 두는 곳일 때만 따라간다. 받는 양은 max_download 까지,
    /// 돌려주는 것은 끝 tail 바이트.
    pub async fn log_tail(&self, conn: &Connection, job_id: u64, tail: usize) -> Result<Reply, Unreachable> {
        const MAX_DOWNLOAD: usize = 16 * 1024 * 1024;
        if self.app.is_none() {
            return Ok((503, json!({"message": "GitHub 인증이 설정되지 않았습니다 (GitHub App)"})));
        }
        let rest = format!("actions/jobs/{job_id}/logs");
        let token = match self.app_token(conn, &permissions("GET", &rest)).await? {
            Ok(t) => t,
            Err(e) => return Ok((502, json!({"message": e}))),
        };
        let r = self
            .http
            .get(format!("{}/repos/{}/{rest}", self.api, conn.repo))
            .headers(headers(&token))
            .timeout(Duration::from_secs(20))
            .send()
            .await
            .map_err(|e| Unreachable(without_url(&e)))?;
        let status = r.status().as_u16();
        if status != 302 {
            return Ok((status, json!({"message": format!("GitHub 이 로그 주소를 주지 않았습니다 ({status})")})));
        }
        let Some(location) = r.headers().get(reqwest::header::LOCATION).and_then(|v| v.to_str().ok()).map(str::to_string) else {
            return Ok((502, json!({"message": "로그 주소가 비어 있습니다"})));
        };
        if !log_host_ok(&location) {
            return Ok((502, json!({"message": "로그 주소가 GitHub 의 저장소가 아닙니다"})));
        }
        let mut r = self.http.get(&location).timeout(Duration::from_secs(60)).send().await.map_err(|e| Unreachable(without_url(&e)))?;
        if !r.status().is_success() {
            return Ok((502, json!({"message": format!("로그를 받지 못했습니다 ({})", r.status().as_u16())})));
        }
        let mut buf: Vec<u8> = Vec::new();
        let mut total = 0usize;
        while let Some(chunk) = r.chunk().await.map_err(|e| Unreachable(without_url(&e)))? {
            total += chunk.len();
            buf.extend_from_slice(&chunk);
            if buf.len() > tail * 2 {
                buf.drain(..buf.len() - tail);
            }
            if total > MAX_DOWNLOAD {
                break;
            }
        }
        let cut = buf.len().saturating_sub(tail);
        let text = String::from_utf8_lossy(buf.get(cut..).unwrap_or_default()).into_owned();
        Ok((200, json!({"job_id": job_id, "tail": text, "truncated": total > tail, "bytes": total})))
    }

    /// agent 가 이 연결을 써도 되는 상태인가: 기본 브랜치 규칙과 앱 권한(Checks·Actions 읽기). 되면 None, 아니면 이유.
    pub async fn agent_problem(&self, conn: &Connection) -> Option<Block> {
        if self.app.is_none() {
            return Some(Block::fixed("GitHub App 이 설정되지 않았습니다"));
        }
        match self.call(conn, "GET", &format!("rules/branches/{}", conn.branch), &Map::new(), None).await {
            Ok((200, rules)) => {
                if let Some(why) = rule_problem(conn, &rules) {
                    return Some(Block::fixed(why));
                }
            }
            Ok((status, _)) => {
                let reason = format!("{} 의 브랜치 규칙을 읽지 못했습니다 (GitHub {status})", conn.repo);
                return Some(Block { reason, retry: status >= 500 || status == 429 });
            }
            Err(e) => return Some(Block::retry(format!("GitHub 에 닿지 못했습니다: {}", e.0))),
        }
        match self.app_token(conn, &json!({"checks": "read", "actions": "read"})).await {
            Ok(Ok(_)) => None,
            Ok(Err(_)) => Some(Block::fixed(format!("앱이 {} 의 CI 결과를 읽을 권한(Checks·Actions 읽기)이 없습니다", conn.repo))),
            Err(e) => Some(Block::retry(format!("GitHub 에 닿지 못했습니다: {}", e.0))),
        }
    }

    /// 뜰 때 한 번: 연결마다 기본 브랜치를 읽어 본다 (읽기만). 결과는 로그와 /repos 에 보인다. 닿지 않으면 0.
    pub async fn probe(&self) -> HashMap<String, u16> {
        let mut out = HashMap::new();
        for conn in &self.connections {
            let code = match self.call(conn, "GET", &format!("git/ref/heads/{}", conn.branch), &Map::new(), None).await {
                Ok((status, _)) => status,
                Err(_) => 0,
            };
            out.insert(conn.name.clone(), code);
        }
        out
    }
}

/// job 로그를 받으러 따라가도 되는 주소: https 이고 GitHub 이 로그를 두는 곳.
fn log_host_ok(url: &str) -> bool {
    let Some(rest) = url.strip_prefix("https://") else { return false };
    let host = rest.split(['/', '?', '#']).next().unwrap_or_default();
    if host.contains('@') || host.contains(':') {
        return false;
    }
    [".actions.githubusercontent.com", ".blob.core.windows.net", ".githubusercontent.com"].iter().any(|s| host.ends_with(s))
}

#[cfg(test)]
mod tests {
    use super::{Block, log_host_ok, next_check};

    #[test]
    fn a_blocked_connection_is_checked_again_soon() {
        assert_eq!(next_check(&[], 60), 3600);
        assert_eq!(next_check(&[Block::retry("닿지 못함"), Block::fixed("권한")], 3600), 60);
        let fixed = [Block::fixed("권한")];
        assert_eq!(next_check(&fixed, 0), 60);
        assert_eq!(next_check(&fixed, 60), 120);
        assert_eq!(next_check(&fixed, 1920), 3600);
        assert_eq!(next_check(&fixed, 3600), 3600);
    }

    #[test]
    fn job_logs_are_fetched_only_from_github_storage() {
        assert!(log_host_ok("https://productionresultssa1.blob.core.windows.net/actions-results/x?sig=y"));
        assert!(log_host_ok("https://pipelines.actions.githubusercontent.com/a/b"));
        assert!(!log_host_ok("http://pipelines.actions.githubusercontent.com/a"));
        assert!(!log_host_ok("https://evil.example/x.blob.core.windows.net"));
        assert!(!log_host_ok("https://user@x.blob.core.windows.net/a"));
        assert!(!log_host_ok("https://x.blob.core.windows.net:8443/a"));
        assert!(!log_host_ok("https://blob.core.windows.net.evil.example/a"));
    }
}
