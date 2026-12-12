"""환경 변수 설정. 토큰은 전부 Secret → env 로만 들어온다."""

from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Slack 앱 (Vault secret/kube-chatops/slack). xapp 은 Socket Mode 연결, xoxb 는 메시지 전송
    slack_app_token: SecretStr
    slack_bot_token: SecretStr

    # gateway → n8n: 받은 이벤트를 넘기는 내부 webhook 과 그 Bearer 토큰
    n8n_webhook_url: str = "http://n8n.aiops.svc:5678/webhook/chat"
    n8n_webhook_token: SecretStr = Field(min_length=32)
    # n8n → gateway: /slack/post, /audit 호출에 쓰는 Bearer 토큰
    api_token: SecretStr = Field(min_length=32)

    # 알림처럼 채널이 정해지지 않은 메시지를 보낼 기본 채널 (채널 ID)
    alert_channel: str = ""
    # KubeScope 채널로 함께 보내기 (n8n 이 kubescope 정보를 붙인 글만). 토큰이 없으면 끈다.
    kubescope_hook_url: str = "http://backend.kubescope.svc:8080/hooks/messages"
    kubescope_hook_token: SecretStr | None = None
    # KubeScope 채널에서 사람이 챗봇에게 묻은 질문을 가져오는 곳 (같은 받는 토큰). 토큰이 없으면 끈다.
    kubescope_questions_url: str = "http://backend.kubescope.svc:8080/hooks/questions"
    # 저장소 연결 (app/repos.py). 연결 목록은 비밀 없는 JSON 파일, 인증은 GitHub App(권장) 또는 토큰 하나.
    # 파일이 없으면 저장소 기능은 꺼진다. 둘 다 있으면 App 을 쓴다.
    repo_connections_file: str = "/config/repos.json"
    github_app_id: str = ""
    github_app_private_key: SecretStr | None = None
    github_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    # 플랫폼 알림 (Alertmanager webhook → /alerts/platform). 채널이 비면 alert_channel.
    # 토큰이 있으면 Bearer 로 확인한다. 없으면 네트워크 정책(Alertmanager 파드만 들어옴)에만 기댄다.
    platform_alert_channel: str = ""
    alertmanager_token: SecretStr | None = None
    grafana_url: str = ""
    kubescope_url: str = ""
    metrics_port: int = 9090
    forward_timeout_seconds: float = 5.0
    # n8n 이 재시작하는 동안(Recreate, 1~2분) 연결이 안 되면 이 시간까지 간격을 늘려 가며 다시 넘긴다
    forward_retry_seconds: float = 90.0


settings = Settings()
