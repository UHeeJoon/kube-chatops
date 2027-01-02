# kube-chatops

[![최신 릴리스](https://img.shields.io/github/v/release/UHeeJoon/kube-chatops?label=%EB%A6%B4%EB%A6%AC%EC%8A%A4)](https://github.com/UHeeJoon/kube-chatops/releases) [![소개 사이트](https://img.shields.io/badge/%EC%86%8C%EA%B0%9C-%EC%82%AC%EC%9D%B4%ED%8A%B8-16875a)](https://uheejoon.github.io/kube-chatops/) [![위키](https://img.shields.io/badge/%EC%9C%84%ED%82%A4-%EB%AC%B8%EC%84%9C-blue)](https://github.com/UHeeJoon/kube-chatops/wiki)

[English](README.en.md)

Slack 에서 쿠버네티스 장애와 공격을 조사하고, 사람이 승인하면 조치까지 하는 ChatOps 입니다. 조회용 MCP 서버만 따로 쓸 수도 있습니다. [소개 사이트](https://uheejoon.github.io/kube-chatops/)에서 승인 흐름을 눌러 볼 수 있습니다.

AI 는 조사와 제안만 합니다.

- 에이전트가 조사에 쓰는 도구는 모두 읽기 전용입니다.
- 재시작, 증설, 롤백 같은 조치는 사람이 버튼으로 승인한 뒤 n8n 만 실행합니다.
- 설정이나 코드의 수정안은 에이전트가 저장소의 `fix/` 브랜치에만 씁니다. PR 을 올릴지, 병합할지는 사람이 정합니다.

## 설치

쿠버네티스 1.30 이상, Helm 3.8 이상이 필요합니다. 두 가지로 쓸 수 있습니다.

| 형태 | 뜨는 것 | 필요한 것 |
|---|---|---|
| **조회용 MCP 서버만** | `mcp-observe` 하나 | 없음 (Prometheus, Loki 는 있으면 연결) |
| **Slack ChatOps** | 위 + 에이전트, Slack 게이트웨이, 런북 검색, n8n, PostgreSQL | Slack 앱, Claude API 키, 메모리 약 3 GiB |

### 조회용 MCP 서버

Claude Code 같은 MCP 클라이언트에서 파드 상태, 이벤트, 롤아웃, PromQL, 로그를 읽습니다. 적은 네임스페이스에만 읽기 Role 이 생기고, Secret 과 ConfigMap 은 읽지 않습니다.

```sh
helm install kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n shop
```

이대로 설치하면 `shop` 네임스페이스를 보고, `monitoring` 네임스페이스에서 Prometheus 와 Loki 를 찾아 연결합니다. 여러 곳을 보려면 `--set 'observe.namespaces={shop,payments}'` 를 더합니다.

설치가 끝나면 `port-forward` 와 `claude mcp add` 명령이 화면에 나옵니다. 저장소를 받아 `helm install kc charts/kube-chatops` 로도 설치할 수 있습니다.

### Slack ChatOps

1. [`docs/slack-app-manifest.yaml`](docs/slack-app-manifest.yaml) 로 Slack 앱을 만들고 앱 토큰(`xapp-`)과 봇 토큰(`xoxb-`)을 받습니다. 알림을 올릴 채널에 봇을 초대합니다.
2. 값 파일을 씁니다. 꼭 적을 것은 채널과 승인할 사람뿐입니다.

   ```yaml
   chatops:
     enabled: true
   slack:
     alertChannel: C0123456789
     operators: [U0123456789]     # 조사와 조치 승인
   observe:
     namespaces: [shop, payments]
   ```

   나머지는 기본값으로 돕니다 (Claude API 하루 5달러까지, 조치 없이 조사와 제안만). 필요할 때 더할 것은 두 가지입니다: 재시작을 허용할 `actions.namespaces`, 서비스와 지표를 설명해 조사를 정확하게 하는 `agent.siteNotes`.

3. 토큰을 넣어 설치합니다.

   ```sh
   helm install kc oci://ghcr.io/uheejoon/kube-chatops/charts/kube-chatops -n chatops --create-namespace -f values.yaml \
     --set secrets.anthropicApiKey="$ANTHROPIC_API_KEY" --set secrets.slackAppToken="$SLACK_APP_TOKEN" --set secrets.slackBotToken="$SLACK_BOT_TOKEN"
   ```

4. 화면에 나온 안내대로 n8n 관리자 계정을 만들고, Alertmanager 에 webhook 을 더합니다. n8n 은 **처음 연 사람이 관리자**가 되므로 바로 만들어 둡니다.
5. `actions.namespaces` 를 적었다면, 재시작을 허용할 Deployment 에 `kube-chatops.io/actions: "restart"` 어노테이션을 붙입니다. 이 표시가 없는 것은 API 서버의 승인 정책이 거절합니다.

### 무엇을 볼지 정하는 값

바꾸지 않아도 됩니다. 범위를 넓히거나 좁힐 때만 씁니다.

| 값 | 정하는 것 | 비우면 |
|---|---|---|
| `observe.namespaces` | 조사할 수 있는 네임스페이스. `[shop, payments]` 처럼 여러 개를 적으면 모두 봄 | 설치한 네임스페이스 (`demo.enabled` 를 켰으면 demo) |
| `agent.namespaces` | 알림 조사와, KubeScope 를 연결하지 않은 Slack 사용자의 범위. 위 목록 안에서 좁힘 | 위 목록 전부 |
| `alerts.namespaces` | 받아서 조사할 알림의 네임스페이스. 라벨이 없는 알림은 항상 받음 | 모두 받음 |
| `observe.alertNamespaces` | 울린 알림의 목록만 더 볼 곳 | 없음 |
| `observe.allowedMetricPrefixes` | 네임스페이스와 상관없이 볼 지표 | 없음 (기본값은 노드 지표) |
| `demo.enabled` | 장애를 내 볼 수 있는 연습용 앱. `true` 면 설치하고 조사할 곳에 더함 | `false`: 설치하지 않고 보지도 않음 |

모든 값과 설명은 [`charts/kube-chatops/values.yaml`](charts/kube-chatops/values.yaml) 에 있습니다.

### Secret 을 직접 만들 때

Argo CD 처럼 `helm template` 으로 배포하면 차트가 앞서 만든 무작위 토큰을 읽지 못해 배포할 때마다 바뀝니다. Secret 을 직접 만들고 `secrets.existingSecret` 에 이름을 적습니다.

| 키 | 내용 |
|---|---|
| `MCP_TOKEN` | MCP 서버의 Bearer 토큰 (조회 서버만 쓸 때는 이것만) |
| `ANTHROPIC_API_KEY`, `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN` | 바깥 서비스 토큰 |
| `AGENT_API_TOKEN`, `GATEWAY_API_TOKEN`, `CHAT_WEBHOOK_TOKEN`, `ALERT_WEBHOOK_TOKEN`, `RUNBOOK_TOKEN` | 서비스끼리 쓰는 토큰. 32자 이상, 서로 다르게 |
| `N8N_ENCRYPTION_KEY` | n8n 이 자격 증명을 암호화하는 키. 바꾸면 저장된 것을 못 읽음 |
| `POSTGRES_PASSWORD`, `N8N_DB_PASSWORD`, `AGENT_DB_PASSWORD`, `RAG_DB_PASSWORD` | DB 비밀번호 |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` | 증설, 롤백 커밋을 쓸 때 (`github.connections`) |
| `KUBESCOPE_MCP_TOKEN` | KubeScope 를 연결할 때 |

### 알아 둘 것

- 조사할 때 파드 상태, 이벤트, 로그, 지표가 **Claude API 로 나갑니다.** 로그에 개인정보나 비밀 값이 있으면 먼저 가려야 합니다.
- 봇의 글과 화면 문구는 한국어입니다.
- 이상 탐지 모델, 정책 제안 학습, 런타임 이상 판단, 수정안 PR 만들기는 차트에 없습니다. 아래 구조 설명에는 있지만 이 저장소의 운영 환경에서만 돕니다.
- 증설과 롤백은 배포 저장소에 커밋하는 방식이라 GitHub App 과 저장소 연결이 필요합니다.
- n8n 은 [Sustainable Use License](https://docs.n8n.io/sustainable-use-license/) 를 따릅니다. 사내에서 쓰는 것은 되지만, 남에게 파는 서비스에 넣으려면 조건을 확인해야 합니다.

## 구조

[위키](https://github.com/UHeeJoon/kube-chatops/wiki)에 기능마다 만든 배경, 동작 그림, 측정 결과, 겪은 문제를 정리해 두었습니다.

[에이전트](https://github.com/UHeeJoon/kube-chatops/wiki/에이전트) · [MCP 서버](https://github.com/UHeeJoon/kube-chatops/wiki/MCP-서버) · [알림 글 형식](https://github.com/UHeeJoon/kube-chatops/wiki/알림-글-형식) · [보안 탐지와 차단](https://github.com/UHeeJoon/kube-chatops/wiki/보안-탐지와-차단) · [런타임 이상 판단](https://github.com/UHeeJoon/kube-chatops/wiki/런타임-이상-판단) · [조치 승인과 방어](https://github.com/UHeeJoon/kube-chatops/wiki/조치-승인과-방어) · [정책 제안 학습](https://github.com/UHeeJoon/kube-chatops/wiki/정책-제안-학습) · [이상 탐지 모델](https://github.com/UHeeJoon/kube-chatops/wiki/이상-탐지-모델) · [LLM 비용 최적화](https://github.com/UHeeJoon/kube-chatops/wiki/LLM-비용-최적화) · [진행 기록](https://github.com/UHeeJoon/kube-chatops/wiki/진행-기록)

### 한 번의 흐름

```mermaid
flowchart LR
  AM[Alertmanager<br/>알림] -->|demo·보안| N8N
  AM -->|플랫폼| GW
  U([운영자]) <-->|Slack| GW[chat-gateway]
  KS([KubeScope 채널]) <--> GW
  GW <--> N8N[n8n<br/>워크플로 · 승인 버튼]
  N8N -->|"/route · /jobs"| AG[agent<br/>LangGraph · 작업 대기열]
  AG -->|결과 webhook| N8N
  AG -->|읽기만| MCP[MCP 서버<br/>observe: k8s · prometheus · loki<br/>anomaly · runbook]
  N8N ==>|operator 승인 뒤에만| ACT[재시작 · 증설 · 롤백<br/>격리 파드 삭제 · 정책 PR]
  AG -->|수정안: fix/ 브랜치만| GW
  GW -->|GitHub App| GH[(GitHub)]
  PL[ml/policy-learn<br/>매일 학습] -->|정책 제안| N8N
  RJ[runtime-judge<br/>1분마다 세션 판단] -->|위험도 지표 → 알림 규칙| AM
```

1. **들어오는 길**: 알림(Alertmanager)이 울리거나, 사람이 Slack 에서 봇을 멘션하거나, KubeScope 채널에서 묻습니다. Slack 과 KubeScope 쪽 연결은 게이트웨이(`chat-gateway-rs`)가 맡고, 모두 n8n 의 webhook 으로 모입니다. 스레드 안에서 멘션하면 게이트웨이가 그 스레드의 앞 글(알림 카드, 보고, 사람의 글. 최근 30개, 8천 자)을 읽어 함께 넘깁니다. 에이전트가 처음 맡는 스레드에서도 "그 파드는?" 같은 이어 묻기를 알아듣습니다. 사람 이름과 ID 는 넘기지 않습니다.
2. **n8n**: 권한을 확인하고(WF-01) 조사를 에이전트의 작업 대기열에 넣습니다(WF-02). 반복된 침해 알림이면 조사보다 먼저 파드를 격리합니다(WF-05).
3. **agent**: Claude 가 MCP 도구를 골라 지표·로그·파드 상태·이상 탐지 결과·런북·과거 사건을 읽고 보고서를 씁니다. 비용·호출 수·시간 상한이 코드에 걸려 있습니다.
4. **보고**: 결과가 webhook 으로 n8n 에 돌아와, 알림 글 스레드의 "조사 중" 글이 보고서로 바뀝니다(알림 조사는 KubeScope 채널에도). 보고서의 조치 제안은 승인 버튼이 됩니다. 플랫폼 알림(노드·스토리지·Argo CD 등)은 조사 없이 chat-gateway 가 바로 올리고, 해소되면 원래 글을 고칩니다.
5. **조치**: operator 가 버튼을 누르면 n8n 이 정해진 조치만 실행합니다(WF-03). 재시작은 쿠버네티스 API PATCH, 증설과 롤백은 배포 저장소 커밋입니다. 버튼 값은 에이전트에 등록된 제안 id 하나뿐이고, 한 번만, 1시간 안에만 통합니다.
6. **수정안**: 원인이 설정이나 코드라면 보고서에 [수정안 만들기] 가 붙습니다(WF-07). 에이전트가 원인 파일을 찾아 `fix/` 브랜치에 고치고, 검사(허용 필드, 렌더 비교, 서버 dry-run, 저장소 CI)를 통과하지 못하면 이유를 넣어 최대 3번 다시 씁니다. 사람이 [PR 올리기] 를 누르면 PR 이 올라가고, 병합된 뒤에는 지표로 나아졌는지 확인합니다. KubeScope 를 함께 쓰면 진행 글이 채널 스레드에 들어가고, 수정안마다 바뀌는 줄·상태 기록·만든 사람·PR 을 KubeScope 의 수정안 화면에서 한 번에 봅니다. PR 을 올리기 전에는 그 화면에서 초대한 사람들과 댓글로 논의하고, 고른 댓글로 초안을 다시 쓰게 할 수 있습니다(다섯 번까지, 검사를 통과하지 못하면 앞 초안 유지).

## 디렉터리

| 경로 | 내용 | 언어 |
|---|---|---|
| `services/chat-gateway-rs` | Slack Socket Mode 수신과 글 올리기(색 띠 레이아웃), 플랫폼 알림 받기(`/alerts/platform`), n8n 이 재시작하는 동안 멘션·버튼을 90초까지 다시 넘기기, KubeScope 채널 연결(질문·버튼 가져오기, 조사 결과와 스레드 답글 보내기, 수정안을 수정안 화면으로), 감사 기록, 저장소 연결(GitHub 호출을 연결 목록이 허용한 만큼만 대신 함. 에이전트에는 `fix/` 브랜치만) | Rust |
| `services/chat-gateway` | 예전 Python 게이트웨이. 배포하지 않고, GitHub App 을 만드는 `tools/github_app_setup.py` 만 씁니다 | Python |
| `services/agent` | LangGraph 에이전트. `/route`(의도 분류), `/jobs`(작업 대기열), `/investigate`, `/incidents`(사건 기록), `/proposals`(승인 제안), `/fixes`(수정안 루프) | Python |
| `services/mcp-observe` | 쿠버네티스(파드·이벤트·롤아웃), Prometheus(PromQL 범위 검사, 최근 24시간까지), Loki(로그 24시간, Tetragon 보안 이벤트·WAF 차단 7일까지) 조회 MCP 서버. 엔드포인트 `/k8s/mcp`·`/prometheus/mcp`·`/loki/mcp` | Rust |
| `services/mcp-anomaly` | 이상 탐지 모델(KServe) 호출 MCP 서버, 1분마다 판정 지표. 대상 앱은 `ANOMALY_NAMESPACE`·`ANOMALY_CONTAINER` 로 정한다 (기본 demo 앱) | Python |
| `services/mcp-runbook` | 런북과 과거 사건 검색 (RAG, pgvector) | Rust |
| `services/mcp-runbook/runbooks` | 장애 대응 런북 20개. 이미지에 들어가고 서버가 뜰 때 색인한다 | Markdown |
| `services/mcp-common` | Python MCP 서버(mcp-anomaly)가 함께 쓰는 패키지 (인증, Host 검사, 결과 자르기, 범위 시험 도구). 이미지는 아니다 | Python |
| `services/mlflow` | MLflow 서버 이미지 (PostgreSQL, S3 드라이버 포함) | |
| `demo/demo-app` | 장애 주입용 앱 (`/chaos/*`) | Python |
| `demo/load-gen` | 부하 생성기 | Python |
| `demo/waf` | demo 앞단 웹 방화벽 이미지 (Caddy + Coraza, 요청 수 제한) | Caddyfile |
| `ml/anomaly-train` | 이상 탐지 학습 파이프라인 단계 (extract → train → evaluate → register). 대상 앱 설정은 `mcp-anomaly` 와 같은 값을 쓴다. 정답은 장애 주입 지표 `demo_chaos_active` 에서 읽는다 | Python |
| `ml/anomaly-serve` | KServe 커스텀 예측 서버 (MLflow pyfunc 모델) | Python |
| `ml/policy-learn` | Tetragon 기록에서 공격과 평소 실행을 나눠 런타임 차단 정책을 제안 (`python -m policylearn run`), 런타임 이상 판단 서비스 (`python -m policylearn judge`) | Python |
| `n8n/build_workflows.py` | n8n 워크플로 생성기. `n8n/workflows/*.json` 은 이 파일이 만든 결과다 (손으로 고치지 않는다) | Python |
| `n8n/test_workflows.js` | 워크플로의 Code 노드를 꺼내 가짜 입력으로 돌리는 시험 | JavaScript |
| `charts/kube-chatops` | Helm 차트. 런북 8개(쿠버네티스 기본 알림용)와 설치 시험 포함 | YAML |
| `site` | 소개 사이트 (Astro Starlight). main 에 병합되면 GitHub Pages 에 올라감 | MDX |
| `n8n/render.py` | 워크플로의 자리표시자(주소, 역할)를 설치 값으로 채움. 차트를 쓰지 않을 때 | Python |
| `scenarios` | 장애 시나리오와 주입 시각 기록 자리 (아직 비어 있음) | |

## n8n 워크플로

| 번호 | 들어오는 길 | 하는 일 |
|---|---|---|
| WF-01 intake | `/webhook/chat` (chat-gateway) | 권한 확인, 의도 분류(`/route`), 버튼을 종류별로 WF-03·04·06 에 넘김, 사건 기록 조회 |
| WF-02 investigate | WF-01, `/webhook/alert` (Alertmanager), `/webhook/job-result` (agent) | 조사를 대기열에 넣고, 결과가 오면 스레드의 글을 보고서로 바꿈. 승인 버튼마다 제안을 등록 |
| WF-03 actions | `act_`·`sec_` 버튼 | operator 확인 → 격리 파드 삭제, 재시작, 증설·롤백 커밋 |
| WF-04 mlops | `/webhook/mlops` (학습 파이프라인), `mlops_` 버튼 | 학습 결과 카드, 재학습, 모델 승격 |
| WF-05 quarantine | WF-02 가 대상 파드마다 호출 | 파드 하나 격리 (같은 앱의 격리 파드가 3개면 멈춤) |
| WF-06 policy | `/webhook/policy` (`ml/policy-learn`), `policy_` 버튼 | 정책 제안 카드 → operator 승인 → 값 재검사 → 브랜치 `policy/<id>` 와 PR. 병합은 사람이 한다 |
| WF-07 fix | `fix_make`·`act_fix_*` 버튼, `/webhook/fix-event` (agent) | 수정안 만들기, 진행 글 고치기와 diff, [PR 올리기]·[버리기]·[다시 만들기]·[되돌리기]. operator 만, Slack 과 KubeScope 채널에서. 댓글로 다시 쓰기는 KubeScope 에서만. 상태가 바뀔 때마다 수정안 한 줄을 KubeScope 수정안 화면으로 |
| WF-99 audit | 다른 워크플로가 호출 | 결과와 오류를 chat-gateway `/audit` 로 보내 Loki 에 남김 |

워크플로에는 저장소 이름과 GitHub 토큰이 없습니다. 커밋과 PR 은 게이트웨이의 저장소 연결(`/repos/<연결>/github/...`, 연결 이름 `model`·`workloads`·`policy`)을 거치고, 어느 저장소의 어느 파일을 바로 커밋 또는 PR 로 고칠 수 있는지는 배포 쪽 연결 목록이 정합니다. 에이전트의 수정안은 연결 목록에서 `role` 을 준 연결에만, `fix/` 브랜치로만 씁니다. 인증은 GitHub App(권장) 또는 토큰 하나입니다.

GitHub App 은 `services/chat-gateway/tools/github_app_setup.py` 로 만듭니다 (운영자 PC 에서 한 번, 표준 라이브러리만 씀). 브라우저에서 앱 이름만 확인하면 권한(Contents·Pull requests 쓰기, Metadata 읽기, 웹훅 꺼짐, 비공개)이 정해진 앱이 만들어지고, 앱 ID 와 개인 키는 화면에 찍히지 않고 고른 곳으로 들어갑니다.

```sh
python3 services/chat-gateway/tools/github_app_setup.py --store kubectl --namespace aiops    # Secret chat-gateway-github-app
python3 services/chat-gateway/tools/github_app_setup.py --store vault --vault-addr https://vault.example.com --vault-path secret/kube-chatops/mlops   # vault CLI 없이 HTTP 로, 토큰은 물어봄
python3 services/chat-gateway/tools/github_app_setup.py --app-id 123456 --key-file ./app.pem --store ...   # 이미 만든 앱의 키를 넣기만
python3 services/chat-gateway/tools/github_app_setup.py --store files --out ./github-app     # 파일로 받아 직접 옮김
```

Vault 에 넣을 때는 앱을 만들기 전에 Vault 에 닿는지와 토큰이 그 경로에 쓸 수 있는지를 먼저 봅니다. Vault 가 SSO 프록시(예: Cloudflare Access) 뒤에 있으면 스크립트가 닿지 못하므로 `kubectl port-forward svc/vault 8200` 으로 열고 `--vault-addr http://127.0.0.1:8200` 을 줍니다.

끝나면 앱 설치 화면이 열립니다. 연결 목록에 있는 저장소만 골라 설치하고 게이트웨이를 다시 띄우면 로그의 `auth` 가 `app` 으로 바뀝니다. 앱 만들기를 게이트웨이가 직접 하지 않는 것은 일부러입니다. 게이트웨이에는 클러스터 API 권한도, 바깥에서 들어오는 길도 주지 않습니다.

워크플로를 고칠 때는 `n8n/build_workflows.py` 를 고치고 `python3 n8n/build_workflows.py` 로 JSON 을 다시 만듭니다. CI 가 생성 결과와 커밋된 JSON 이 같은지, `node n8n/test_workflows.js n8n/workflows` 가 통과하는지 봅니다.

## 알림 글

모든 알림 글은 같은 틀을 씁니다: 왼쪽 색 띠(심각도), 굵은 머리 한 줄(`경고 · 무슨 일`), 영향과 할 일, 근거 칸(지금 값과 평소 값), 버튼(대응 문서·KubeScope·Grafana), 꼬리(대상·네임스페이스). 머리와 영향·할 일은 Prometheus 규칙의 어노테이션 `title`·`impact`·`action` 에서, 근거 칸은 `value`(`이름: 값 (비교)` 를 줄바꿈이나 ` | `(앞뒤 공백)로 이어 최대 4개)에서 옵니다. 플랫폼 알림에서는 건수를 세는 규칙에 `window` 를 적어 해소 글이 "15분 동안 새로 생기지 않았습니다" 처럼 나오게 합니다.

- n8n 이 쓰는 글(demo·보안 알림, 격리, 조사 보고서, 학습·정책 카드)은 `n8n/build_workflows.py` 의 공통 틀 `FMT` 로 만듭니다.
- 플랫폼 알림은 `services/chat-gateway-rs/src/alerts` 가 같은 규칙으로 만듭니다.
- 색 띠는 게이트웨이(`services/chat-gateway-rs/src/slack/layout.rs`)가 머리 아래 블록을 Slack attachment 로 옮겨 붙입니다.

## 런타임 보호와 정책 제안

런타임 차단 정책(Tetragon TracingPolicy)은 이 저장소가 아니라 플랫폼 저장소에 있고, 네임스페이스가 아니라 파드 라벨 `kube-chatops.io/runtime-guard: enforce | audit` 로 대상을 고릅니다. 이 저장소가 맡는 부분은 세 가지입니다.

- `ml/policy-learn`: Loki 의 Tetragon 기록(7일)과 MinIO 에 날짜별로 쌓아 둔 기록(28일)을 읽어, 정해진 틀 4개 안에서만 정책을 제안합니다. 차단 틀 3개(`label-enforce`, `exec-deny`, `path-delete-deny`)는 지난 기록에 걸어 평소 실행이 0건일 때만 냅니다. `exec-allow` 는 워크로드마다 평소 실행 목록(실행 파일 전체 경로)을 만들어 그 밖의 실행을 기록만 하는 정책입니다. 마지막 7일을 시험 기간으로 떼어 두고, 그 앞 7일 이상으로 만든 목록이 시험 기간의 실행을 모두 덮을 때만 냅니다.
- WF-06: 제안을 Slack 카드로 보여 주고, operator 가 승인하면 버튼 값을 다시 검사한 뒤 틀에서 YAML 을 만들어 PR 을 올립니다. 승인과 무시는 MLflow 등록 모델 `tetragon-policy` 의 태그에 남아 같은 제안이 다시 나오지 않습니다. 승인된 정책은 제안마다 파일 하나(`learned-<제안 id>.yaml`)가 되어, 되돌릴 때 그 파일만 지우면 됩니다.
- `runtime-judge`(`python -m policylearn judge`): 1분마다 Tetragon 기록을 세션(밖에서 들어온 셸, 웹 서버가 띄운 셸)으로 묶어 한 일(정찰·권한 상승·역방향 셸·감싼 명령·시그널 등)로 위험도(0~1)를 매깁니다. 0.5 이상은 `RuntimeSessionAnomalous`, 0.8 이상은 `RuntimeSessionCritical` 알림이 되고, 에이전트는 판단 기록을 읽어 보안 권고 넷 가운데 하나를 고릅니다.

## 이 저장소의 운영 환경

만든 사람의 클러스터는 차트가 아니라 별도 배포 저장소로 운영합니다. 매니페스트는 [`UHeeJoon/kube-chatops-deploy`](https://github.com/UHeeJoon/kube-chatops-deploy)에 있습니다.

```
main push → GitHub Actions: 시험(test.yml) 통과 → 바뀐 서비스만 빌드 → ghcr.io 푸시 → cosign 서명 → 배포 저장소에 digest bump
```

- 서비스는 Dockerfile 이 있는 `services/*`, `demo/*`, `ml/*` 폴더이고, 이미지 이름은 폴더 이름입니다.
- `test.yml` 은 비밀 값 검사(gitleaks), ruff, 학습·서빙·정책 제안 시험, MCP 서버 범위 시험, 게이트웨이와 Rust MCP 서버 시험, n8n 워크플로 시험, 에이전트 시험(작업 대기열은 실제 Postgres)을 돌립니다. `fix/` 브랜치에서는 수정안을 판정하는 검사가 돕니다.

플랫폼(Argo CD, Vault, 모니터링, Tetragon 정책)은 [`UHeeJoon/homelab`](https://github.com/UHeeJoon/homelab)에서 관리합니다.
비밀 값은 Vault `secret/kube-chatops/*`에 두고 External Secrets 로 주입합니다. 이 저장소에는 비밀 값을 두지 않습니다.
