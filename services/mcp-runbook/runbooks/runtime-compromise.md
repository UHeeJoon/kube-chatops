# 웹셸, 파일 변조, 실행 파일 투하, 권한 상승 (런타임 차단과 격리)

관련 알림: `DemoWebshellBlocked`, `DemoWebshellRepeated`, `DemoFileTamperBlocked`, `DemoCompromiseBlocked`, `RuntimeSessionCritical`.

## 증상

- Tetragon 이 커널에서 프로세스를 종료(SIGKILL)하거나 호출을 실패(EPERM)시켰다.
  - `webshell-block`: 웹 서버 프로세스가 프로그램을 실행하려 했다.
  - `webroot-tamper-block`: 웹 서버가 웹 루트나 시스템 경로에 파일을 쓰려 했다.
  - `dropper-block`: `/tmp` 같은 임시 경로나 웹 루트의 파일을 실행하려 했다.
  - `privesc-block`: `su`, `sudo` 실행 또는 setuid 비트 설정.
- `DemoCompromiseBlocked`, `DemoWebshellRepeated` 는 그 파드를 자동으로 격리한다 (라벨을 떼어 서비스에서 빼고 모든 통신 차단). 새 파드가 대신 뜬다.

## 확인

- 무엇을 하려 했나: mcp-observe `security_events` 도구. 파드별 시도 횟수, 처음·마지막 시각, 대상 파일(target), 조치(action)가 나온다.
- 어떻게 들어왔나: 같은 시간대의 `waf_blocks` 와 앱 접근 로그. WAF 를 통과한 요청이 있는지 본다.
- 다른 파드로 번졌나: 같은 워크로드의 다른 파드, 네트워크 흐름 알림(`DemoFlowPolicyDenied`, `DemoPortScan`).
- 격리됐나: 파드에 `security.kube-chatops/quarantine=true` 라벨이 있는지.

에이전트가 조사를 시작할 때 미리 실행하는 조회 (도구 이름과 인자, 한 줄에 하나):

```checks
loki__security_events {"minutes": 30}
loki__waf_blocks {"minutes": 30}
k8s__get_pod_status {"namespace": "demo"}
```

## 판단

- 실행·쓰기 시도가 있었다는 것은 요청 단계 방어를 넘어 앱 안에서 코드가 돌았다는 뜻이다. 차단됐어도 그 파드는 침해된 것으로 본다.
- 한 번이면 취약점 탐색, 반복이면 실제 공격이다.

## 조치

- 격리된 파드는 증거다. 아래 "증거 보관" 을 한 뒤 사람이 Slack 의 [격리 파드 삭제] 버튼으로 지운다.
- 들어온 경로(취약한 엔드포인트)를 찾아 막지 않으면 새 파드도 같은 공격을 받는다. 보고서에 진입 요청을 적는다.
- 이미지를 다시 빌드해 배포해야 하는지 (취약한 의존성) 사람에게 넘긴다.

## 위험 세션 격리 버튼 (`RuntimeSessionCritical`)

- 런타임 이상 판단(runtime-judge)이 파드 안 세션의 위험도를 0.8 이상으로 본 알림이다. 점수는 통계 판단이라 자동으로 격리하지 않는다. 막힌 실행이 없는 처음 보는 공격도 여기로 온다.
- 카드에 [격리] 버튼이 붙는 때: 세션 파드에 보호 라벨(`kube-chatops.io/runtime-guard: enforce|audit`)이 있고, 시험용 파드(`security_test=true`)면 정기 시험 공격(attack-runner 마지막 실행 20분 안)이 아닐 때. 알림 규칙이 라벨 값과 지표 조회만으로 정하고(주석 `quarantine_offer`), 조사 보고서의 격리 권고로는 붙지 않는다. 붙지 않으면 할 일 줄에 이유가 있다 ("보호 라벨이 없어 격리 버튼 없음", "정기 시험 공격 시간이라 격리 버튼 없음").
- 누를지 판단하는 기준 (operator 만 누를 수 있다):
  - 누른다: 스레드의 조사 결과와 KubeScope 보안 사건 경과(세션 명령)에서 웹 요청으로 띄운 셸, 비밀 읽기, 숨긴 명령 실행(base64), 역방향 셸, 기록 지우기처럼 앱이 하지 않는 일이 보인다. 그 세션이 지금도 이어지고 있다.
  - 누르지 않는다: 사람이 디버깅·점검으로 들어간 셸(누가 했는지 KubeScope 터미널·감사 로그로 확인), 정상 배포 작업. 이런 행동이 되풀이되면 배포 저장소 `mlops/runtime-judge/normal.yaml` 에 정상으로 표시한다.
  - 모르겠으면 누른다. 격리는 파드를 지우지 않고 통신만 끊으며, 새 파드가 서비스를 맡는다. 오탐이면 아래 "오탐일 때" 대로 격리 파드를 지우면 끝이다.
- 누르면 n8n 이 파드를 다시 조회해 확인한 뒤 자동 격리와 같은 방식(앱마다 3개 상한, 라벨을 떼어 통신 차단, 원래 라벨·시각·이유·누른 사람을 어노테이션으로)으로 격리한다. 이미 없거나, 이미 격리됐거나, 보호 라벨이 없거나, 조치 계정의 권한이 없는 네임스페이스면 격리하지 않고 이유를 카드에 적는다. 다시 누를 수 없다.
- 격리 뒤: 스레드에 [격리 파드 지우기] 가 온다. 아래 "증거 보관" 을 한 뒤 지운다.
- 사람이 격리한 세션(격리 앞 60분의 셸과 그 자식 실행)은 다음 정책 제안 학습(매일 04:00 KST)의 공격 사례가 된다. 카드에 "사람이 격리한 세션 1건 (@사용자, 시각)" 으로 나오고, 승인하면 같은 행동을 다음에는 커널이 막는다.

## 증거 보관 (지우기 전에)

- 자동으로 남는 것: 삭제 버튼을 누르면 지우기 직전에 이미지 digest, 노드, 시작 시각, 재시작 횟수, 소유자(ReplicaSet), 격리 기록 어노테이션이 감사 로그(Loki, `audit=true`)에 남는다. 컨테이너 로그와 Tetragon 이벤트도 Loki 에 7일 남는다.
- 파드 안의 파일은 지우면 사라진다. 투하된 파일이나 바뀐 웹 루트가 필요하면 먼저 떠 둔다 (operator 가 직접, 격리된 파드는 네트워크가 막혀 있어도 API 서버를 통한 exec 는 된다):
  - `kubectl -n <ns> get pod <pod> -o yaml > pod.yaml`
  - `kubectl -n <ns> logs <pod> --all-containers --previous` (재시작했으면 이전 것도)
  - `kubectl -n <ns> exec <pod> -- tar czf - /tmp <웹 루트> > files.tgz` (이미지에 tar 가 없으면 `kubectl cp` 도 안 된다. 그때는 `kubectl debug` 로 임시 컨테이너를 붙인다)
- 7일보다 오래 남겨야 하면 이 파일들을 클러스터 밖에 보관한다.

## 오탐일 때 (격리 해제)

- 격리를 풀려고 라벨을 손으로 되돌리지 않는다. 격리하는 순간 Deployment 가 대신할 새 파드를 이미 띄웠기 때문에, 라벨을 되돌리면 ReplicaSet 의 파드가 하나 넘쳐 컨트롤러가 아무 파드나 하나 지운다 (멀쩡한 새 파드일 수 있다).
- 서비스는 새 파드가 이미 맡고 있으므로 해제할 것이 없다. 오탐임을 확인했으면 격리된 파드를 [격리 파드 삭제] 로 지우면 끝이다.
- 같은 오탐이 되풀이되면 원인이 된 Tetragon 정책(배포 저장소 `demo/security/tracingpolicy.yaml` 의 `webshell-block`, `demo/security/runtime-policies.yaml` 의 나머지 셋)이나 알림 규칙을 고친다. 고치기 전까지는 자동 격리가 계속되고, 격리 상한(3개)에 걸리면 자동 격리가 멈춘다.
- 꼭 그 파드를 다시 서비스에 넣어야 한다면: 먼저 Deployment 의 replicas 를 1 줄인 뒤 원래 라벨(어노테이션 `security.kube-chatops/original-labels`)을 되돌리고 replicas 를 원래대로 한다. 격리 정책 때문에 조치 계정(n8n)은 이것을 할 수 없고 사람이 한다.

## 사람이 디버깅할 때 (오탐 격리 피하기)

- demo 의 파드에서 `/tmp`, `/dev/shm`, `/var/tmp`, `/run`, 웹 루트(`/var/www`)에 있는 파일을 실행하면 `dropper-block` 이 한 번만 걸려도 그 파드가 격리된다. `kubectl exec` 로 도구를 복사해 실행해도 똑같이 걸린다 (정책은 누가 실행했는지 구분하지 않는다. 구분하면 그 길이 우회로가 된다).
- 도구가 필요하면 파일을 복사하지 말고 임시 컨테이너를 붙인다: `kubectl -n demo debug -it <pod> --image=<digest 로 고정한 이미지> --target=<컨테이너>`. 이미지 안의 `/bin`, `/usr/bin` 에 있는 프로그램은 이 정책에 걸리지 않는다.
- 다만 파드 라벨이 `kube-chatops.io/runtime-guard: enforce` 인 워크로드(지금 demo-app, load-gen, waf)에서는 경로와 상관없이 내려받기·정찰·원격 접속 도구(`curl`, `wget`, `nc`, `nmap`, `ssh` 등)와 패키지 설치(`apt`, `apk`, `pip`, `npm` 등) 실행이 종료된다 (클러스터 정책 `runtime-guard-recon-block`, `runtime-guard-pkg-block`, 알림 `RuntimeGuardBlocked`). 이 정책은 그 프로세스만 종료하고 파드를 격리하지 않는다. 셸은 막지 않는다. 대상을 파드 라벨로 고르므로 임시 컨테이너에서 실행해도 같은 파드의 실행으로 걸릴 수 있다. 이 알림의 확인과 판단은 `runtime-guard-blocked.md` 에 있다.
- 그래도 격리됐다면 위의 "오탐일 때" 절차를 따른다 (라벨을 되돌리지 않는다).

