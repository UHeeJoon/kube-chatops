# 파드가 준비되지 않음

관련 알림: `KubePodNotReady`, `KubeContainerWaiting`.

## 증상

- 파드가 `Pending`, `ContainerCreating`, `ImagePullBackOff` 에 머물거나 Running 인데 Ready 가 아니다.

## 확인

- 이벤트의 문구: `FailedScheduling`, `Failed to pull image`, `FailedMount`, `Readiness probe failed`.
- 같은 앱의 다른 파드도 같은지, 노드 하나에만 몰려 있는지.

에이전트가 조사를 시작할 때 미리 실행하는 조회 (도구 이름과 인자, 한 줄에 하나. 네임스페이스는 알림의 것을 쓴다):

```checks
k8s__get_pod_status {}
k8s__get_events {"minutes": 60}
```

## 원인 후보

- 노드에 요청한 CPU, 메모리가 남지 않음.
- 이미지 주소나 태그가 틀렸거나 받을 권한이 없음.
- 볼륨, ConfigMap, Secret 이 없음.
- readiness 검사가 보는 의존 서비스의 장애.

## 조치

- 이미지나 설정이 원인이면 직전 배포를 `rollback`.
- 자원이 모자라면 어느 자원이 얼마나 모자란지 보고한다. 재시작해도 같은 이유로 뜨지 못한다.
