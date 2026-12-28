---
title: "볼 곳 정하기"
description: "조사할 네임스페이스와 알림 범위"
sidebar:
  order: 1
---

그대로 두면 설치한 네임스페이스만 봅니다. 넓히거나 좁힐 때만 적습니다.

| 값 | 정하는 것 | 비우면 |
|---|---|---|
| `observe.namespaces` | 조사할 네임스페이스. 여러 개를 적으면 모두 봄 | 설치한 네임스페이스 |
| `agent.namespaces` | 알림 조사와 Slack 질문의 범위를 위 목록 안에서 더 좁힘 | 위와 같음 |
| `alerts.namespaces` | 받아서 조사할 알림 | 모두 받음 |
| `demo.enabled` | 연습용 앱을 설치하고 조사할 곳에 더함 | 꺼짐 |
| `actions.namespaces` | 재시작과 격리를 허용할 곳 | 조사와 제안만 |

```yaml title="예: 두 곳을 보고 한 곳만 재시작을 허용"
observe:
  namespaces: [shop, payments]
actions:
  namespaces: [shop]
```

클러스터 전체를 보는 값은 없습니다. 읽은 로그가 Claude API 로 나가고, 봇에게 묻는 사람이 모두 같은 범위를 보기 때문입니다.
