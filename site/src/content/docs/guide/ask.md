---
title: "질문하기"
description: "Slack 에서 묻는 법과 답의 모양"
sidebar:
  order: 1
---

봇을 멘션하거나 DM 으로 묻습니다. `slack.operators` 와 `slack.viewers` 에 적은 사람만 쓸 수 있고, 목록에 없는 사람에게는 거절과 함께 자기 ID 를 알려 줍니다.

| 예 | 답 |
|---|---|
| `지금 p95 얼마야?` | 한두 줄. 도구를 적게 쓰고 끝냅니다 |
| `주문 조회가 느려졌어요, 원인 확인해줘` | 할 일, 영향, 근거 숫자, 원인을 정리한 보고서 |
| `그 파드는 언제 떴어?` (스레드 안에서) | 앞 대화를 이어서 답합니다 |
| `사건 목록`, `사건 12` | 지난 조사 기록. Claude API 를 쓰지 않습니다 |
| `orders 재시작해줘` | 실행하지 않습니다. 조치는 보고서의 버튼으로만 합니다 |

경과, 근거, 확인하지 못한 것, 비용은 보고서 아래 스레드 댓글에 있습니다.

## 서비스 설명 더하기

`agent.siteNotes` 에 서비스 이름과 지표를 적으면 헤매지 않고 바로 맞는 지표를 봅니다.

```yaml
agent:
  siteNotes: |
    - 서비스: `orders` (주문 API), `payments` (결제). 네임스페이스 shop.
    - 지표: `http_requests_total{service,status}`, `http_request_duration_seconds` (히스토그램)
```

Claude API 로 그대로 나가므로 비밀 값은 적지 않습니다.
