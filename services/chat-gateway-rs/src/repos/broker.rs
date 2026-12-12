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

use super::check::{Connection, permissions};
use crate::slack::api::without_url;

/// GitHub 이 준 응답 (코드, 본문).
pub type Reply = (u16, Value);

/// GitHub 에 닿지 못했다 (연결·시간 초과).
pub struct Unreachable(pub String);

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
        let broker = Self {
            connections,
            app,
            api: api.to_string(),
            http,
            installs: Mutex::new(HashMap::new()),
            tokens: Mutex::new(HashMap::new()),
        };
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
        key.sign(&RSA_PKCS1_SHA256, &SystemRandom::new(), signing.as_bytes(), &mut sig).map_err(|_| "JWT 서명에 실패했습니다".to_string())?;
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
        let token = if status == 201 { r.json::<Value>().await.ok().and_then(|v| v.get("token").and_then(Value::as_str).map(str::to_string)) } else { None };
        let Some(token) = token else {
            if let Ok(mut i) = self.installs.lock() {
                i.remove(&conn.repo);
            }
            return Ok(Err(format!(
                "저장소 {} 의 토큰을 받지 못했습니다 (GitHub {status}). 앱 권한(Contents, Pull requests)을 확인하세요",
                conn.repo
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
