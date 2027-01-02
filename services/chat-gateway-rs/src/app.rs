//! 프로세스 하나의 상태와 KubeScope 쪽 보내기.
//!
//! 중복 처리 기억(최근 이벤트 500개)과 알림 글 위치는 프로세스 메모리에 있다. 그래서 레플리카는 1 이다
//! (Socket Mode 는 연결이 여럿이면 이벤트를 그중 하나에만 준다).

use std::collections::HashMap;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex, RwLock};

use indexmap::{IndexMap, IndexSet};
use reqwest::header::AUTHORIZATION;
use serde_json::{Value, json};

use crate::config::Config;
use crate::kubescope;
use crate::log;
use crate::metrics::Metrics;
use crate::repos::broker::{Block, Broker};
use crate::slack::api::{Slack, without_url};

/// 알림 묶음의 Slack 글 위치. fired 는 마지막으로 본 울리는 알림들(지문)로, 바뀌면 스레드에 한 줄을 남긴다.
#[derive(Clone)]
pub struct AlertPost {
    pub channel: String,
    pub ts: String,
    pub fired: Option<String>,
}

pub struct App {
    pub cfg: Config,
    pub http: reqwest::Client,
    pub slack: Slack,
    pub metrics: Metrics,
    pub socket_up: AtomicBool,
    seen: Mutex<IndexSet<String>>,
    /// KubeScope 사용자 ID → 이름. 버튼을 누른 사람을 n8n 이 <@kubescope:ID> 로 쓰면 Slack 에는 이름으로 바꿔 보인다.
    ks_names: Mutex<HashMap<String, String>>,
    pub alert_posts: Mutex<IndexMap<String, AlertPost>>,
    pub repos: RwLock<Option<Arc<Broker>>>,
    pub repo_probe: RwLock<HashMap<String, u16>>,
    /// 연결마다 agent 가 쓸 수 없는 이유 (기본 브랜치 규칙, 앱 권한). 없으면 쓸 수 있다. 뜰 때와 1시간마다, 막혀 있으면 더 자주 본다
    pub repo_agent: RwLock<HashMap<String, Option<Block>>>,
}

const SEEN_MAX: usize = 500;
pub const ALERT_POSTS_MAX: usize = 500;

impl App {
    pub fn new(cfg: Config, http: reqwest::Client, metrics: Metrics) -> Self {
        let slack = Slack::new(http.clone(), &cfg.slack_api_url, &cfg.slack_bot_token, &cfg.slack_app_token);
        Self {
            cfg,
            http,
            slack,
            metrics,
            socket_up: AtomicBool::new(false),
            seen: Mutex::new(IndexSet::new()),
            ks_names: Mutex::new(HashMap::new()),
            alert_posts: Mutex::new(IndexMap::new()),
            repos: RwLock::new(None),
            repo_probe: RwLock::new(HashMap::new()),
            repo_agent: RwLock::new(HashMap::new()),
        }
    }

    /// Slack 은 ack 가 늦으면 같은 이벤트를 다시 보낸다. 최근 이벤트 키를 기억해 두 번 처리하지 않는다.
    pub fn first_time(&self, key: &str) -> bool {
        let Ok(mut seen) = self.seen.lock() else { return true };
        if !seen.insert(key.to_string()) {
            return false;
        }
        while seen.len() > SEEN_MAX {
            seen.shift_remove_index(0);
        }
        true
    }

    pub fn remember_name(&self, user: &str, name: &str) {
        if let Ok(mut names) = self.ks_names.lock() {
            if names.len() > 1000 {
                names.clear();
            }
            names.insert(user.to_string(), name.to_string());
        }
    }

    pub fn name_of(&self, user: &str) -> String {
        self.ks_names.lock().ok().and_then(|n| n.get(user).cloned()).unwrap_or_else(|| "KubeScope 사용자".into())
    }

    /// <@kubescope:ID> 를 이름으로 바꾼다 (글과 블록 안의 글).
    pub fn named(&self, text: &str, blocks: Option<Vec<Value>>) -> (String, Option<Vec<Value>>) {
        let Ok(names) = self.ks_names.lock() else { return (text.to_string(), blocks) };
        if names.is_empty() {
            return (text.to_string(), blocks);
        }
        let blocks = blocks.map(|bs| bs.iter().map(|b| kubescope::rename(b, &names)).collect());
        (kubescope::names(text, &names), blocks)
    }

    async fn hook_post(&self, body: &Value) -> Result<(), String> {
        if !self.cfg.hook_ready() {
            return Err("KUBESCOPE_HOOK_TOKEN 이 없습니다".into());
        }
        let resp = self
            .http
            .post(&self.cfg.kubescope_hook_url)
            .header(AUTHORIZATION, format!("Bearer {}", self.cfg.kubescope_hook_token))
            .timeout(self.cfg.forward_timeout)
            .json(body)
            .send()
            .await
            .map_err(|e| without_url(&e))?;
        if resp.status().as_u16() >= 300 {
            return Err(format!("KubeScope 응답 {}", resp.status().as_u16()));
        }
        Ok(())
    }

    /// KubeScope 받는 토큰으로 부르고 JSON 답을 받는다 (계정 연결, 위임).
    pub async fn hook_call(&self, url: &str, body: &Value) -> Result<Value, String> {
        if !self.cfg.hook_ready() || url.is_empty() {
            return Err("KUBESCOPE_HOOK_TOKEN 이 없습니다".into());
        }
        let resp = self
            .http
            .post(url)
            .header(AUTHORIZATION, format!("Bearer {}", self.cfg.kubescope_hook_token))
            .timeout(self.cfg.forward_timeout)
            .json(body)
            .send()
            .await
            .map_err(|e| without_url(&e))?;
        let status = resp.status().as_u16();
        if status >= 300 {
            return Err(format!("KubeScope 응답 {status}"));
        }
        resp.json::<Value>().await.map_err(|e| without_url(&e))
    }

    /// Slack 질문 하나에 쓸 묻는 사람의 권한. KubeScope 에 계정을 연결한 사람만 {token, scope} 가 있다.
    /// 연결이 없거나 KubeScope 를 못 부르면 None: 에이전트는 봇 권한(BOT_NAMESPACES)으로 조회한다 (넓어지는 쪽으로 실패하지 않는다).
    /// 연결은 있는데 KubeScope 가 범위를 정하지 못했으면 빈 범위를 그대로 넘긴다 (아무것도 조회하지 않음).
    pub async fn chat_delegation(&self, team: &str, user: &str, question: &str) -> Option<Value> {
        if team.is_empty() || user.is_empty() || question.is_empty() || !self.cfg.hook_ready() {
            return None;
        }
        let body = json!({"provider": "slack", "team": team, "user": user, "question": crate::py::take(question, 200)});
        match self.hook_call(&self.cfg.kubescope_delegations_url, &body).await {
            Ok(v) if v.get("linked") == Some(&Value::Bool(true)) => Some(json!({
                "token": v.get("token").filter(|t| t.is_string()).cloned().unwrap_or(Value::Null),
                "scope": v.get("scope").filter(|s| s.is_object()).cloned().unwrap_or(json!({})),
            })),
            Ok(_) => None,
            Err(e) => {
                log::warn("kubescope delegation failed", json!({"error": e}));
                None
            }
        }
    }

    /// KubeScope 질문의 스레드에 답을 넣는다 (같은 key 면 고친다).
    pub async fn kubescope_answer(
        &self,
        reply_to: u64,
        key: &str,
        text: &str,
        blocks: Option<&[Value]>,
        run: Option<Value>,
    ) -> Result<(), String> {
        // run(실행 내역)은 KubeScope c694248 부터 받는다. 그 전 KubeScope 는 모르는 필드라 답 전체를 거절한다 (배포 순서: KubeScope 먼저).
        self.hook_post(&kubescope::answer(reply_to, key, text, blocks, run)).await
    }

    /// KubeScope 채널로 함께 보낸다. 실패해도 Slack 쪽은 그대로 두고 지표와 로그만 남긴다.
    /// 원래 Slack 글(channel, ts)을 key 로 함께 보내 버튼을 누를 수 있게 하고, 카드가 바뀌면 같은 글을 고친다.
    pub async fn mirror(&self, raw: Option<Value>, text: String, blocks: Option<Vec<Value>>, thread: String, channel: String, ts: String) {
        let Some(raw) = raw.filter(|r| !r.is_null()) else { return };
        if !self.cfg.hook_ready() {
            return;
        }
        let mut meta = match kubescope::Meta::parse(&raw) {
            Ok(m) => m,
            Err(e) => {
                Metrics::inc(&self.metrics.mirrors, &["invalid"]);
                log::warn("kubescope meta invalid", json!({"error": crate::py::take(&e, 300)}));
                return;
            }
        };
        if meta.thread.is_empty() {
            meta.thread = thread.clone();
        }
        let origin = (!channel.is_empty() && !ts.is_empty()).then(|| kubescope::origin(&channel, &ts, &thread, &text, blocks.as_deref()));
        match self.hook_post(&kubescope::payload(&meta, &text, blocks.as_deref(), &ts, origin.as_ref())).await {
            Ok(()) => Metrics::inc(&self.metrics.mirrors, &["ok"]),
            Err(e) => {
                Metrics::inc(&self.metrics.mirrors, &["error"]);
                log::warn("kubescope mirror failed", json!({"error": e}));
            }
        }
    }

    /// kubescope 정보 없이 Slack 스레드에 단 글: KubeScope 에 스레드의 첫 글이 있으면 그 아래 답글로 넣는다 (없으면 KubeScope 가 버린다).
    pub async fn mirror_reply(&self, channel: String, parent: String, ts: String, text: String, blocks: Option<Vec<Value>>) {
        if !self.cfg.hook_ready() || ts.is_empty() {
            return;
        }
        let origin = kubescope::origin(&channel, &ts, &parent, &text, blocks.as_deref());
        match self.hook_post(&kubescope::reply(&parent, &ts, &text, blocks.as_deref(), origin)).await {
            Ok(()) => Metrics::inc(&self.metrics.mirrors, &["reply_ok"]),
            Err(e) => {
                Metrics::inc(&self.metrics.mirrors, &["reply_error"]);
                log::warn("kubescope reply failed", json!({"error": e}));
            }
        }
    }

    /// kubescope 정보 없이 고친 Slack 카드(버튼을 누른 뒤 등): KubeScope 에 같은 글이 있으면 고친다 (없으면 아무 일도 없다).
    pub async fn mirror_update(&self, channel: String, ts: String, text: String, blocks: Option<Vec<Value>>) {
        if !self.cfg.hook_ready() {
            return;
        }
        // 스레드는 처음 보낼 때 정해졌으므로 여기서는 모른다. origin 의 thread 는 KubeScope 가 가진 값을 지키도록 비워 둔다.
        let origin = kubescope::origin(&channel, &ts, "", &text, blocks.as_deref());
        match self.hook_post(&kubescope::update(&ts, &text, blocks.as_deref(), origin)).await {
            Ok(()) => Metrics::inc(&self.metrics.mirrors, &["update_ok"]),
            Err(e) => {
                Metrics::inc(&self.metrics.mirrors, &["update_error"]);
                log::warn("kubescope update failed", json!({"error": e}));
            }
        }
    }

    pub fn broker(&self) -> Option<Arc<Broker>> {
        self.repos.read().ok().and_then(|r| r.clone())
    }
}
