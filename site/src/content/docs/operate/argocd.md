---
title: "Argo CD 로 배포"
description: "Secret 을 직접 만들고 주소를 적어야 하는 경우"
sidebar:
  order: 4
---

Argo CD 는 `helm template` 으로 차트를 펼치므로 클러스터를 읽지 못합니다. 두 가지를 직접 적습니다.

```yaml
secrets:
  existingSecret: kube-chatops
observe:
  prometheusUrl: http://prometheus-operated.monitoring.svc:9090
  lokiUrl: http://loki.monitoring.svc:3100
```

## Secret 의 키

적지 않으면 차트가 만든 무작위 토큰이 배포할 때마다 바뀝니다.

| 키 | 내용 |
|---|---|
| `MCP_TOKEN` | MCP 서버의 Bearer 토큰. 조회 서버만 쓸 때는 이것만 |
| `ANTHROPIC_API_KEY`, `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN` | 바깥 서비스 토큰 |
| `AGENT_API_TOKEN`, `GATEWAY_API_TOKEN`, `CHAT_WEBHOOK_TOKEN`, `ALERT_WEBHOOK_TOKEN`, `RUNBOOK_TOKEN` | 서비스끼리 쓰는 토큰. 32자 이상, 서로 다르게 |
| `N8N_ENCRYPTION_KEY` | n8n 이 자격 증명을 암호화하는 키. 바꾸면 저장된 것을 읽지 못함 |
| `POSTGRES_PASSWORD`, `N8N_DB_PASSWORD`, `AGENT_DB_PASSWORD`, `RAG_DB_PASSWORD` | DB 비밀번호 |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` | 늘리기와 되돌리기를 쓸 때 |
| `KUBESCOPE_MCP_TOKEN` | KubeScope 를 연결할 때 |
