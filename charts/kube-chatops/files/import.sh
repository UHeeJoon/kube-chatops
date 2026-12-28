# 자격 증명과 워크플로를 n8n 에 넣는다. 화면에서 고친 것은 파드가 다시 뜨면 차트 내용으로 덮인다.
set -eu
node -e '
  const rnd = () => require("crypto").randomBytes(32).toString("hex");
  // 값이 없는 것은 무작위로 채운다. 워크플로는 게시되고, 그 webhook 은 모든 요청을 거절한다
  const out = [
    ["kcagentapi000001", "agent API", process.env.AGENT_API_TOKEN],
    ["kcgatewayapi0001", "chat-gateway API", process.env.GATEWAY_API_TOKEN],
    ["kchookchat000001", "webhook: chat-gateway", process.env.CHAT_WEBHOOK_TOKEN],
    ["kchookalert00001", "webhook: alertmanager", process.env.ALERT_WEBHOOK_TOKEN],
    ["kchookmlops00001", "webhook: 학습 파이프라인"],
    ["kck8sactions0001", "kubernetes: 승인 조치"],
    ["kck8smlops000001", "kubernetes: 학습 제출"],
  ].map(([id, name, token]) => ({ id, name, type: "httpHeaderAuth", data: { name: "Authorization", value: "Bearer " + (token || rnd()) } }));
  require("fs").writeFileSync("/import/credentials.json", JSON.stringify(out));
'
n8n import:credentials --input=/import/credentials.json
rm -f /import/credentials.json
[ -z "${ACTIONS_SERVICE_ACCOUNT:-}" ] || node /scripts/k8s-tokens.js
n8n import:workflow --separate --input=/workflows
# 하위 워크플로가 먼저 게시돼 있어야 해서 번호 역순으로 한다
for f in $(ls /workflows/*.json | sort -r); do
  id=$(node -e 'const w = require(process.argv[1]); if (w.active) console.log(w.id)' "$f")
  [ -z "$id" ] || n8n publish:workflow --id="$id" || echo "경고: $id 게시 실패"
done
