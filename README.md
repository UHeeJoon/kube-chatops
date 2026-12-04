# kube-chatops

Slack에서 쿠버네티스 장애와 공격을 조사하고, 사람이 승인하면 조치까지 하는 ChatOps 프로젝트입니다.

AI는 조사와 제안만 합니다. 에이전트가 쓰는 도구는 모두 읽기 전용이고, 클러스터나 저장소를 바꾸는 일은 사람이 버튼으로 승인한 뒤 n8n만 합니다.

## 한 번의 흐름

```mermaid
flowchart LR
  AM[Alertmanager<br/>알림] --> N8N
  U([운영자]) <-->|Slack| GW[chat-gateway]
  KS([KubeScope 채널]) <--> GW
  GW <--> N8N[n8n<br/>워크플로 · 승인 버튼]
  N8N -->|"/route · /jobs"| AG[agent<br/>LangGraph · 작업 대기열]
  AG -->|결과 webhook| N8N
  AG -->|읽기만| MCP[MCP 서버<br/>prometheus · loki · k8s<br/>anomaly · runbook]
  N8N ==>|operator 승인 뒤에만| ACT[재시작 · 증설 · 롤백<br/>격리 파드 삭제 · 정책 PR]
  PL[ml/policy-learn<br/>매일 학습] -->|정책 제안| N8N
```

1. **들어오는 길**: 알림(Alertmanager)이 울리거나, 사람이 Slack에서 봇을 멘션하거나, KubeScope 채널에서 묻습니다. Slack과 KubeScope 쪽 연결은 `chat-gateway`가 맡고, 모두 n8n의 webhook으로 모입니다.
2. **n8n**: 권한을 확인하고(WF-01) 조사를 에이전트의 작업 대기열에 넣습니다(WF-02). 반복된 침해 알림이면 조사보다 먼저 파드를 격리합니다(WF-05).
3. **agent**: Claude가 MCP 도구를 골라 지표·로그·파드 상태·이상 탐지 결과·런북·과거 사건을 읽고 보고서를 씁니다. 비용·호출 수·시간 상한이 코드에 걸려 있습니다.
4. **보고**: 결과가 webhook으로 n8n에 돌아와 Slack 스레드(알림 조사는 KubeScope 채널에도)에 달립니다. 보고서의 조치 제안은 승인 버튼이 됩니다.
5. **조치**: operator가 버튼을 누르면 n8n이 정해진 조치만 실행합니다(WF-03). 재시작은 쿠버네티스 API PATCH, 증설과 롤백은 배포 저장소 커밋입니다. 버튼 값은 에이전트에 등록된 제안 id 하나뿐이고, 한 번만·1시간 안에만 통합니다.

자세한 설계, 측정 결과, 겪은 문제는 [위키](https://github.com/UHeeJoon/kube-chatops/wiki)에 있습니다.

## 디렉터리

| 경로 | 내용 | 언어 |
|---|---|---|
| `services/chat-gateway` | Slack Socket Mode 수신과 글 올리기, KubeScope 채널 연결(질문·버튼 가져오기, 조사 결과 보내기), 감사 기록, 저장소 연결(GitHub 호출을 연결 목록이 허용한 만큼만 대신 함) | Python |
| `services/agent` | LangGraph 에이전트. `/route`(의도 분류), `/jobs`(작업 대기열), `/investigate`, `/incidents`(사건 기록), `/proposals`(승인 제안) | Python |
| `services/mcp-prometheus` | 지표 조회 MCP 서버 (PromQL 범위 검사, 최근 24시간까지) | Python |
| `services/mcp-loki` | 로그 검색 MCP 서버 (로그 24시간, Tetragon 보안 이벤트·WAF 차단 7일까지) | Python |
| `services/mcp-k8s` | 파드, 이벤트, 롤아웃 조회 MCP 서버 | Python |
| `services/mcp-anomaly` | 이상 탐지 모델(KServe) 호출 MCP 서버, 1분마다 판정 지표 | Python |
| `services/mcp-runbook` | 런북과 과거 사건 검색 (RAG, pgvector) | Rust |
| `services/mcp-runbook/runbooks` | 장애 대응 런북 19개. 이미지에 들어가고 서버가 뜰 때 색인한다 | Markdown |
| `services/mcp-common` | Python MCP 서버가 함께 쓰는 패키지 (인증, Host 검사, 결과 자르기, 범위 시험 도구). 이미지는 아니다 | Python |
| `services/mlflow` | MLflow 서버 이미지 (PostgreSQL, S3 드라이버 포함) | |
| `demo/demo-app` | 장애 주입용 앱 (`/chaos/*`) | Python |
| `demo/load-gen` | 부하 생성기 | Python |
| `demo/waf` | demo 앞단 웹 방화벽 이미지 (Caddy + Coraza, 요청 수 제한) | Caddyfile |
| `ml/anomaly-train` | 이상 탐지 학습 파이프라인 단계 (extract → train → evaluate → register) | Python |
| `ml/anomaly-serve` | KServe 커스텀 예측 서버 (MLflow pyfunc 모델) | Python |
| `ml/policy-learn` | Tetragon 기록에서 공격과 평소 실행을 나눠 런타임 차단 정책을 제안 (`python -m policylearn run`) | Python |
| `n8n/build_workflows.py` | n8n 워크플로 생성기. `n8n/workflows/*.json` 은 이 파일이 만든 결과다 (손으로 고치지 않는다) | Python |
| `n8n/test_workflows.js` | 워크플로의 Code 노드를 꺼내 가짜 입력으로 돌리는 시험 | JavaScript |
| `scenarios` | 장애 시나리오와 주입 시각 기록 자리 (아직 비어 있음) | |

## n8n 워크플로

| 번호 | 들어오는 길 | 하는 일 |
|---|---|---|
| WF-01 intake | `/webhook/chat` (chat-gateway) | 권한 확인, 의도 분류(`/route`), 버튼을 종류별로 WF-03·04·06 에 넘김, 사건 기록 조회 |
| WF-02 investigate | WF-01, `/webhook/alert` (Alertmanager), `/webhook/job-result` (agent) | 조사를 대기열에 넣고, 결과가 오면 스레드의 글을 보고서로 바꿈. 승인 버튼마다 제안을 등록 |
| WF-03 actions | `act_`·`sec_` 버튼 | operator 확인 → 격리 파드 삭제, 재시작, 증설·롤백 커밋 |
| WF-04 mlops | `/webhook/mlops` (학습 파이프라인), `mlops_` 버튼 | 학습 결과 카드, 재학습, 모델 승격 |
| WF-05 quarantine | WF-02 가 대상 파드마다 호출 | 파드 하나 격리 (같은 앱의 격리 파드가 3개면 멈춤) |
| WF-06 policy | `/webhook/policy` (`ml/policy-learn`), `policy_` 버튼 | 정책 제안 카드 → operator 승인 → 값 재검사 → 브랜치 `policy/<id>` 와 PR. 머지는 사람이 한다 |
| WF-99 audit | 다른 워크플로가 호출 | 결과와 오류를 chat-gateway `/audit` 로 보내 Loki 에 남김 |

워크플로에는 저장소 이름과 GitHub 토큰이 없습니다. 커밋과 PR 은 `chat-gateway` 의 저장소 연결(`/repos/<연결>/github/...`, 연결 이름 `model`·`workloads`·`policy`)을 거치고, 어느 저장소의 어느 파일을 바로 커밋 또는 PR 로 고칠 수 있는지는 배포 쪽 연결 목록이 정합니다. 인증은 GitHub App(권장) 또는 토큰 하나입니다.

GitHub App 은 `services/chat-gateway/tools/github_app_setup.py` 로 만듭니다 (운영자 PC 에서 한 번, 표준 라이브러리만 씀). 브라우저에서 앱 이름만 확인하면 권한(Contents·Pull requests 쓰기, Metadata 읽기, 웹훅 꺼짐, 비공개)이 정해진 앱이 만들어지고, 앱 ID 와 개인 키는 화면에 찍히지 않고 고른 곳으로 들어갑니다.

```sh
python3 services/chat-gateway/tools/github_app_setup.py --store kubectl --namespace aiops    # Secret chat-gateway-github-app
python3 services/chat-gateway/tools/github_app_setup.py --store vault --vault-addr https://vault.example.com --vault-path secret/kube-chatops/mlops   # vault CLI 없이 HTTP 로, 토큰은 물어봄
python3 services/chat-gateway/tools/github_app_setup.py --app-id 123456 --key-file ./app.pem --store ...   # 이미 만든 앱의 키를 넣기만
python3 services/chat-gateway/tools/github_app_setup.py --store files --out ./github-app     # 파일로 받아 직접 옮김
```

Vault 에 넣을 때는 앱을 만들기 전에 Vault 에 닿는지와 토큰이 그 경로에 쓸 수 있는지를 먼저 봅니다. Vault 가 SSO 프록시(예: Cloudflare Access) 뒤에 있으면 스크립트가 닿지 못하므로 `kubectl port-forward svc/vault 8200` 으로 열고 `--vault-addr http://127.0.0.1:8200` 을 줍니다.

끝나면 앱 설치 화면이 열립니다. 연결 목록에 있는 저장소만 골라 설치하고 `chat-gateway` 를 다시 띄우면 로그의 `auth` 가 `app` 으로 바뀝니다. 이 일을 `chat-gateway` 가 직접 하지 않는 것은 일부러입니다: 게이트웨이는 클러스터 API 권한도 바깥에서 들어오는 길도 없는 채로 둡니다.

워크플로를 고칠 때는 `n8n/build_workflows.py` 를 고치고 `python3 n8n/build_workflows.py` 로 JSON 을 다시 만듭니다. CI 가 생성 결과와 커밋된 JSON 이 같은지, `node n8n/test_workflows.js n8n/workflows` 가 통과하는지 봅니다.

## 런타임 보호와 정책 제안

런타임 차단 정책(Tetragon TracingPolicy)은 이 저장소가 아니라 플랫폼 저장소에 있고, 네임스페이스가 아니라 파드 라벨 `kube-chatops.io/runtime-guard: enforce | audit` 로 대상을 고릅니다. 이 저장소가 맡는 부분은 두 가지입니다.

- `ml/policy-learn`: Loki 의 Tetragon 기록(7일)과 MinIO 에 날짜별로 쌓아 둔 기록(28일)을 읽어, 정해진 틀 3개(`label-enforce`, `exec-deny`, `path-delete-deny`) 안에서만 정책을 제안합니다. 지난 기록에 걸어 평소 실행이 0건일 때만 냅니다.
- WF-06: 제안을 Slack 카드로 보여 주고, operator 가 승인하면 버튼 값을 다시 검사한 뒤 틀에서 YAML 을 만들어 PR 을 올립니다. 승인과 무시는 MLflow 등록 모델 `tetragon-policy` 의 태그에 남아 같은 제안이 다시 나오지 않습니다.

## 배포

이 저장소는 코드와 이미지 빌드만 담당합니다. 쿠버네티스 매니페스트는 별도 배포 저장소 [`UHeeJoon/kube-chatops-deploy`](https://github.com/UHeeJoon/kube-chatops-deploy)에 둡니다.

```
main push → GitHub Actions: 시험(test.yml) 통과 → 바뀐 서비스만 빌드 → ghcr.io 푸시 → cosign 서명 → 배포 저장소에 digest bump
```

- 서비스는 Dockerfile 이 있는 `services/*`, `demo/*`, `ml/*` 폴더이고, 이미지 이름은 폴더 이름입니다.
- `test.yml` 은 비밀 값 검사(gitleaks), ruff, 학습·서빙·정책 제안 시험, MCP 서버 범위 시험, chat-gateway 단위 시험, mcp-runbook 단위 테스트, n8n 워크플로 시험, 에이전트 시험(작업 대기열은 실제 Postgres)을 돌립니다.

플랫폼(Argo CD, Vault, 모니터링, Tetragon 정책)은 [`UHeeJoon/homelab`](https://github.com/UHeeJoon/homelab)에서 관리합니다.
비밀 값은 Vault `secret/kube-chatops/*`에 두고 External Secrets로 주입합니다. 이 저장소에는 비밀 값을 두지 않습니다.
