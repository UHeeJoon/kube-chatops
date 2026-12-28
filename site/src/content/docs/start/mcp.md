---
title: "조회용 MCP 서버"
description: "Claude Code 에서 클러스터를 읽는 서버 하나만 설치"
sidebar:
  order: 1
---

Claude Code 같은 MCP 클라이언트에서 파드 상태, 이벤트, 롤아웃, PromQL, 로그를 읽습니다. 파드 하나만 뜨고 다른 준비는 필요 없습니다.

## 설치

```sh
helm install kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n shop
```

- `shop` 네임스페이스를 봅니다. 읽기 Role 은 이 네임스페이스에만 생기고, Secret 과 ConfigMap 은 읽지 않습니다.
- `monitoring` 네임스페이스에서 Prometheus 와 Loki 를 찾아 연결합니다. 없으면 그 도구만 빠집니다.

여러 네임스페이스를 보려면 목록으로 적습니다.

```sh
helm upgrade --install kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n shop --set 'observe.namespaces={shop,payments}'
```

## Claude Code 에 연결

설치가 끝나면 이 명령이 이름까지 채워져 화면에 나옵니다.

```sh
kubectl -n shop port-forward svc/kc-kube-chatops-observe 8080:8080 &
TOKEN=$(kubectl -n shop get secret kc-kube-chatops-secrets -o jsonpath='{.data.MCP_TOKEN}' | base64 -d)
claude mcp add --transport http kube-observe http://localhost:8080/k8s/mcp --header "Authorization: Bearer $TOKEN"
```

지표와 로그는 주소만 바꿔 따로 더합니다: `/prometheus/mcp`, `/loki/mcp`. 도구 목록은 [MCP 도구](/kube-chatops/guide/tools/)에 있습니다.
