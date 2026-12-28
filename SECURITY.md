# 보안

## 취약점 알리기 (Reporting a vulnerability)

공개 이슈로 올리지 말고 GitHub 의 [비공개 취약점 신고](https://github.com/UHeeJoon/kube-chatops/security/advisories/new)로 알려 주세요.
Please use GitHub private vulnerability reporting instead of a public issue.

고친 내용은 최신 릴리스에만 넣습니다.

## 권한과 신뢰 경계

| 부품 | 클러스터 권한 | 바깥 통신 |
|---|---|---|
| mcp-observe | 적은 네임스페이스의 파드, 이벤트, Deployment, ReplicaSet 읽기 | Prometheus, Loki |
| agent | 없음 | Claude API |
| chat-gateway | 없음 | Slack, (연결하면) GitHub |
| n8n | 조치 계정의 24시간 토큰 받기 | 없음 |
| 조치 계정 | `actions.namespaces` 의 파드 격리와 재시작. 승인 정책이 다시 좁힘 | 없음 |

- 로그와 알림에는 공격자가 쓴 글이 섞일 수 있습니다. 에이전트의 도구는 읽기 전용이고, 조치는 서버에 등록된 제안 id 로만 실행됩니다. 모델이 쓴 문장은 실행에 쓰이지 않습니다.
- PromQL 은 문법을 해석해 선택마다 허용된 네임스페이스가 있는지 봅니다.
- 차트의 NetworkPolicy 는 들어오는 통신만 좁힙니다. 나가는 통신을 좁히려면 CNI 의 도메인 정책을 더하세요.
- 조사에 쓴 로그와 지표는 Claude API 로 나갑니다.

## 이미지 확인

이미지는 GitHub Actions 에서 cosign 으로 서명합니다 (keyless).

```sh
cosign verify ghcr.io/uheejoon/kube-chatops/mcp-observe:v0.6.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github.com/UHeeJoon/kube-chatops/'
```
