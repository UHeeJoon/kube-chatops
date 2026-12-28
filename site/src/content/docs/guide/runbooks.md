---
title: "런북"
description: "들어 있는 런북과 팀 런북 더하기"
sidebar:
  order: 4
---

에이전트는 조사할 때 비슷한 런북과 지난 사건을 찾아 근거로 씁니다. 검색은 클러스터 안에서 돌아 따로 비용이 없습니다.

## 들어 있는 런북

파드 반복 종료, 파드 준비 안 됨, 복제본 부족, HPA 최대치, Job 실패, 노드 준비 안 됨, 볼륨 용량 부족, CPU 제한.

## 팀 런북 더하기

파일 이름과 내용을 값에 적습니다. 같은 이름을 쓰면 들어 있는 런북을 바꿉니다.

````yaml title="values.yaml"
runbook:
  extra:
    orders-slow.md: |
      # 주문 조회가 느림

      관련 알림: `OrdersHighLatency`.

      ## 증상

      - p95 가 0.5초를 넘는다.

      ## 확인

      ```checks
      k8s__get_pod_status {}
      loki__error_summary {"minutes": 60}
      ```

      ## 조치

      - 메모리가 계속 오르면 재시작.
````

`checks` 블록에 적은 조회는 그 알림을 조사할 때 먼저 실행합니다. 형식은 [들어 있는 런북](https://github.com/UHeeJoon/kube-chatops/tree/main/charts/kube-chatops/files/runbooks)을 참고합니다.
