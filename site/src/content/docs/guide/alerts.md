---
title: "알림 연결"
description: "Alertmanager 알림이 오면 조사를 시작하게 하기"
sidebar:
  order: 2
---

알림이 울리면 봇이 채널에 글을 올리고, 30~60초 뒤 같은 스레드에 조사 결과를 답니다.

## Alertmanager 설정

```yaml title="alertmanager.yaml"
receivers:
  - name: kube-chatops
    webhook_configs:
      - url: http://kc-kube-chatops-n8n.chatops.svc:5678/webhook/alert
        http_config:
          authorization:
            credentials_file: /etc/alertmanager/secrets/kube-chatops/token
```

토큰은 설치할 때 만들어진 Secret `kc-kube-chatops-secrets` 의 `ALERT_WEBHOOK_TOKEN` 입니다. Alertmanager 가 읽을 수 있는 곳에 넣어 줍니다. Alertmanager 가 `monitoring` 이 아닌 곳에 있으면 `networkPolicy.monitoringNamespace` 를 바꿉니다.

## 받을 알림 정하기

기본은 모두 받습니다. 줄이려면 네임스페이스를 적습니다.

```yaml
alerts:
  namespaces: [shop, payments]
```

`namespace` 라벨이 없는 알림은 항상 받습니다. kube-prometheus-stack 의 노드 알림은 `namespace: monitoring` 을 달고 오는 것이 많아서, 노드 알림도 받으려면 `monitoring` 을 함께 적습니다.

## 알림 글 채우기

규칙의 어노테이션이 그대로 글의 칸이 됩니다. 없으면 그 칸은 빠집니다.

| 어노테이션 | 글에서 |
|---|---|
| `title` | 머리 한 줄 |
| `impact`, `action` | 영향, 할 일 |
| `value` | 근거 칸. `이름: 값 (비교)` 를 ` \| ` 로 이어 최대 4개 |
