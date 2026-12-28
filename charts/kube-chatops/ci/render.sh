#!/usr/bin/env bash
# 렌더 결과 검사. 클러스터 없이 돈다.
set -euo pipefail
cd "$(dirname "$0")/.."
out=$(mktemp -d)
fail() { echo "실패: $*" >&2; exit 1; }

for v in mcp-only full; do
  helm lint . -f "ci/$v.yaml" --strict
  helm template kc . -n chatops -f "ci/$v.yaml" > "$out/$v.yaml"
done

grep -q '__KC_' "$out/full.yaml" && fail "채우지 않은 자리표시자가 있다"
# 만든 사람의 환경이 새어 들어가면 다른 곳에서 엉뚱한 주소를 부른다
grep -nEi 'ascode|\.aiops\.svc|homelab|demo-app|U0B33' "$out/full.yaml" && fail "특정 환경의 값이 있다"
[ "$(grep -c '^kind: ClusterRole' "$out/full.yaml")" = 0 ] || fail "ClusterRole 을 만들면 안 된다"
grep -A8 '^kind: Role$' "$out/full.yaml" | grep -q secrets && fail "Secret 권한이 있다"
grep -q '^kind: Deployment' "$out/mcp-only.yaml" && [ "$(grep -c '^kind: Deployment' "$out/mcp-only.yaml")" = 1 ] || fail "기본 설치는 조회 서버 하나여야 한다"
python3 - "$out/full.yaml" <<'PY'
import json, re, sys
text = open(sys.argv[1]).read()
try:
    import yaml
except ImportError:
    sys.exit("pyyaml 이 필요하다")
docs = [d for d in yaml.safe_load_all(text) if d]
flows = next(d for d in docs if d["metadata"]["name"].endswith("n8n-workflows"))["data"]
assert len(flows) == 8, len(flows)
for name, body in flows.items():
    json.loads(body)
assert "U0EXAMPLE1=operator,U0EXAMPLE2=viewer" in flows["wf-01-intake.json"]
for d in docs:
    if d["kind"] in ("Deployment", "StatefulSet"):
        spec = d["spec"]["template"]["spec"]
        for c in spec["containers"] + spec.get("initContainers", []):
            assert c["securityContext"]["readOnlyRootFilesystem"] and c["resources"]["limits"]["memory"], c["name"]
print("워크플로", len(flows), "개, 리소스", len(docs), "개")
PY

# 잘못된 값은 설치 전에 이유를 말하고 멈춘다
# demo 는 켠 설치에만 있고, 켜면 조사할 곳에 들어간다. 목록은 여러 개를 모두 쓴다
env_of() { python3 -c 'import sys,yaml
for d in yaml.safe_load_all(open(sys.argv[1])):
    if d and d["kind"]=="Deployment" and d["metadata"]["name"].endswith(sys.argv[2]):
        print(next((e.get("value","") for e in d["spec"]["template"]["spec"]["containers"][0]["env"] if e["name"]==sys.argv[3]),""))' "$@"; }
is() { [ "$1" = "$2" ] || fail "기대 $2, 실제 $1"; }
is "$(env_of "$out/full.yaml" -observe ALLOWED_NAMESPACES)" shop,payments
is "$(env_of "$out/full.yaml" -agent BOT_NAMESPACES)" shop,payments
helm template kc . -f ci/full.yaml --set demo.enabled=true --set 'agent.namespaces={payments}' --set 'alerts.namespaces={shop}' > "$out/demo.yaml"
is "$(env_of "$out/demo.yaml" -observe ALLOWED_NAMESPACES)" shop,payments,demo
is "$(env_of "$out/demo.yaml" -agent BOT_NAMESPACES)" payments,demo
is "$(env_of "$out/demo.yaml" -agent DEFAULT_NAMESPACE)" payments
is "$(grep -c "ALERT_NS = 'shop,demo'.split" "$out/demo.yaml")" 1
helm template kc . -n my-app > "$out/default.yaml"
is "$(env_of "$out/default.yaml" -observe ALLOWED_NAMESPACES)" my-app
is "$(helm template kc . --set demo.enabled=true | grep -c '^kind: Deployment')" 3

refuse() { helm template kc . "$@" > /dev/null 2>&1 && fail "받으면 안 되는 값: $*"; return 0; }
refuse --set 'observe.namespaces={shop}' --set chatops.enabled=true
refuse --set 'observe.namespaces={shop}' --set observe.defaultNamespace=other
refuse --set 'observe.namespaces={shop}' --set 'actions.namespaces={shop}'
refuse -f ci/full.yaml --set "slack.operators={U0X'+alert}"
refuse -f ci/full.yaml --set "kubescope.url=https://x'"
refuse -f ci/full.yaml --set 'agent.namespaces={other}'
refuse -f ci/full.yaml --set postgresql.enabled=false
echo "렌더 검사 통과"
