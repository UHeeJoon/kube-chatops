# Job 실패

관련 알림: `KubeJobFailed`, `KubeJobNotCompleted`.

## 증상

- Job 이 실패로 끝났거나 정해진 시간 안에 끝나지 않는다.

## 확인

- Job 파드의 종료 코드와 로그.
- 같은 CronJob 의 앞 실행은 성공했는지.

에이전트가 조사를 시작할 때 미리 실행하는 조회 (도구 이름과 인자, 한 줄에 하나. 네임스페이스는 알림의 것을 쓴다):

```checks
k8s__get_pod_status {}
k8s__get_events {"minutes": 60}
loki__error_summary {"minutes": 60}
```

## 원인 후보

- 스크립트 오류, 입력 데이터 변화.
- 외부 서비스나 권한 문제.
- 시간이나 메모리 한도 초과.

## 조치

- 다시 실행해도 되는 작업인지 사람이 확인한 뒤 실행한다. 두 번 돌면 안 되는 작업일 수 있다.
- Deployment 가 아니라 `restart`, `rollback` 대상이 아니다.
