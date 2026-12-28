# Deployment 의 파드 수가 맞지 않음

관련 알림: `KubeDeploymentReplicasMismatch`, `KubeDeploymentRolloutStuck`, `KubeDeploymentGenerationMismatch`.

## 증상

- 원하는 파드 수보다 준비된 파드가 적은 상태가 이어진다.
- 롤링 업데이트가 멈춰 옛 파드와 새 파드가 함께 있다.

## 확인

- 새 ReplicaSet 의 파드가 왜 준비되지 않는지 (상태와 이벤트).
- 알림에 적힌 Deployment 의 rollout 이력.

에이전트가 조사를 시작할 때 미리 실행하는 조회 (도구 이름과 인자, 한 줄에 하나. 네임스페이스는 알림의 것을 쓴다):

```checks
k8s__get_pod_status {}
k8s__get_events {"minutes": 60}
```

## 원인 후보

- 새 버전이 뜨지 못함.
- 노드 자원이나 ResourceQuota 부족.
- PodDisruptionBudget 이나 노드 drain.

## 조치

- 새 버전이 원인이면 `rollback`.
- 자원이 원인이면 재시작하지 않고 모자란 양을 보고한다.
