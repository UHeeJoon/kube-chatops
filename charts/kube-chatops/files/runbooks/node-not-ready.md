# 노드가 준비되지 않음

관련 알림: `KubeNodeNotReady`, `KubeNodeUnreachable`, `KubeletDown`.

## 증상

- 노드가 NotReady 이고 그 노드의 파드가 다른 곳으로 옮겨 가거나 Pending 에 머문다.

## 확인

- 노드 상태: `kube_node_status_condition{condition="Ready", status="true"}`.
- 압박 여부: `kube_node_status_condition{condition=~"MemoryPressure|DiskPressure|PIDPressure", status="true"}`.
- 디스크와 메모리: `node_filesystem_avail_bytes`, `node_memory_MemAvailable_bytes`.
- 남은 노드에 옮겨 올 자리가 있는지.

에이전트가 조사를 시작할 때 미리 실행하는 조회 (도구 이름과 인자, 한 줄에 하나. 네임스페이스는 알림의 것을 쓴다):

```checks
prometheus__query_instant {"query": "kube_node_status_condition{condition=\"Ready\", status=\"true\"} == 0"}
k8s__get_pod_status {}
k8s__get_events {"minutes": 60}
```

## 원인 후보

- 노드 전원, 네트워크, kubelet 장애.
- 디스크나 메모리 고갈.

## 조치

- 노드 복구는 사람이 한다. 봇은 노드를 바꾸지 않는다.
- 영향을 받은 서비스와 남은 여유를 보고한다.
