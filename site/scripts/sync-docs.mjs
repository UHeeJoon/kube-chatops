// 설정 값과 권한 표를 저장소의 원본에서 가져온다 (빌드·개발 서버 전에 돈다). 원본은 하나뿐이고 가져온 파일은 커밋하지 않는다.
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const out = join(root, "site", "src", "content", "docs", "operate");
const read = (path) => readFileSync(join(root, path), "utf8").trim();
const write = (name, title, description, order, source, body) =>
  writeFileSync(
    join(out, name),
    `---\ntitle: "${title}"\ndescription: "${description}"\neditUrl: https://github.com/UHeeJoon/kube-chatops/edit/main/${source}\nsidebar:\n  order: ${order}\n---\n\n${body}\n`,
  );

const values = "charts/kube-chatops/values.yaml";
write("configuration.md", "설정 값", "Helm 차트의 모든 값과 기본값", 2, values,
  "바꿀 것만 값 파일에 적습니다. 모르는 이름이나 틀린 형식을 적으면 설치가 멈추고 이유가 나옵니다.\n\n" +
  "```yaml title=\"values.yaml\"\n" + read(values) + "\n```");
write("security.md", "권한과 보안", "부품마다 갖는 권한, 신뢰 경계, 이미지 서명 확인", 3, "SECURITY.md",
  read("SECURITY.md").replace(/^# .*\n+/, ""));
console.log("가져옴: operate/configuration, operate/security");
