---
title: "문제 해결"
description: "설치와 사용 중에 자주 만나는 문제"
sidebar:
  order: 6
---

| 증상 | 확인할 것 |
|---|---|
| 게이트웨이 파드가 계속 재시작 | 로그에 `invalid_auth` 가 있으면 Slack 토큰이 틀림. `xapp-` 와 `xoxb-` 를 바꿔 넣지 않았는지 봅니다 |
| 봇이 답하지 않음 | 채널에 봇을 초대했는지, 앱을 매니페스트로 만들었는지. 권한을 바꿨다면 앱을 다시 설치 |
| "권한이 없습니다" 답 | 답에 나온 ID 를 `slack.operators` 나 `slack.viewers` 에 추가 |
| 지표나 로그 도구가 없음 | 설치 안내에 "찾지 못해 끔" 이 있으면 `observe.prometheusUrl`, `observe.lokiUrl` 을 적습니다 |
| PromQL 이 거절됨 | 지표마다 허용한 `namespace` 라벨이 있어야 합니다 |
| 버튼을 눌렀는데 실행하지 않음 | 답에 이유가 나옵니다. 대부분 `actions.namespaces` 나 `kube-chatops.io/actions` 어노테이션이 없는 경우 |
| 알림이 와도 조사하지 않음 | Alertmanager 로그에 403 이 있으면 토큰, 시간 초과면 `networkPolicy.monitoringNamespace` |
