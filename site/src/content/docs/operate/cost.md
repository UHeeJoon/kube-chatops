---
title: "비용 상한"
description: "Claude API 를 얼마까지 쓸지 정하기"
sidebar:
  order: 5
---

조사할 때만 Claude API 를 씁니다. 상한에 닿으면 그때까지 본 것으로 답하고 멈춥니다.

| 값 | 기본 |
|---|---|
| `agent.dailyBudgetUsd` | 하루 5달러 |
| `agent.maxRequestUsd` | 조사 한 건 0.6달러 |
| `agent.budgetTimezone` | 하루를 새로 세는 시간대. UTC |
| `agent.model`, `agent.routeModel` | 조사하는 모델, 질문을 나누는 모델 |

조사마다 쓴 비용은 보고서의 스레드 댓글에 나옵니다. 사건 기록 조회와 런북 검색에는 비용이 들지 않습니다.
