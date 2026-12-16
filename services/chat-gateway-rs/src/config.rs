//! 환경 변수 설정. 토큰은 전부 Secret → env 로만 들어온다. 이름은 Python 판(pydantic-settings)과 같다.

use std::env;
use std::time::Duration;

pub struct Config {
    /// Slack 앱 (Vault secret/kube-chatops/slack). xapp 은 Socket Mode 연결, xoxb 는 메시지 전송
    pub slack_app_token: String,
    pub slack_bot_token: String,
    /// gateway → n8n: 받은 이벤트를 넘기는 내부 webhook 과 그 Bearer 토큰
    pub n8n_webhook_url: String,
    pub n8n_webhook_token: String,
    /// n8n → gateway: /slack/post, /repos, /audit 호출에 쓰는 Bearer 토큰
    pub api_token: String,
    /// agent(수정안 루프) → gateway: /repos 만. 범위는 n8n 과 다르다 (fix/ 브랜치만, 기본 브랜치에 쓰지 못함). 없으면 agent 호출을 받지 않는다
    pub agent_repo_token: Option<String>,
    /// 알림처럼 채널이 정해지지 않은 메시지를 보낼 기본 채널 (채널 ID)
    pub alert_channel: String,
    /// KubeScope 채널로 함께 보내기와 질문 가져오기. 토큰이 비면 끈다.
    pub kubescope_hook_url: String,
    pub kubescope_hook_token: String,
    pub kubescope_questions_url: String,
    /// Slack 계정 ↔ KubeScope 사용자 연결 링크, 질문마다 묻는 사람의 위임 (채널에 묶이지 않은 받는 토큰으로)
    pub kubescope_chat_links_url: String,
    pub kubescope_delegations_url: String,
    /// 수정안을 KubeScope 수정안 화면으로 (n8n WF-07 이 진행 이벤트마다 /kubescope/fixes 로 보낸다)
    pub kubescope_fixes_url: String,
    /// 저장소 연결: 비밀 없는 JSON 파일 + GitHub App. 파일이 없으면 저장소 기능은 꺼진다.
    pub repo_connections_file: String,
    pub github_app_id: String,
    pub github_app_private_key: String,
    pub github_api_url: String,
    /// 플랫폼 알림 (Alertmanager webhook → /alerts/platform). 채널이 비면 alert_channel.
    /// 토큰이 있으면 Bearer 로 확인한다. 없으면 네트워크 정책(Alertmanager 파드만 들어옴)에만 기댄다.
    pub platform_alert_channel: String,
    pub alertmanager_token: Option<String>,
    pub grafana_url: String,
    pub kubescope_url: String,
    pub metrics_port: u16,
    pub forward_timeout: Duration,
    /// n8n 이 재시작하는 동안(Recreate, 1~2분) 연결이 안 되면 이 시간까지 간격을 늘려 가며 다시 넘긴다
    pub forward_retry_seconds: f64,
    pub slack_api_url: String,
}

fn get(name: &str) -> Option<String> {
    env::var(name).ok()
}

fn or(name: &str, default: &str) -> String {
    get(name).unwrap_or_else(|| default.to_string())
}

fn required(name: &str, min_len: usize) -> Result<String, String> {
    match get(name) {
        Some(v) if v.chars().count() >= min_len => Ok(v),
        Some(_) => Err(format!("{name} 는 {min_len}자 이상이어야 합니다")),
        None => Err(format!("{name} 이 없습니다")),
    }
}

fn number<T: std::str::FromStr>(name: &str, default: T) -> Result<T, String> {
    match get(name) {
        Some(v) => v.trim().parse().map_err(|_| format!("{name} 를 숫자로 읽지 못했습니다")),
        None => Ok(default),
    }
}

impl Config {
    pub fn from_env() -> Result<Self, String> {
        let timeout: f64 = number("FORWARD_TIMEOUT_SECONDS", 5.0)?;
        Ok(Self {
            slack_app_token: required("SLACK_APP_TOKEN", 1)?,
            slack_bot_token: required("SLACK_BOT_TOKEN", 1)?,
            n8n_webhook_url: or("N8N_WEBHOOK_URL", "http://n8n.aiops.svc:5678/webhook/chat"),
            n8n_webhook_token: required("N8N_WEBHOOK_TOKEN", 32)?,
            api_token: required("API_TOKEN", 32)?,
            agent_repo_token: match get("AGENT_REPO_TOKEN").filter(|t| !t.is_empty()) {
                Some(t) if t.chars().count() < 32 => return Err("AGENT_REPO_TOKEN 는 32자 이상이어야 합니다".into()),
                t => t,
            },
            alert_channel: or("ALERT_CHANNEL", ""),
            kubescope_hook_url: or("KUBESCOPE_HOOK_URL", "http://backend.kubescope.svc:8080/hooks/messages"),
            kubescope_hook_token: or("KUBESCOPE_HOOK_TOKEN", ""),
            kubescope_questions_url: or("KUBESCOPE_QUESTIONS_URL", "http://backend.kubescope.svc:8080/hooks/questions"),
            kubescope_chat_links_url: or("KUBESCOPE_CHAT_LINKS_URL", "http://backend.kubescope.svc:8080/hooks/chat-links"),
            kubescope_delegations_url: or("KUBESCOPE_DELEGATIONS_URL", "http://backend.kubescope.svc:8080/hooks/delegations"),
            kubescope_fixes_url: or("KUBESCOPE_FIXES_URL", "http://backend.kubescope.svc:8080/hooks/fixes"),
            repo_connections_file: or("REPO_CONNECTIONS_FILE", "/config/repos.json"),
            github_app_id: or("GITHUB_APP_ID", ""),
            github_app_private_key: or("GITHUB_APP_PRIVATE_KEY", ""),
            github_api_url: or("GITHUB_API_URL", "https://api.github.com").trim_end_matches('/').to_string(),
            platform_alert_channel: or("PLATFORM_ALERT_CHANNEL", ""),
            alertmanager_token: get("ALERTMANAGER_TOKEN"),
            grafana_url: or("GRAFANA_URL", ""),
            kubescope_url: or("KUBESCOPE_URL", ""),
            metrics_port: number("METRICS_PORT", 9090)?,
            forward_timeout: Duration::try_from_secs_f64(timeout)
                .map_err(|_| "FORWARD_TIMEOUT_SECONDS 가 올바르지 않습니다".to_string())?,
            forward_retry_seconds: number("FORWARD_RETRY_SECONDS", 90.0)?,
            slack_api_url: or("SLACK_API_URL", "https://slack.com/api").trim_end_matches('/').to_string(),
        })
    }

    pub fn hook_ready(&self) -> bool {
        !self.kubescope_hook_token.is_empty()
    }
}
