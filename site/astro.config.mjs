// @ts-check
// kube-chatops 소개 사이트. GitHub Pages 의 https://uheejoon.github.io/kube-chatops/ 에 올라간다 (.github/workflows/site.yml).
import { defineConfig } from "astro/config";
import starlight from "@astrojs/starlight";
import starlightLinksValidator from "starlight-links-validator";
import mermaid from "astro-mermaid";

const repo = "https://github.com/UHeeJoon/kube-chatops";

export default defineConfig({
  site: "https://uheejoon.github.io",
  base: "/kube-chatops",
  trailingSlash: "always",
  integrations: [
    // Starlight 보다 먼저 와야 코드 블록을 그림으로 바꾼다. 테마는 사이트의 밝기를 따른다.
    mermaid({ theme: "default", autoTheme: true }),
    starlight({
      title: "kube-chatops",
      description: "Slack 에서 쿠버네티스 장애를 조사하고, 사람이 승인한 조치만 실행하는 봇",
      logo: { src: "./src/assets/logo.svg" },
      favicon: "/favicon.svg",
      customCss: ["./src/styles/custom.css"],
      // 한국어가 기본(주소에 언어가 붙지 않음). 영어판은 locales 에 en 을 더하고 src/content/docs/en/ 에 같은 경로로 둔다.
      defaultLocale: "root",
      locales: { root: { label: "한국어", lang: "ko" } },
      social: [{ icon: "github", label: "GitHub", href: repo }],
      editLink: { baseUrl: `${repo}/edit/main/site/` },
      lastUpdated: true,
      plugins: [starlightLinksValidator()],
      sidebar: [
        { label: "시작하기", items: [{ autogenerate: { directory: "start" } }] },
        { label: "사용 안내", items: [{ autogenerate: { directory: "guide" } }] },
        { label: "운영", items: [{ autogenerate: { directory: "operate" } }] },
        { label: "만든 과정 (위키)", link: `${repo}/wiki`, attrs: { target: "_blank" } },
      ],
    }),
  ],
});
