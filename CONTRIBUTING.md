# 기여하기

이슈와 PR 은 한국어와 영어 모두 받습니다. 큰 변경은 이슈로 먼저 이야기해 주세요.

## 시험

| 바꾼 곳 | 돌릴 것 |
|---|---|
| `services/mcp-observe`, `mcp-runbook`, `chat-gateway-rs` | 폴더에서 `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test --locked` |
| `services/agent` | `python -m pytest -q tests` (필요한 패키지는 `.github/workflows/test.yml` 의 `agent`) |
| `n8n/build_workflows.py` | `python3 n8n/build_workflows.py` 로 JSON 을 다시 만들고 `node n8n/test_workflows.js n8n/workflows` |
| `charts/kube-chatops` | `bash charts/kube-chatops/ci/render.sh`. 설치 시험은 CI 가 kind 에서 돌린다 |

`n8n/workflows/*.json` 은 생성 결과라 손으로 고치지 않습니다.

## 지킬 것

- 특정 클러스터의 주소, 네임스페이스, 서비스 이름, 사용자 ID 를 코드 기본값에 넣지 않습니다. 설치 값으로 받습니다.
- 에이전트에 쓰기 도구를 더하지 않습니다. 클러스터를 바꾸는 일은 승인 흐름(WF-03)으로만 합니다.
- 새 조회 도구는 네임스페이스 범위를 검사하고, 범위 밖을 거절하는 시험을 함께 넣습니다.

PR 제목은 짧게, 본문은 문제, 바꾼 것, 확인 순서로 씁니다.
