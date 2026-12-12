//! 지표. 이름과 라벨은 Python 판과 같다 (대시보드·알림 AiopsSlackForwardFailing 이 그대로 읽는다).
//! 더한 것: gateway_auth_failures_total{route} (토큰이 틀린 호출), gateway_repo_agent_enabled{connection}.

use prometheus::{Encoder, IntCounter, IntCounterVec, IntGaugeVec, Opts, Registry, TextEncoder};

pub struct Metrics {
    pub registry: Registry,
    pub events: IntCounterVec,
    pub forward_failures: IntCounter,
    pub posts: IntCounterVec,
    pub audits: IntCounterVec,
    pub mirrors: IntCounterVec,
    pub questions: IntCounterVec,
    pub actions: IntCounterVec,
    pub repo_calls: IntCounterVec,
    pub platform: IntCounterVec,
    pub answers: IntCounterVec,
    pub auth_failures: IntCounterVec,
    pub repo_agent: IntGaugeVec,
}

fn vec(registry: &Registry, name: &str, help: &str, labels: &[&str]) -> prometheus::Result<IntCounterVec> {
    let c = IntCounterVec::new(Opts::new(name, help), labels)?;
    registry.register(Box::new(c.clone()))?;
    Ok(c)
}

impl Metrics {
    pub fn new() -> prometheus::Result<Self> {
        let registry = Registry::new();
        let forward_failures = IntCounter::new("gateway_forward_failures_total", "n8n 전달 실패")?;
        registry.register(Box::new(forward_failures.clone()))?;
        Ok(Self {
            events: vec(&registry, "gateway_slack_events_total", "Slack 에서 받은 이벤트", &["type"])?,
            forward_failures,
            posts: vec(&registry, "gateway_slack_posts_total", "Slack 에 쓴 메시지", &["method", "status"])?,
            audits: vec(&registry, "gateway_audit_events_total", "감사 로그 수", &["flow", "result"])?,
            mirrors: vec(&registry, "gateway_kubescope_posts_total", "KubeScope 채널로 함께 보낸 글", &["status"])?,
            questions: vec(&registry, "gateway_kubescope_questions_total", "KubeScope 채널에서 온 질문", &["status"])?,
            actions: vec(&registry, "gateway_kubescope_actions_total", "KubeScope 채널에서 누른 버튼", &["status"])?,
            repo_calls: vec(
                &registry,
                "gateway_repo_calls_total",
                "저장소 연결로 들어온 GitHub 호출",
                &["connection", "method", "result"],
            )?,
            platform: vec(&registry, "gateway_platform_alerts_total", "Alertmanager 에서 받은 플랫폼 알림 묶음", &["status", "result"])?,
            answers: vec(&registry, "gateway_kubescope_answers_total", "KubeScope 질문에 보낸 답", &["method", "status"])?,
            auth_failures: vec(&registry, "gateway_auth_failures_total", "토큰이 틀리거나 없는 호출", &["route"])?,
            repo_agent: {
                let g = IntGaugeVec::new(
                    Opts::new("gateway_repo_agent_enabled", "수정안 루프가 이 연결을 쓸 수 있는가 (1 예, 0 아니오: 규칙·권한·enabled)"),
                    &["connection"],
                )?;
                registry.register(Box::new(g.clone()))?;
                g
            },
            registry,
        })
    }

    pub fn inc(c: &IntCounterVec, labels: &[&str]) {
        if let Ok(m) = c.get_metric_with_label_values(labels) {
            m.inc();
        }
    }

    pub fn render(&self) -> Vec<u8> {
        let mut buf = Vec::new();
        if TextEncoder::new().encode(&self.registry.gather(), &mut buf).is_err() {
            buf.clear();
        }
        buf
    }
}
