---
title: "MCP 도구"
description: "조회 서버의 엔드포인트와 도구"
sidebar:
  order: 5
---

모두 읽기 전용입니다. 요청마다 `Authorization: Bearer` 토큰을 확인하고, 허용한 네임스페이스 밖이면 거절합니다.

| 엔드포인트 | 도구 | 내용 |
|---|---|---|
| `/k8s/mcp` | `get_pod_status` | 파드 상태, 재시작 수, 마지막 종료 이유 |
| | `get_events` | 최근 이벤트 (최대 24시간) |
| | `describe_deployment` | 이미지, 리소스, 프로브, 상태 조건 |
| | `rollout_history` | 리비전별 이미지와 배포 시각 |
| `/prometheus/mcp` | `query_instant`, `query_range` | PromQL. 범위 조회는 최대 24시간 |
| | `list_firing_alerts`, `get_alert_rule` | 울리는 알림과 규칙의 조건 |
| `/loki/mcp` | `search_logs`, `error_summary` | 로그 검색, 서비스별 오류 수와 예시 |
| | `security_events`, `waf_blocks`, `runtime_judgements` | `observe.logSelectors` 에 선택자를 적은 경우만 |

## PromQL 범위

질의를 문법으로 해석해, 지표를 고르는 곳마다 허용한 네임스페이스 라벨이 있어야 실행합니다. `node_`, `kube_node_` 로 시작하는 지표는 예외이고 `observe.allowedMetricPrefixes` 로 바꿉니다.

## 다른 파드에서 쓰기

클러스터 안의 에이전트가 이 서버를 부르게 하려면 네트워크 정책에 그 파드를 더합니다.

```yaml
networkPolicy:
  mcpClients:
    - namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: agents } }
```
