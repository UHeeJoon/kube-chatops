---
title: "연습용 demo"
description: "장애를 일부러 낼 수 있는 앱으로 봇을 시험"
sidebar:
  order: 3
---

내 서비스에 연결하기 전에 봇을 시험해 볼 수 있는 앱입니다. 기본은 꺼져 있고, 끄면 설치하지도 보지도 않습니다.

## 켜기

```sh
kubectl create namespace demo
helm upgrade kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n chatops --reuse-values --set demo.enabled=true
```

`demo` 네임스페이스에 주문 API `demo-app` 과 부하 생성기 `load-gen` 이 뜨고, 조사할 곳에 `demo` 가 더해집니다. 지표까지 보려면 `serviceMonitor.enabled` 도 켭니다.

## 장애 내기

```sh
kubectl -n demo port-forward svc/demo-app 8080:8080 &
curl -X POST 'localhost:8080/chaos/error?rate=0.3'    # 요청의 30% 를 오류로
curl -X POST 'localhost:8080/chaos/latency?ms=800'    # 800ms 느리게
curl -X POST 'localhost:8080/chaos/leak?kb=100'      # 요청마다 100KB 씩 메모리 누수
curl -X POST 'localhost:8080/chaos/reset'             # 모두 끄기
```

몇 분 뒤 Slack 에서 묻습니다: `@kube-chatops demo-app 이 왜 느려?`

## 끄기

```sh
helm upgrade kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n chatops --reuse-values --set demo.enabled=false
```
