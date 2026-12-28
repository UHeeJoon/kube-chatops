---
title: "Slack 봇"
description: "Slack 앱을 만들고 봇까지 설치"
sidebar:
  order: 2
---

에이전트, Slack 게이트웨이, 런북 검색, n8n, PostgreSQL 이 함께 뜹니다. 메모리는 약 3 GiB, 기본 StorageClass 가 필요합니다.

## 준비물

| 것 | 얻는 곳 |
|---|---|
| 앱 토큰 `xapp-`, 봇 토큰 `xoxb-` | [`docs/slack-app-manifest.yaml`](https://github.com/UHeeJoon/kube-chatops/blob/main/docs/slack-app-manifest.yaml) 로 Slack 앱을 만든 뒤 앱 설정 화면 |
| 알림 채널 ID (`C…`) | 채널 정보 맨 아래. 채널에 봇을 초대해 둡니다 |
| 승인할 사람의 사용자 ID (`U…`) | Slack 프로필의 "멤버 ID 복사" |
| Claude API 키 | [Claude Console](https://platform.claude.com/) |

Slack 과는 안에서 밖으로 연결합니다(Socket Mode). 클러스터로 들어오는 주소를 열 필요가 없습니다.

## 설치

```yaml title="values.yaml"
chatops:
  enabled: true
slack:
  alertChannel: C0123456789
  operators: [U0123456789]
observe:
  namespaces: [shop, payments]
```

```sh
helm install kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n chatops --create-namespace -f values.yaml \
  --set secrets.anthropicApiKey="$ANTHROPIC_API_KEY" \
  --set secrets.slackAppToken="$SLACK_APP_TOKEN" --set secrets.slackBotToken="$SLACK_BOT_TOKEN"
```

## 설치한 뒤

1. **n8n 계정을 바로 만듭니다.** 처음 연 사람이 관리자가 됩니다.

   ```sh
   kubectl -n chatops port-forward svc/kc-kube-chatops-n8n 5678:5678   # http://localhost:5678
   ```

2. 채널에서 봇을 멘션합니다: `@kube-chatops shop 파드 상태 알려줘`
3. [알림을 연결](/kube-chatops/guide/alerts/)합니다.
4. 재시작까지 맡기려면 [조치를 허용](/kube-chatops/guide/actions/)합니다. 그 전에는 조사와 제안만 합니다.

:::caution
조사할 때 읽은 파드 상태, 이벤트, 로그, 지표는 Claude API 로 나갑니다. 로그에 개인정보나 비밀 값이 있으면 먼저 가려야 합니다.
:::

봇의 글은 한국어입니다.
