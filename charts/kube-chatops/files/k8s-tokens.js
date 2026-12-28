// 조치 계정의 24시간 토큰을 TokenRequest 로 받아 n8n 자격 증명에 넣는다. init 에서 한 번, 사이드카에서 1시간마다.
// 토큰 값은 로그에 쓰지 않는다. 실패하면 앞 토큰이 만료될 때까지 그대로 쓰인다.
const fs = require("fs"), https = require("https"), { spawnSync } = require("child_process");
const SA_DIR = "/var/run/secrets/n8n-sa";
const { POD_NAMESPACE: NS, ACTIONS_SERVICE_ACCOUNT: SA } = process.env;

function request() {
  const body = JSON.stringify({ apiVersion: "authentication.k8s.io/v1", kind: "TokenRequest", spec: { expirationSeconds: 86400 } });
  return new Promise((resolve, reject) => {
    const req = https.request(`https://kubernetes.default.svc/api/v1/namespaces/${NS}/serviceaccounts/${SA}/token`, {
      method: "POST", ca: fs.readFileSync(`${SA_DIR}/ca.crt`), timeout: 15000,
      headers: { Authorization: "Bearer " + fs.readFileSync(`${SA_DIR}/token`, "utf8").trim(), "Content-Type": "application/json" },
    }, res => {
      let data = "";
      res.on("data", d => (data += d));
      res.on("end", () => {
        if (res.statusCode !== 201) return reject(new Error(`TokenRequest ${res.statusCode}`));
        const token = JSON.parse(data).status?.token;
        token ? resolve(token) : reject(new Error("응답에 토큰 없음"));
      });
    });
    req.on("timeout", () => req.destroy(new Error("시간 초과")));
    req.on("error", reject);
    req.end(body);
  });
}

async function refresh() {
  const token = await request();
  const file = "/import/k8s-credentials.json";
  fs.writeFileSync(file, JSON.stringify([{ id: "kck8sactions0001", name: "kubernetes: 승인 조치", type: "httpHeaderAuth",
    data: { name: "Authorization", value: "Bearer " + token } }]), { mode: 0o600 });
  try {
    const r = spawnSync("n8n", ["import:credentials", `--input=${file}`], { stdio: ["ignore", "ignore", "inherit"] });
    if (r.status !== 0) throw new Error(`자격 증명 넣기 실패 ${r.status}`);
  } finally {
    fs.rmSync(file, { force: true });
  }
  console.log(new Date().toISOString(), "조치 계정 토큰 갱신 (24시간)");
}

(async () => {
  const loop = process.argv[2] === "loop";
  do {
    const ok = await refresh().then(() => true, e => (console.log("토큰 갱신 실패:", e.message), false));
    if (loop) await new Promise(r => setTimeout(r, ok ? 3600e3 : 300e3));
  } while (loop);
})();
