"""kube-prometheus-stack 기본 규칙(영어) → 우리 규칙과 같은 칸: 제목·지금 값(기준)·영향·할 일.

차트가 만드는 규칙이라 어노테이션을 규칙마다 달 수 없어 여기에 둔다 (alerts.py 의 ② 길).
- 제목의 {라벨} 은 그 알림의 라벨로 채운다 (없으면 빈 칸).
- 지금 값: Alertmanager 가 보낸 영어 description 에는 값이 이미 들어 있다 → 정규식으로 숫자만 꺼내 한국어 틀에 넣는다.
  못 꺼내면 값 없이 제목만. 기준은 규칙 식의 문턱 (kube-prometheus-stack 의 기본값).
새 차트 버전에서 규칙이 늘면: Prometheus /api/v1/rules 에서 title 없는 warning·critical 을 보고 여기에 더한다
(tests/test_alert_catalog.py 가 이름 목록을 지킨다).
"""

from __future__ import annotations

import re
from typing import NamedTuple


class Entry(NamedTuple):
    title: str
    impact: str
    action: str
    value: tuple[str, str] | None = None  # (description 에서 값을 꺼내는 정규식, "{0}" 을 넣는 한국어 틀)


_AM = "monitoring 의 alertmanager 파드"
_PROM = "monitoring 의 prometheus 파드"
_OP = "monitoring 의 prometheus-operator 로그"
_PCT = r"([\d.]+%)"

CATALOG: dict[str, Entry] = {
    # 알림 전달 (Alertmanager)
    "AlertmanagerClusterDown": Entry("알림 전달기(Alertmanager)가 내려감", "Slack 으로 알림이 오지 않거나 늦습니다.",
                                     f"{_AM} 상태와 이벤트 확인", (r"^" + _PCT, "내려간 인스턴스 {0}")),
    "AlertmanagerClusterCrashlooping": Entry("알림 전달기(Alertmanager)가 계속 재시작됨", "알림이 빠지거나 늦을 수 있습니다.",
                                             f"{_AM}의 직전 컨테이너 로그와 최근 설정 변경 확인", (r"^" + _PCT, "재시작 반복 인스턴스 {0}")),
    "AlertmanagerClusterFailedToSendAlerts": Entry("알림 전달기가 {integration} 로 알림을 보내지 못함", "그쪽으로 가는 알림이 모두 빠집니다.",
                                                   f"{_AM} 로그에서 전송 오류(받는 주소, 토큰, 네트워크 정책) 확인", (r"is " + _PCT, "실패 {0}")),
    "AlertmanagerFailedToSendAlerts": Entry("알림 전달기가 {integration} 로 일부 알림을 보내지 못함", "그쪽으로 가는 알림 일부가 빠집니다.",
                                            f"{_AM} 로그에서 전송 오류(받는 주소, 토큰, 네트워크 정책) 확인", (r"failed to send " + _PCT, "실패 {0}")),
    "AlertmanagerConfigInconsistent": Entry("알림 전달기 인스턴스끼리 설정이 다름", "인스턴스마다 다른 곳으로 알림을 보낼 수 있습니다.",
                                            f"{_AM}의 config-reloader 로그 확인, 필요하면 파드 재시작"),
    "AlertmanagerFailedReload": Entry("알림 전달기가 새 설정을 읽지 못함", "예전 설정으로 계속 보냅니다. 최근 바꾼 알림 경로는 적용되지 않았습니다.",
                                      f"{_AM} 로그의 설정 오류를 보고 kube-prometheus-stack 값의 alertmanager.config 고치기"),
    "AlertmanagerMembersInconsistent": Entry("알림 전달기 인스턴스끼리 서로 찾지 못함", "같은 알림이 두 번 오거나 묶이지 않을 수 있습니다.",
                                             f"{_AM} 사이 통신(9094 포트, 네트워크 정책) 확인", (r"found ([\d.]+) members", "찾은 인스턴스 {0}개")),
    "ConfigReloaderSidecarErrors": Entry("{pod} 가 바뀐 설정을 다시 읽지 못함", "바꾼 설정·규칙이 이 구성 요소에 반영되지 않았습니다.",
                                         "그 파드의 config-reloader 컨테이너 로그 확인"),
    # 컨트롤 플레인
    "KubeAPIDown": Entry("쿠버네티스 API 서버가 보이지 않음", "kubectl, Argo CD 동기화, 오퍼레이터가 멈춥니다. 이미 떠 있는 파드는 계속 돕니다.",
                         "컨트롤 플레인 노드에서 kube-apiserver 컨테이너(crictl ps)와 kubelet 로그 확인"),
    "KubeAPIErrorBudgetBurn": Entry("API 서버 요청 실패·지연이 많음", "배포와 조회 요청 일부가 실패하거나 느립니다.",
                                    "Grafana 'Kubernetes / API server' 에서 느린 요청 종류와 etcd 응답 시간 확인"),
    "KubeAPIInstanceUnreachable": Entry("API 서버 하나에 15분 넘게 닿지 않음", "그 API 서버로 가는 요청이 실패합니다.",
                                        "그 컨트롤 플레인 노드의 kube-apiserver 상태 확인"),
    "KubeAPITerminatedRequests": Entry("API 서버가 들어온 요청을 끊고 있음", "요청이 너무 많아 API 호출 일부가 실패합니다.",
                                       "API 를 많이 부르는 클라이언트(오퍼레이터, 컨트롤러) 찾기", (r"terminated " + _PCT, "끊긴 요청 {0} (기준 20%)")),
    "KubeAggregatedAPIDown": Entry("확장 API {name} 를 쓸 수 없음", "이 API 를 쓰는 기능(예: metrics.k8s.io → kubectl top, HPA)이 실패합니다.",
                                   "그 API 를 제공하는 서비스(예: metrics-server) 파드 상태 확인", (r"only ([\d.]+)% available", "가용률 {0}% (기준 85%)")),
    "KubeAggregatedAPIErrors": Entry("확장 API {name} 에서 오류가 남", "이 API 를 쓰는 기능이 가끔 실패합니다.",
                                     "그 API 를 제공하는 서비스(예: metrics-server) 파드 로그 확인"),
    "KubeClientCertificateExpiration": Entry("API 서버 접속용 클라이언트 인증서가 7일 안에 만료됨", "만료되면 그 클라이언트가 API 에 접속하지 못합니다.",
                                             "컨트롤 플레인에서 kubeadm certs check-expiration 으로 확인 뒤 갱신"),
    "KubeClientErrors": Entry("{job} 의 API 호출 오류가 많음", "그 구성 요소가 쿠버네티스 상태를 제대로 읽거나 쓰지 못합니다.",
                              "그 구성 요소 로그와 API 서버 상태 확인", (r"experiencing " + _PCT, "오류 {0} (기준 1%)")),
    "KubeVersionMismatch": Entry("쿠버네티스 구성 요소 버전이 섞여 있음", "업그레이드가 덜 끝난 상태입니다. 바로 장애는 아닙니다.",
                                 "kubectl get nodes -o wide 로 버전을 보고 업그레이드 마무리", (r"There are ([\d.]+) different", "버전 {0}종")),
    # kube-state-metrics
    "KubeStateMetricsListErrors": Entry("kube-state-metrics 가 쿠버네티스 객체를 읽지 못함", "파드·배포 상태 지표가 빠져 관련 알림이 울리지 않습니다.",
                                        "monitoring 의 kube-state-metrics 로그와 RBAC 확인"),
    "KubeStateMetricsWatchErrors": Entry("kube-state-metrics 가 쿠버네티스 변화를 따라가지 못함", "파드·배포 상태 지표가 늦거나 빠집니다.",
                                         "monitoring 의 kube-state-metrics 로그와 RBAC 확인"),
    "KubeStateMetricsShardingMismatch": Entry("kube-state-metrics 파드끼리 나눠 맡는 설정이 다름", "일부 객체 지표가 두 번 나오거나 빠집니다.",
                                              "kube-state-metrics 파드들의 --total-shards 값 맞추기"),
    "KubeStateMetricsShardsMissing": Entry("kube-state-metrics 일부가 빠짐", "일부 객체 지표가 빠집니다.", "kube-state-metrics 파드가 모두 떠 있는지 확인"),
    # 자원 한도
    "KubeCPUQuotaOvercommit": Entry("네임스페이스 CPU 할당량 합이 노드 CPU 를 크게 넘음", "할당량만큼 다 쓰면 노드가 감당하지 못합니다 (기준 노드 CPU 의 1.5배).",
                                    "ResourceQuota 를 줄이거나 노드 늘리기"),
    "KubeMemoryQuotaOvercommit": Entry("네임스페이스 메모리 할당량 합이 노드 메모리를 크게 넘음", "할당량만큼 다 쓰면 노드가 감당하지 못합니다 (기준 노드 메모리의 1.5배).",
                                       "ResourceQuota 를 줄이거나 노드 늘리기"),
    "KubeMemoryOvercommit": Entry("노드 한 대가 빠지면 메모리 요청을 감당하지 못함", "노드 하나가 꺼지면 그 파드들이 다른 노드에 다시 뜨지 못합니다.",
                                  "메모리 요청이 큰 워크로드를 줄이거나 노드 늘리기", (r"by ([\d.]+\s*[kMGTPEi]*)\s*bytes", "모자란 메모리 {0}B")),
    "KubeCPUOvercommit": Entry("노드 한 대가 빠지면 CPU 요청을 감당하지 못함", "노드 하나가 꺼지면 그 파드들이 다른 노드에 다시 뜨지 못합니다.",
                               "CPU 요청이 큰 워크로드를 줄이거나 노드 늘리기"),
    "KubeQuotaExceeded": Entry("{resource} 할당량을 넘음", "이 네임스페이스에 새 파드를 더 만들 수 없습니다.",
                               "안 쓰는 파드를 정리하거나 ResourceQuota 늘리기", (r"using " + _PCT, "사용 {0} (한도 100%)")),
    "KubeQuotaAlmostFull": Entry("{resource} 할당량이 거의 참", "곧 새 파드를 만들 수 없게 됩니다.",
                                 "안 쓰는 파드를 정리하거나 ResourceQuota 늘리기", (r"using " + _PCT, "사용 {0} (기준 90%)")),
    # 파드
    "KubePodCrashLooping": Entry("계속 재시작됨 (CrashLoopBackOff)", "이 파드가 맡은 요청이 실패합니다. 레플리카가 하나뿐이면 서비스가 멈춥니다.",
                                 "KubeScope 에서 직전 컨테이너 로그(종료 이유)와 이벤트 확인"),
    "KubePodNotReady": Entry("15분 넘게 준비되지 않음", "이 파드는 요청을 받지 않습니다.",
                             "KubeScope 이벤트에서 스케줄 실패(자원 부족, 볼륨, 노드 선택) 확인"),
    "KubeContainerWaiting": Entry("1시간 넘게 시작하지 못함 ({reason})", "이 컨테이너가 하는 일이 멈춰 있습니다.",
                                  "ImagePullBackOff 면 이미지 주소·권한, CreateContainerConfigError 면 ConfigMap·Secret 이름 확인"),
    # 워크로드
    "KubeDeploymentReplicasMismatch": Entry("15분 넘게 원하는 수만큼 뜨지 않음", "처리할 수 있는 양이 줄었습니다. 하나도 없으면 서비스가 멈춥니다.",
                                            "KubeScope 에서 뜨지 못한 파드의 이벤트(자원 부족, 이미지, 볼륨) 확인"),
    "KubeDeploymentRolloutStuck": Entry("배포가 15분 넘게 진행되지 않음", "새 버전 파드가 준비되지 않아 예전 버전이 계속 돕니다.",
                                        "새 파드의 이벤트·로그 확인, 고치기 어렵다면 Argo CD 에서 이전 버전으로 되돌리기"),
    "KubeDeploymentGenerationMismatch": Entry("바뀐 설정이 반영되지 않음", "배포가 실패했는데 되돌려지지 않은 상태입니다.",
                                              "kubectl rollout status 와 새 파드 이벤트 확인"),
    "KubeStatefulSetReplicasMismatch": Entry("15분 넘게 원하는 수만큼 뜨지 않음", "DB·저장소면 복제가 줄어 장애에 약해집니다.",
                                             "뜨지 못한 파드의 이벤트(볼륨 붙이기, 자원) 확인"),
    "KubeStatefulSetGenerationMismatch": Entry("바뀐 설정이 반영되지 않음", "업데이트가 실패했는데 되돌려지지 않은 상태입니다.",
                                               "kubectl rollout status 와 파드 이벤트 확인"),
    "KubeStatefulSetUpdateNotRolledOut": Entry("업데이트가 끝나지 않음", "예전 버전과 새 버전 파드가 섞여 있습니다.",
                                               "멈춘 파드(가장 높은 번호부터)의 이벤트·로그 확인"),
    "KubeDaemonSetRolloutStuck": Entry("15분 넘게 일부 노드에 뜨지 않음", "그 노드에서는 이 기능(로그·네트워크·보안 수집 등)이 빠집니다.",
                                       "뜨지 못한 노드의 파드 이벤트 확인"),
    "KubeDaemonSetNotScheduled": Entry("일부 노드에 배치되지 않음", "그 노드에서는 이 기능이 빠집니다.",
                                       "노드 taint·자원 부족 확인", (r"^([\d.]+) Pods", "못 뜬 파드 {0}개")),
    "KubeDaemonSetMisScheduled": Entry("뜨면 안 되는 노드에 떠 있음", "노드 선택 설정과 실제 배치가 다릅니다.",
                                       "nodeSelector·toleration 과 노드 라벨 확인", (r"^([\d.]+) Pods", "잘못 뜬 파드 {0}개")),
    "KubeJobFailed": Entry("작업이 실패함", "이 작업이 하던 일(백업, 학습 등)이 끝나지 않았습니다.",
                           "작업 파드 로그 확인. 원인을 고친 뒤 실패한 Job 을 지우면 알림이 꺼집니다"),
    "KubeJobNotCompleted": Entry("작업이 12시간 넘게 끝나지 않음", "작업이 멈춰 있거나 너무 오래 걸립니다.", "작업 파드 로그와 상태 확인"),
    "KubeHpaMaxedOut": Entry("자동 확장이 15분 넘게 최대치", "더 늘릴 수 없어 요청이 몰리면 느려집니다.", "HPA 최대 수 늘리기 또는 느린 원인 확인"),
    "KubeHpaReplicasMismatch": Entry("자동 확장이 원하는 수에 닿지 못함", "필요한 만큼 파드를 늘리지 못했습니다.", "늘어나지 못한 파드의 이벤트(자원 부족) 확인"),
    "KubePdbNotEnoughHealthyPods": Entry("정상 파드가 중단 허용 기준보다 적음", "노드 비우기(drain)·업그레이드가 막힙니다.",
                                         "모자란 파드가 왜 준비되지 않았는지 확인", (r"expects ([\d.]+) more", "모자란 정상 파드 {0}개")),
    # 볼륨
    "KubePersistentVolumeFillingUp": Entry("볼륨이 곧 가득 참", "가득 차면 이 볼륨을 쓰는 앱이 쓰기에 실패합니다 (DB 는 멈출 수 있음).",
                                           "오래된 데이터를 정리하거나 PVC 크기 늘리기", (_PCT, "남은 공간 {0} (3% 미만이면 장애, 4일 안에 찰 것 같으면 경고)")),
    "KubePersistentVolumeInodesFillingUp": Entry("볼륨의 파일 수가 한도에 가까움", "공간이 남아도 새 파일을 만들지 못합니다.",
                                                 "작은 파일이 많이 쌓이는 곳(캐시, 임시 파일) 정리", (_PCT, "남은 파일 수 {0}")),
    "KubePersistentVolumeErrors": Entry("볼륨 {persistentvolume} 상태가 {phase}", "이 볼륨을 쓰는 파드가 뜨지 못합니다.",
                                        "kubectl describe pv 와 Longhorn 화면에서 볼륨 상태 확인"),
    # 노드 (쿠버네티스)
    "KubeNodeNotReady": Entry("노드가 15분 넘게 준비되지 않음", "이 노드의 파드가 다른 노드로 옮겨지고, 볼륨을 쓰는 파드는 멈출 수 있습니다.",
                              "노드 전원·네트워크와 kubelet 상태(systemctl status kubelet) 확인"),
    "KubeNodeReadinessFlapping": Entry("노드 상태가 자주 바뀜", "파드가 오락가락 옮겨질 수 있습니다.",
                                       "노드 네트워크 링크와 kubelet 로그 확인", (r"changed ([\d.]+) times", "15분에 {0}번 바뀜 (기준 2번)")),
    "KubeNodeUnreachable": Entry("노드에 닿지 않음", "이 노드의 파드가 다른 노드로 옮겨집니다.", "노드 전원·네트워크 확인"),
    "KubeletDown": Entry("kubelet 지표가 모두 보이지 않음", "파드·볼륨 지표가 빠지고 관련 알림이 울리지 않습니다.",
                         "Prometheus 수집 대상 화면에서 kubelet 오류와 노드 상태 확인"),
    "KubeletInstanceUnreachable": Entry("kubelet 에 15분 넘게 닿지 않음", "그 노드의 파드·볼륨 지표가 빠집니다.", "노드 kubelet 상태와 10250 포트 통신 확인"),
    "KubeletPlegDurationHigh": Entry("노드가 파드 상태 변화를 늦게 알아챔", "파드 시작·종료가 늦어집니다.",
                                     "노드의 컨테이너 수·디스크 부하와 containerd 상태 확인", (r"duration of ([\d.]+) seconds", "{0}초 (기준 10초)")),
    "KubeletPodStartUpLatencyHigh": Entry("파드가 뜨는 데 오래 걸림", "배포·재시작이 느립니다.",
                                          "이미지 내려받기와 노드 디스크 부하 확인", (r"latency is ([\d.]+) seconds", "{0}초 (기준 60초)")),
    "KubeletClientCertificateExpiration": Entry("kubelet 클라이언트 인증서가 곧 만료됨", "만료되면 이 노드가 API 서버에 접속하지 못합니다.",
                                                "노드에서 인증서 자동 갱신(rotateCertificates) 확인", (r"expires in (.+?) on cluster", "남은 기간 {0}")),
    "KubeletServerCertificateExpiration": Entry("kubelet 서버 인증서가 곧 만료됨", "만료되면 로그 보기·exec·지표 수집이 실패합니다.",
                                                "노드에서 인증서 갱신과 대기 중인 CSR(kubectl get csr) 확인", (r"expires in (.+?) on cluster", "남은 기간 {0}")),
    "KubeletClientCertificateRenewalErrors": Entry("kubelet 클라이언트 인증서 갱신이 실패함", "만료되면 이 노드가 API 서버에 접속하지 못합니다.",
                                                   "kubelet 로그의 인증서 갱신 오류 확인"),
    "KubeletServerCertificateRenewalErrors": Entry("kubelet 서버 인증서 갱신이 실패함", "만료되면 로그 보기·exec·지표 수집이 실패합니다.",
                                                   "대기 중인 CSR(kubectl get csr) 승인 여부와 kubelet 로그 확인"),
    "KubeletTooManyPods": Entry("파드 수가 한도에 가까움", "이 노드에 새 파드가 더 뜨지 못합니다.", "파드를 다른 노드로 나누거나 끝난 파드 정리"),
    # 노드 (운영체제, node-exporter)
    "NodeFilesystemSpaceFillingUp": Entry("{mountpoint} 디스크가 곧 가득 찰 것으로 보임", "가득 차면 이 노드의 파드가 쫓겨나고 새 파드가 뜨지 못합니다.",
                                          "큰 파일 정리 (안 쓰는 이미지 crictl rmi --prune, 오래된 로그), 볼륨 복제본 위치 확인",
                                          (r"only ([\d.]+)% available", "남은 공간 {0}% (기준 15%, 하루 안에 찰 것으로 보임)")),
    "NodeFilesystemAlmostOutOfSpace": Entry("{mountpoint} 디스크 여유가 거의 없음", "이 노드의 파드가 쫓겨나고 새 파드가 뜨지 못합니다.",
                                            "큰 파일 정리 (안 쓰는 이미지 crictl rmi --prune, 오래된 로그), 볼륨 복제본 위치 확인",
                                            (r"only ([\d.]+)% available", "남은 공간 {0}% (기준 5%)")),
    "NodeFilesystemFilesFillingUp": Entry("{mountpoint} 디스크의 파일 수가 곧 한도", "공간이 남아도 새 파일을 만들지 못합니다.",
                                          "작은 파일이 많이 쌓이는 곳(캐시, 임시 파일) 정리", (r"only ([\d.]+)% available", "남은 파일 수 {0}% (기준 40%, 하루 안에 찰 것으로 보임)")),
    "NodeFilesystemAlmostOutOfFiles": Entry("{mountpoint} 디스크의 파일 수가 거의 한도", "새 파일을 만들지 못합니다.",
                                            "작은 파일이 많이 쌓이는 곳(캐시, 임시 파일) 정리", (r"only ([\d.]+)% available", "남은 파일 수 {0}% (기준 5%)")),
    "NodeMemoryHighUtilization": Entry("메모리 사용량이 높음", "더 차면 파드가 메모리 부족으로 쫓겨나거나 종료됩니다.",
                                       "KubeScope 에서 메모리를 많이 쓰는 파드 확인", (r"currently at ([\d.]+)%", "사용 {0}% (기준 90%)")),
    "NodeMemoryMajorPagesFaults": Entry("메모리가 모자라 디스크에서 다시 읽고 있음", "이 노드의 파드가 느려집니다.",
                                        "메모리를 많이 쓰는 파드 확인, 메모리 한도 조정", (r"currently at ([\d.]+)", "초당 {0}회 (기준 500)")),
    "NodeCPUHighUsage": Entry("CPU 사용량이 높음", "이 노드의 파드가 느려질 수 있습니다.", "KubeScope 에서 CPU 를 많이 쓰는 파드 확인",
                              (r"currently at ([\d.]+)%", "사용 {0}% (기준 90%)")),
    "NodeSystemSaturation": Entry("CPU 대기 작업이 많음 (과부하)", "이 노드의 파드가 느려집니다.",
                                  "CPU 를 많이 쓰는 파드와 디스크 대기 확인", (r"currently at ([\d.]+)", "코어당 부하 {0} (기준 2)")),
    "NodeDiskIOSaturation": Entry("{device} 디스크가 밀려 있음", "디스크를 쓰는 파드(DB, 볼륨)가 느려집니다.",
                                  "디스크를 많이 쓰는 파드와 볼륨 복제 작업 확인", (r"currently at ([\d.]+)", "대기열 {0} (기준 10)")),
    "NodeFileDescriptorLimit": Entry("열린 파일 수가 한도에 가까움", "가득 차면 새 연결·파일 열기가 실패합니다.",
                                     "파일·연결을 많이 여는 프로세스 확인", (r"currently at ([\d.]+)%", "사용 {0}% (기준 70%)")),
    "NodeHighNumberConntrackEntriesUsed": Entry("연결 추적 표가 거의 참", "가득 차면 새 네트워크 연결이 끊깁니다.",
                                                "연결을 많이 만드는 파드 확인, 필요하면 nf_conntrack_max 늘리기", (_PCT + r" of conntrack", "사용 {0} (기준 75%)")),
    "NodeClockNotSynchronising": Entry("시계가 맞춰지지 않음", "시각이 어긋나면 인증서·토큰 검증과 로그 순서가 틀어집니다.",
                                       "노드의 시간 동기화(chronyc tracking) 확인"),
    "NodeClockSkewDetected": Entry("시계가 0.05초 넘게 어긋남", "시각이 어긋나면 인증서·토큰 검증과 로그 순서가 틀어집니다.",
                                   "노드의 시간 동기화(chronyc tracking) 확인"),
    "NodeNetworkReceiveErrs": Entry("{device} 네트워크 수신 오류가 많음", "패킷이 버려져 통신이 느리거나 끊깁니다 (기준 받은 패킷의 1%).",
                                    "케이블·링크 상태(ethtool) 확인"),
    "NodeNetworkTransmitErrs": Entry("{device} 네트워크 송신 오류가 많음", "패킷이 버려져 통신이 느리거나 끊깁니다 (기준 보낸 패킷의 1%).",
                                     "케이블·링크 상태(ethtool) 확인"),
    "NodeNetworkInterfaceFlapping": Entry("{device} 네트워크 링크가 자주 끊겼다 붙음", "노드 사이 통신과 볼륨 복제가 끊깁니다.",
                                          "케이블과 절전 설정(ethtool --show-eee) 확인"),
    "NodeBondingDegraded": Entry("{master} 묶음 네트워크의 일부 링크가 끊김", "남은 링크로만 통신해 대역이 줄었습니다.", "끊긴 링크의 케이블·스위치 확인"),
    "NodeRAIDDegraded": Entry("RAID {device} 디스크가 고장 나 성능 저하 상태", "디스크가 하나 더 고장 나면 데이터를 잃을 수 있습니다.", "고장 난 디스크 교체"),
    "NodeRAIDDiskFailure": Entry("RAID {device} 의 디스크가 고장 남", "여분 디스크가 없으면 데이터가 위험합니다.", "고장 난 디스크 교체"),
    "NodeSystemdServiceCrashlooping": Entry("시스템 서비스 {name} 가 계속 재시작됨", "그 서비스가 하는 일이 끊겼다 붙었다 합니다.",
                                            "노드에서 journalctl -u 로 그 서비스 로그 확인"),
    "NodeSystemdServiceFailed": Entry("시스템 서비스 {name} 가 실패 상태", "그 서비스가 하는 일이 멈췄습니다.", "노드에서 systemctl status 와 journalctl -u 로 확인"),
    "NodeTextFileCollectorScrapeError": Entry("노드 지표 파일을 읽지 못함", "그 파일로 내던 지표가 빠집니다.", "node-exporter 로그와 textfile 디렉터리 확인"),
    # 지표 수집 (Prometheus)
    "TargetDown": Entry("{job} 지표 수집 대상이 응답하지 않음", "이 구성 요소의 지표가 빠져 관련 알림이 울리지 않습니다.",
                        "그 서비스 파드가 떠 있는지, 지표 포트·네트워크 정책 확인", (r"^([\d.]+)%", "응답 없는 대상 {0}% (기준 10%)")),
    "PrometheusBadConfig": Entry("Prometheus 가 새 설정을 읽지 못함", "예전 설정으로 계속 돕니다. 새로 더한 수집 대상·규칙이 빠졌습니다.",
                                 f"{_PROM} 로그 확인 (대개 최근 바꾼 ServiceMonitor·PrometheusRule)"),
    "PrometheusRuleFailures": Entry("알림 규칙 계산이 실패함", "그 규칙의 알림이 울리지 않습니다.",
                                    "Prometheus 화면의 Rules 에서 오류 난 규칙(lastError) 확인", (r"evaluate ([\d.]+) rules", "5분에 {0}개")),
    "PrometheusMissingRuleEvaluations": Entry("알림 규칙 계산을 건너뜀", "그 사이 알림이 늦거나 빠집니다.",
                                              "Prometheus CPU·쿼리 부하와 무거운 규칙 확인", (r"missed ([\d.]+) rule", "5분에 {0}번")),
    "PrometheusNotConnectedToAlertmanagers": Entry("Prometheus 가 알림 전달기를 찾지 못함", "알림이 하나도 오지 않습니다.", f"{_AM} 상태와 서비스 확인"),
    "PrometheusErrorSendingAlertsToAnyAlertmanager": Entry("Prometheus 가 알림 전달기에 알림을 보내지 못함", "알림이 오지 않습니다.",
                                                           f"{_AM} 상태와 네트워크 정책 확인", (r"^([\d.]+)%", "오류 {0}%")),
    "PrometheusErrorSendingAlertsToSomeAlertmanagers": Entry("Prometheus 가 일부 알림 전달기에 알림을 보내지 못함", "알림 일부가 늦거나 빠질 수 있습니다.",
                                                             f"{_AM} 상태 확인", (r"^([\d.]+)%", "오류 {0}% (기준 1%)")),
    "PrometheusNotificationQueueRunningFull": Entry("Prometheus 의 알림 대기열이 곧 가득 참", "알림이 늦거나 빠집니다.", f"{_AM} 응답 속도 확인"),
    "PrometheusNotIngestingSamples": Entry("Prometheus 가 지표를 저장하지 않음", "모든 지표와 알림이 멈춥니다.", f"{_PROM} 로그와 디스크 확인"),
    "PrometheusHighQueryLoad": Entry("Prometheus 조회가 몰림", "대시보드·규칙 계산이 느려집니다 (기준 조회 여유 20% 미만).", "무거운 대시보드·규칙 확인"),
    "PrometheusKubernetesListWatchFailures": Entry("Prometheus 가 수집 대상을 쿠버네티스에서 찾지 못함", "새 파드·서비스의 지표가 수집되지 않을 수 있습니다.",
                                                   "Prometheus 의 RBAC 와 API 서버 상태 확인"),
    "PrometheusSDRefreshFailure": Entry("Prometheus 가 수집 대상 목록을 새로 고치지 못함", "새 파드·서비스의 지표가 수집되지 않을 수 있습니다.", f"{_PROM} 로그 확인"),
    "PrometheusTargetSyncFailure": Entry("잘못된 설정으로 수집 대상 일부를 적용하지 못함", "그 대상의 지표가 빠집니다.",
                                         "최근 바꾼 ServiceMonitor·PodMonitor 확인", (r"^([\d.]+) targets", "{0}개")),
    "PrometheusDuplicateTimestamps": Entry("같은 시각에 값이 겹쳐 버려지는 지표가 있음", "그 지표 일부가 빠집니다.", "같은 대상을 두 번 수집하는 ServiceMonitor 확인",
                                           (r"dropping ([\d.e+-]+) samples", "초당 {0}개")),
    "PrometheusOutOfOrderTimestamps": Entry("순서가 뒤바뀐 지표가 버려짐", "그 지표 일부가 빠집니다.", "지표를 내는 쪽의 시계와 중복 수집 확인",
                                            (r"dropping ([\d.e+-]+) samples", "초당 {0}개")),
    "PrometheusLabelLimitHit": Entry("라벨 제한에 걸려 버려진 수집 대상이 있음", "그 대상의 지표가 빠집니다.", "라벨이 많은 지표를 내는 대상 확인"),
    "PrometheusScrapeBodySizeLimitHit": Entry("응답 크기 제한에 걸려 수집이 실패함", "그 대상의 지표가 빠집니다.", "지표를 너무 많이 내는 대상 확인"),
    "PrometheusScrapeSampleLimitHit": Entry("지표 개수 제한에 걸려 수집이 실패함", "그 대상의 지표가 빠집니다.", "지표를 너무 많이 내는 대상 확인"),
    "PrometheusTargetLimitHit": Entry("수집 대상 수 제한에 걸림", "넘친 대상의 지표가 빠집니다.", "ServiceMonitor 의 대상 수와 target_limit 확인"),
    "PrometheusTSDBCompactionsFailing": Entry("Prometheus 저장소 정리가 실패함", "디스크가 빨리 차고 조회가 느려집니다.", f"{_PROM} 로그와 볼륨 공간 확인"),
    "PrometheusTSDBReloadsFailing": Entry("Prometheus 저장소를 다시 읽지 못함", "지표 일부를 조회하지 못할 수 있습니다.", f"{_PROM} 로그와 볼륨 상태 확인"),
    "PrometheusRemoteStorageFailures": Entry("원격 저장소로 지표를 보내지 못함", "원격 저장소의 지표가 빠집니다.", f"{_PROM} 로그와 원격 저장소 상태 확인",
                                             (r"send ([\d.]+)%", "실패 {0}%")),
    "PrometheusRemoteWriteBehind": Entry("원격 저장소로 보내는 지표가 밀림", "원격 저장소의 지표가 늦습니다.", "원격 저장소 응답 속도 확인",
                                         (r"is ([\d.]+)s behind", "{0}초 밀림")),
    "PrometheusRemoteWriteDesiredShards": Entry("원격 저장소로 보낼 일꾼이 모자람", "원격 저장소의 지표가 늦어질 수 있습니다.", "remote_write 의 max_shards 늘리기"),
    # Prometheus 오퍼레이터
    "PrometheusOperatorNotReady": Entry("Prometheus 오퍼레이터가 준비되지 않음", "새 규칙·수집 대상 변경이 반영되지 않습니다.", f"{_OP} 확인"),
    "PrometheusOperatorRejectedResources": Entry("오퍼레이터가 잘못된 {resource} 를 거부함", "그 규칙·수집 대상은 적용되지 않았습니다.",
                                                 f"{_OP}에서 거부 이유를 보고 최근 바꾼 PrometheusRule·ServiceMonitor 고치기", (r"rejected ([\d.]+) ", "{0}개")),
    "PrometheusOperatorSyncFailed": Entry("오퍼레이터가 {controller} 를 맞추지 못함", "바꾼 설정이 반영되지 않습니다.", f"{_OP} 확인",
                                          (r"reconcile ([\d.]+) objects", "{0}개")),
    "PrometheusOperatorReconcileErrors": Entry("오퍼레이터의 {controller} 처리 오류가 많음", "바꾼 설정이 늦거나 반영되지 않습니다.", f"{_OP} 확인",
                                               (r"^" + _PCT, "실패 {0}")),
    "PrometheusOperatorStatusUpdateErrors": Entry("오퍼레이터가 상태를 기록하지 못함", "kubectl 에 보이는 상태가 틀릴 수 있습니다.", f"{_OP} 확인",
                                                  (r"^" + _PCT, "실패 {0}")),
    "PrometheusOperatorListErrors": Entry("오퍼레이터가 쿠버네티스 객체를 읽지 못함", "바꾼 설정이 반영되지 않습니다.", f"{_OP}와 RBAC 확인"),
    "PrometheusOperatorWatchErrors": Entry("오퍼레이터가 쿠버네티스 변화를 따라가지 못함", "바꾼 설정이 늦게 반영됩니다.", f"{_OP}와 RBAC 확인"),
    "PrometheusOperatorNodeLookupErrors": Entry("오퍼레이터가 노드 주소를 찾지 못함", "kubelet 지표 수집 설정이 틀릴 수 있습니다.", f"{_OP} 확인"),
}


class _Labels(dict):
    def __missing__(self, key: str) -> str:
        return ""


def fill(text: str, labels: dict[str, str]) -> str:
    """제목의 {라벨} 을 채운다. 비면 앞뒤 빈칸을 정리한다."""
    try:
        out = text.format_map(_Labels(labels))
    except (ValueError, IndexError):
        out = text
    return re.sub(r"\s{2,}", " ", out.replace("()", "")).strip()


def value_of(entry: Entry, description: str) -> str:
    """description(영어, 값이 들어간 문장)에서 지금 값을 꺼내 한국어 틀에 넣는다. 못 꺼내면 ""."""
    if not entry.value or not description:
        return ""
    m = re.search(entry.value[0], description)
    if not m:
        return ""
    v = m.group(1).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", v):  # "2.5." 처럼 문장 끝 마침표가 붙으면 숫자로 읽지 않고 그대로 쓴다
        f = float(v)
        v = f"{f:.0f}" if f == int(f) else f"{f:.1f}".rstrip("0").rstrip(".") if f >= 1 else f"{f:.3g}"
    elif re.fullmatch(r"\d+(?:\.\d+)?%", v):
        f = float(v[:-1])
        v = f"{f:.1f}".rstrip("0").rstrip(".") + "%"
    return entry.value[1].format(v)
