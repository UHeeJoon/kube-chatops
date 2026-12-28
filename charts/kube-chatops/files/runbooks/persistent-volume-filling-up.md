# 볼륨이 가득 참

관련 알림: `KubePersistentVolumeFillingUp`, `KubePersistentVolumeInodesFillingUp`.

## 증상

- 볼륨의 남은 공간이나 inode 가 얼마 남지 않았다. 다 차면 쓰기가 실패하고 DB 는 멈출 수 있다.

## 확인

- 남은 비율과 줄어드는 속도: `kubelet_volume_stats_available_bytes{namespace="<네임스페이스>"}` 를 `kubelet_volume_stats_capacity_bytes` 로 나눈 값.
- 그 볼륨을 쓰는 파드와 최근 바뀐 것.

에이전트가 조사를 시작할 때 미리 실행하는 조회 (도구 이름과 인자, 한 줄에 하나. 네임스페이스는 알림의 것을 쓴다):

```checks
k8s__get_pod_status {}
k8s__get_events {"minutes": 60}
```

## 원인 후보

- 로그나 임시 파일이 지워지지 않음.
- DB 의 WAL, 백업이 쌓임.
- 데이터가 자연히 늘어남.

## 조치

- StorageClass 가 확장을 지원하면 PVC 용량을 늘리는 수정안.
- 파일을 지우는 일은 사람이 내용을 보고 한다. 재시작으로 해결되지 않는다.
