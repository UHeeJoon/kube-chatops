---
title: "조치 승인"
description: "재시작을 허용하고 버튼으로 승인하기"
sidebar:
  order: 3
---

처음 설치하면 조치 권한이 없습니다. 네임스페이스와 Deployment 를 둘 다 허용해야 버튼이 실제로 실행됩니다.

## 허용하기

```yaml title="values.yaml"
actions:
  namespaces: [shop]
```

```sh
kubectl -n shop annotate deploy/orders kube-chatops.io/actions=restart
```

## 실행되기까지

1. 보고서에 `orders 재시작` 버튼이 붙습니다. 버튼에는 서버에 등록한 제안 번호만 들어 있습니다.
2. `operators` 에 있는 사람이 누르고 확인 창에서 실행을 고릅니다.
3. n8n 이 제안이 아직 유효한지 봅니다. 한 번 쓴 제안이나 1시간이 지난 제안은 거절합니다.
4. 조치 계정으로 재시작합니다. API 서버의 승인 정책(`ValidatingAdmissionPolicy`)이 재시작이 아닌 변경과 허용하지 않은 Deployment 를 다시 막습니다.
5. 90초 뒤 파드가 준비됐는지 확인해 같은 스레드에 결과를 답니다.

보안 알림의 보고서와, 조사한 로그에 지시문처럼 보이는 문장이 있던 보고서에는 버튼을 붙이지 않습니다.

## 할 수 있는 조치

| 조치 | 방법 | 필요한 것 |
|---|---|---|
| 재시작 | 쿠버네티스 API | `actions.namespaces`, 어노테이션 `restart` |
| 파드 격리 | 라벨을 떼고 통신 차단. 파드는 증거로 남김 | `actions.namespaces` |
| 1대 늘리기, 되돌리기 | 배포 저장소에 커밋 | GitHub App, `github.connections`, 어노테이션 `scale`, `rollback` |
