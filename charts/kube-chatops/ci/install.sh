#!/usr/bin/env bash
# 빈 kind 클러스터에 설치해 본다. 이미지 local/kube-chatops/*:ci 가 미리 있어야 한다.
# Slack 과 Claude API 토큰은 가짜라, 게이트웨이의 연결과 실제 조사는 보지 않는다.
set -euo pipefail
cd "$(dirname "$0")/.."
NS=chatops R=kc-kube-chatops
fail() { echo "실패: $*" >&2; kubectl get pods -A; kubectl -n $NS get events --sort-by=.lastTimestamp | tail -30; exit 1; }

kind create cluster --name kc --wait 120s
kind load docker-image --name kc local/kube-chatops/{mcp-observe,agent,mcp-runbook,chat-gateway-rs,demo-app,load-gen}:ci
for n in shop payments demo $NS; do kubectl create ns $n; done
kubectl -n shop create deploy web --image=registry.k8s.io/pause:3.10
kubectl -n shop create deploy locked --image=registry.k8s.io/pause:3.10
kubectl -n shop annotate deploy web kube-chatops.io/actions=restart

echo "== 값을 하나도 주지 않은 설치"
kubectl create ns monitoring
kubectl -n monitoring create service clusterip prometheus-operated --tcp=9090
kubectl -n monitoring create service clusterip loki --tcp=3100
auto=$(helm install auto . -n shop --dry-run=server)
for want in 'value: "http://prometheus-operated.monitoring.svc:9090"' 'value: "http://loki.monitoring.svc:3100"' 'name: ALLOWED_NAMESPACES, value: "shop"'; do
  grep -qF "$want" <<< "$auto" || fail "기본값에 없다: $want"
done

install() { helm upgrade --install kc . -n $NS -f ci/full.yaml --set image.registry=local/kube-chatops --set image.tag=ci --set demo.enabled=true "$@"; }
install
for d in statefulset/$R-postgres deploy/$R-observe deploy/$R-runbook deploy/$R-agent deploy/$R-n8n; do
  kubectl -n $NS rollout status $d --timeout=420s || { kubectl -n $NS logs $d --all-containers --tail=40; fail "$d"; }
done
# 가짜 토큰이라 게이트웨이는 Slack 인증에서 끝난다. 설정을 모두 읽고 거기까지 갔는지 본다
for i in $(seq 30); do
  { kubectl -n $NS logs deploy/$R-gateway; kubectl -n $NS logs deploy/$R-gateway --previous; } > /tmp/gateway.log 2>&1 || true
  grep -q 'invalid_auth' /tmp/gateway.log && break
  [ "$i" = 30 ] && { cat /tmp/gateway.log; fail "게이트웨이가 Slack 인증까지 가지 못한다"; }; sleep 3
done
kubectl -n $NS get pods -l 'app.kubernetes.io/name in (agent,runbook,n8n)' -o jsonpath='{range .items[*]}{.status.containerStatuses[*].restartCount}{" "}{end}' | grep -q '[1-9]' && fail "처음 설치할 때 재시작한 파드가 있다"

secret() { kubectl -n $NS get secret $R-secrets -o jsonpath="{.data.$1}" | base64 -d; }
kubectl -n $NS port-forward svc/$R-observe 18080:8080 > /dev/null & PF1=$!
kubectl -n $NS port-forward svc/$R-n8n 15678:5678 > /dev/null & PF2=$!
trap 'kill $PF1 $PF2 2> /dev/null || true' EXIT
sleep 3

echo "== 조회 서버"
mcp() { curl -sS -o /tmp/mcp.out -w '%{http_code}' "http://localhost:18080/$1/mcp" -H "Authorization: Bearer $2" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' -d "$3"; }
pods() { echo '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_pod_status","arguments":{"namespace":"'"$1"'"}}}'; }
T=$(secret MCP_TOKEN)
[ "$(mcp k8s "$T" "$(pods shop)")" = 200 ] && grep -q 'web-' /tmp/mcp.out || { cat /tmp/mcp.out; fail "shop 의 파드를 읽지 못한다"; }
kubectl -n demo rollout status deploy/demo-app --timeout=120s
mcp k8s "$T" "$(pods demo)" > /dev/null; grep -q 'demo-app-' /tmp/mcp.out || { cat /tmp/mcp.out; fail "demo 를 켰는데 조사할 곳에 없다"; }
mcp k8s "$T" "$(pods kube-system)" > /dev/null; grep -q 'coredns' /tmp/mcp.out && fail "범위 밖을 읽었다"
[ "$(mcp k8s wrong "$(pods shop)")" = 401 ] || fail "틀린 토큰을 받았다"
kubectl auth can-i list pods -n kube-system --as=system:serviceaccount:$NS:$R-observe && fail "조회 계정이 kube-system 을 볼 수 있다"
kubectl auth can-i get secrets -n shop --as=system:serviceaccount:$NS:$R-observe && fail "조회 계정이 Secret 을 볼 수 있다"

echo "== 워크플로"
kubectl -n $NS logs deploy/$R-n8n -c import | tee /tmp/import.log
grep -qE '게시 실패|갱신 실패' /tmp/import.log && fail "워크플로나 토큰을 넣지 못했다"
grep -q '토큰 갱신 (24시간)' /tmp/import.log || fail "조치 계정 토큰이 없다"
hook() { curl -sS -o /dev/null -w '%{http_code}' "http://localhost:15678/webhook/$1" -H "Authorization: Bearer $2" -H 'Content-Type: application/json' -d '{"alerts":[]}'; }
[ "$(hook alert wrong)" = 403 ] || fail "알림 webhook 이 틀린 토큰을 거절하지 않는다: $(hook alert wrong)"
[ "$(hook alert "$(secret ALERT_WEBHOOK_TOKEN)")" = 200 ] || fail "알림 webhook 이 열려 있지 않다"

echo "== 런북"
for _ in $(seq 30); do kubectl -n $NS exec $R-postgres-0 -- psql -h 127.0.0.1 -U postgres -d rag -tAc "select 1 from pg_extension where extname='vector'" | grep -q 1 && break; sleep 2; done
kubectl -n $NS logs deploy/$R-runbook | tail -5

echo "== 조치 계정"
as() { kubectl -n shop --as=system:serviceaccount:$NS:$R-actions "$@"; }
# 승인 정책은 만든 뒤 잠시 있다가 적용된다
for i in $(seq 30); do as delete pod -l app=locked --dry-run=server > /dev/null 2>&1 || break; [ "$i" = 30 ] && fail "격리하지 않은 파드를 지울 수 있다"; sleep 2; done
as rollout restart deploy/web || fail "허용한 Deployment 를 재시작하지 못한다"
# 거절된 명령은 0 이 아닌 값으로 끝나므로 출력만 받아 본다 (pipefail)
denied() { local want="$1" out; shift; out=$(as "$@" 2>&1 || true); echo "  $* → $out"; [[ "$out" == *"$want"* ]]; }
denied '허용하지 않았습니다' rollout restart deploy/locked || fail "허용하지 않은 Deployment 를 재시작했다"
denied '바꿀 수 없습니다' patch deploy/web -p '{"spec":{"replicas":3}}' || fail "replicas 를 바꿨다"
denied '격리된 파드' delete pod -l app=locked || fail "격리하지 않은 파드를 지웠다"
denied Forbidden get secrets || fail "조치 계정이 Secret 을 볼 수 있다"
[ "$(kubectl -n shop get deploy locked -o jsonpath='{.metadata.generation}') $(kubectl -n shop get deploy web -o jsonpath='{.spec.replicas}')" = "1 1" ] || fail "거절했다면서 Deployment 가 바뀌었다"

echo "== 다시 설치해도 비밀 값이 그대로"
before=$(kubectl -n $NS get secret $R-secrets -o jsonpath='{.data}' | sha256sum)
install > /dev/null
[ "$before" = "$(kubectl -n $NS get secret $R-secrets -o jsonpath='{.data}' | sha256sum)" ] || fail "비밀 값이 바뀌었다"
echo "설치 검사 통과"
