"""환경 변수 설정. 비밀 값(API 키, 토큰, DB 비밀번호)은 Secret → env 로만 들어온다."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # 인증: n8n 이 보내는 Bearer 토큰 (Vault secret/kube-chatops/agent api_token)
    api_token: SecretStr = Field(min_length=32)
    anthropic_api_key: SecretStr

    # 모델은 일의 종류에 따라 고른다 (app/models.py). /route 는 짧은 분류라 Haiku + effort low (Opus 대비 입력 단가 1/40).
    # model / investigate_effort: 무거운 조사 (보안 사건, 비교해 보지 않은 알림, 사람이 시킨 조사).
    model: str = "claude-opus-5-5"
    route_model: str = "claude-haiku-5-5"
    investigate_effort: str = "medium"
    # 질문(단순 조회, 정리): 도구 한두 번과 짧은 답.
    answer_model: str = "claude-sonnet-5-5"
    answer_effort: str = "low"
    # 가벼운 알림 조사: 런북의 확인 조회만으로 원인이 드러나는 알림. 같은 장애로 비교해 무거운 모델과 같은 원인·조치를 낸 것만 넣는다
    # (demo 의 지연 알림 $0.040 → $0.018, 오류율 알림 $0.047 → $0.019). 쉼표로 여럿. 보안 알림은 공격자가 만든 글을 읽으므로 넣지 않는다.
    light_model: str = "claude-sonnet-5-5"
    light_effort: str = "low"
    light_alerts: str = ""
    # 시스템 프롬프트 + 도구 정의(약 2.2만 토큰)의 캐시 유효 시간. auto | 1h | 5m.
    # "1h" 는 쓰기가 2배(5분은 1.25배)라 한 시간 안에 다시 읽힐 때만 이득이다. auto 는 같은 앞부분을 한 시간 안에 보낸 적이
    # 있으면 1h, 아니면 5m 으로 쓴다: 몰려 오는 알림은 1시간 캐시를 나눠 읽고, 몇 시간 만에 오는 조사는 덜 낸다.
    system_cache_ttl: str = "auto"
    route_effort: str = "low"

    # 조사 한 번의 상한 (호출 수, 시간, 비용)
    max_llm_calls: int = 10
    max_tool_calls: int = 15
    max_seconds: int = 180
    max_request_usd: float = 0.60
    # 하루 예산 (KST 기준 날짜). 넘으면 새 요청을 429 로 거절
    daily_budget_usd: float = 5.0
    budget_timezone: str = "Asia/Seoul"
    max_concurrent: int = 2
    # 작업 대기열 (jobs.py). 결과를 보낼 n8n webhook. 비어 있으면 보내지 않는다 (GET /jobs/{id} 로만 읽는다)
    job_callback_url: str = ""
    job_stale_seconds: int = 60  # 처리 중 표시가 이만큼 끊기면 다른 워커가 다시 가져간다
    job_max_attempts: int = 2
    job_timeout_seconds: int = 300  # 조사 하나의 시간 제한 (max_seconds 180 + 마지막 응답). 넘으면 끊고 실패로 알린다
    job_aging_seconds: int = 120  # 이만큼 기다린 작업은 우선순위와 상관없이 맨 앞으로
    job_redeliver_hours: int = 24  # 전달하지 못한 결과를 다시 보내는 기간
    job_retention_days: int = 7  # 끝난 작업 행을 지우기까지. 0 이면 지우지 않는다
    # 수정안 루프 (fixruns.py, progress.py). 전역 스위치: 꺼져 있으면 보고서에 인계서를 묻지 않고, /fixes 는 503,
    # 대기열의 수정 작업은 PR 전에 멈춘다(stopped). 진행 이벤트는 fix_event_url(n8n webhook)로, 비어 있으면 보내지 않는다.
    fix_enabled: bool = False
    fix_event_url: str = ""
    fix_job_priority: int = 5  # 조사(0~2)보다 늘 뒤
    # 대상 찾기·렌더: Argo CD 계정 kube-chatops-fix (Vault kube-chatops/agent argocd_token). 저장소: chat-gateway 의 agent 토큰 (gateway_repo_token)
    argocd_url: str = "http://argocd-server.argocd.svc"
    argocd_token: SecretStr | None = None
    gateway_url: str = "http://chat-gateway:8080"
    agent_repo_token: SecretStr | None = None
    # dry-run 계정이 dry-run 만 되는지 뜰 때 확인할 네임스페이스 (그 계정의 RoleBinding 이 있는 곳)
    fix_dryrun_check_namespace: str = "default"
    # Slack 계정을 KubeScope 에 연결하지 않은 사람·알림 조사의 조회 범위 (리소스·로그·지표). 쉼표로 여럿.
    # 위쪽 한도는 mcp-observe(라벨 kube-chatops.io/observe=true) 이고, 여기서 그 안을 더 좁힌다.
    bot_namespaces: str = ""
    # 도구가 namespace 없이 불렸을 때의 값. 비어 있으면 지정하라고 돌려준다. mcp-observe 의 DEFAULT_NAMESPACE 와 같게 둔다.
    default_namespace: str = ""
    # namespace 를 받지 않는 도구가 읽는 곳 (WAF 로그, 이상 탐지 대상 앱). 그곳을 볼 수 있는 사람만 쓴다. 비어 있으면 쓰지 않는다.
    waf_namespace: str = ""
    anomaly_namespace: str = ""
    # 환경 설명 파일 (서비스, 지표 이름, 라벨 규칙). 조사 프롬프트의 '환경' 에 그대로 들어간다. 비밀 값을 적지 않는다.
    site_notes_file: str = ""
    # 수정안 쓰기: 모델, 시도 수(검사·CI 실패 포함), 하루 예산 중 수정안 몫 (조사가 쓸 몫을 남긴다)
    fix_model: str = "claude-sonnet-5-5"
    fix_effort: str = "medium"
    fix_max_attempts: int = 3
    fix_budget_share: float = 0.4
    repeat_alert_minutes: int = 20  # 같은 알림·같은 대상을 이 시간 안에 조사했으면 다시 조사하지 않고 앞의 결과를 알려 준다 (0 이면 끔)
    # 질문 모드(단순 조회): 짧은 답, 작은 상한. 모델과 effort 는 스레드의 첫 턴에 정해 끝까지 쓴다 (바꾸면 그 스레드의 대화 캐시가 깨진다)
    answer_max_llm_calls: int = 6
    answer_max_tool_calls: int = 8  # 12-04: 5 는 "최근 6시간 흐름 검토" 같은 질문에서 조회 두세 가지를 다시 하다 끊겼다

    # MCP 서버: 이름=URL, 토큰은 MCP_TOKEN_<이름 대문자>
    mcp_servers: str = (
        "prometheus=http://mcp-observe:8080/prometheus/mcp,"
        "loki=http://mcp-observe:8080/loki/mcp,"
        "k8s=http://mcp-observe:8080/k8s/mcp"
    )
    mcp_token_prometheus: SecretStr | None = None
    mcp_token_loki: SecretStr | None = None
    mcp_token_k8s: SecretStr | None = None
    mcp_token_anomaly: SecretStr | None = None
    mcp_token_runbook: SecretStr | None = None
    mcp_token_kubescope: SecretStr | None = None  # KubeScope 의 API 토큰 (리소스 상태·변화·원인 사슬, 읽기 전용)
    # 사건 보고를 런북 검색 서버(mcp-runbook)에 넣는 주소. 비어 있으면 넣지 않는다 (similar_incidents 의 원본)
    runbook_ingest_url: str = ""
    max_tool_result_chars: int = 12000

    # Postgres: 체크포인터와 예산 장부
    pg_host: str = "postgres"
    pg_port: int = 5432
    pg_database: str = "agent"
    pg_user: str = "agent"
    pg_password: SecretStr

    otel_exporter_otlp_endpoint: str | None = None  # 예: http://tempo.monitoring.svc:4317
    metrics_port: int = 9090

    def site_notes(self) -> str:
        if not self.site_notes_file:
            return ""
        return Path(self.site_notes_file).read_text(encoding="utf-8")[:8000]

    def mcp_targets(self) -> dict[str, tuple[str, str]]:
        out = {}
        for item in self.mcp_servers.split(","):
            name, url = item.strip().split("=", 1)
            token = getattr(self, f"mcp_token_{name}", None)
            if token is None:
                raise ValueError(f"MCP_TOKEN_{name.upper()} 가 없습니다")
            out[name] = (url, token.get_secret_value())
        return out

    def pg_conninfo(self) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(
            host=self.pg_host, port=self.pg_port, dbname=self.pg_database, user=self.pg_user,
            password=self.pg_password.get_secret_value(), application_name="agent",
        )


settings = Settings()  # type: ignore[call-arg]
