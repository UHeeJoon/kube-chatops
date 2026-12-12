//! chat-gateway: Slack 과 n8n 사이의 얇은 연결층.
//!
//! - 받기: Slack Socket Mode(웹소켓, 공개 엔드포인트 없음)로 멘션, DM, 버튼 클릭을 받아 바로 ack 하고
//!   공통 이벤트 JSON 으로 n8n 내부 webhook 에 넘긴다. 판단(권한, 의도 분류)은 n8n 과 agent 가 한다.
//! - 보내기: n8n 이 `/slack/post`, `/slack/update` 를 부르면 Slack 에 메시지를 쓴다.
//!   Slack 토큰은 이 서비스에만 있다 (n8n 에는 Slack 자격 증명이 없다).
//! - 저장소: n8n 이 `/repos/<연결>/github/...` 를 부르면 연결 목록이 허용한 호출만 GitHub 에 보낸다 (repos/).
//!   GitHub 인증(App)은 이 서비스에만 있다.
//! - 감사: n8n 이 흐름이 끝날 때 `/audit` 에 결과를 보내면 JSON 한 줄로 남긴다 → Alloy → Loki.

pub mod alerts;
pub mod app;
pub mod config;
pub mod events;
pub mod forward;
pub mod http;
pub mod kubescope;
pub mod log;
pub mod metrics;
pub mod py;
pub mod repos;
pub mod slack;
