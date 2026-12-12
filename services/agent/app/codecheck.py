"""코드 수정안 검사 (백엔드·프론트엔드). LLM 이 아니라 이 코드가 통과·실패를 정한다.

설정 수정안(fixcheck)과 달리 코드에는 "바꿔도 되는 칸" 이 없다. 그래서 여기서는 범위만 좁히고
옳고 그름은 앱 저장소의 실제 CI 가 정한다:
- 경로: 빌드·배포·의존성·CI 설정·비밀 파일은 못 바꾼다 (공급망, CI 비밀 유출 경로).
- 크기: 파일 수·바뀐 줄 수 상한. 큰 리팩터링은 사람 몫.
- 재현 테스트: 테스트 파일과 코드 파일을 함께 바꿔야 한다. 테스트만 담은 분리본(split_tests)을
  따로 CI 에 돌려 "고치기 전엔 실패, 고친 뒤엔 통과" 를 확인한다.
- 비밀: 새로 넣는 줄에 키·토큰처럼 보이는 문자열이 있으면 실패.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

MAX_FILES = 8
MAX_CHANGED_LINES = 300
MAX_FILE_BYTES = 200_000

DEFAULT_DENY = (
    ".github/**", ".gitlab-ci.yml", ".gitlab/**", "**/.gitlab-ci.yml", "**/Jenkinsfile", "**/CODEOWNERS",
    "**/Dockerfile*", "**/Containerfile*", "**/*.dockerfile", "**/Makefile", "**/Taskfile.yml",
    "**/package.json", "**/package-lock.json", "**/pnpm-lock.yaml", "**/yarn.lock", "**/bun.lockb",
    "**/go.mod", "**/go.sum", "**/requirements*.txt", "**/pyproject.toml", "**/poetry.lock", "**/uv.lock",
    "**/pom.xml", "**/build.gradle*", "**/settings.gradle*", "**/gradle/**", "**/Cargo.toml", "**/Cargo.lock",
    "**/.env*", "**/*.pem", "**/*.key", "**/*.p12", "**/secrets/**", "**/.npmrc", "**/.pypirc",
    "**/charts/**", "**/k8s/**", "**/helm/**", "**/kustomization.yaml",
)
TEST_GLOBS = (
    "**/test_*.py", "**/*_test.py", "**/tests/**", "**/test/**", "**/*_test.go",
    "**/*.test.ts", "**/*.test.tsx", "**/*.test.js", "**/*.test.jsx", "**/*.spec.ts", "**/*.spec.tsx",
    "**/*.spec.js", "**/__tests__/**", "**/src/test/**", "**/*Test.java", "**/*Test.kt", "**/*Tests.cs",
)
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}|glpat-[A-Za-z0-9_-]{20,}"
    r"|xox[abpr]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,}"
    r"|(?i:(password|passwd|secret|token|api_?key)\s*[:=]\s*[\"'][^\"'\s]{8,}[\"'])"
)


def match(path: str, globs: tuple[str, ...]) -> bool:
    """`**/x` 는 맨 위 x 도 맞춘다 (fnmatch 의 * 는 / 도 넘는다)."""
    return any(fnmatchcase(path, g) or (g.startswith("**/") and fnmatchcase(path, g[3:])) for g in globs)


@dataclass
class Policy:
    """연결(저장소)마다 정하는 범위. 화면에서 연결을 등록할 때 함께 정한다."""

    paths: tuple[str, ...] = ("**",)  # 이 밖은 못 바꿈 (예: 백엔드 연결은 src/**, 프론트는 web/src/**)
    deny: tuple[str, ...] = ()  # DEFAULT_DENY 에 더함 (예: **/auth/**)
    tests: tuple[str, ...] = TEST_GLOBS
    max_files: int = MAX_FILES
    max_lines: int = MAX_CHANGED_LINES


@dataclass
class CodeResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    diff: str = ""
    added: int = 0
    removed: int = 0
    tests: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    def feedback(self) -> str:
        return "검사 실패:\n" + "\n".join(f"- {e}" for e in self.errors) + "\n이 이유를 고쳐 바뀌는 파일 전체를 다시 쓰세요."


def split_tests(files: dict[str, tuple[str | None, str | None]], policy: Policy | None = None) -> dict[str, tuple[str | None, str | None]]:
    """고치기 전 코드에 테스트만 얹은 분리본. 이 커밋의 CI 는 실패해야 한다 (테스트가 문제를 재현)."""
    p = policy or Policy()
    return {k: v for k, v in files.items() if match(k, p.tests)}


def check_code(files: dict[str, tuple[str | None, str | None]], policy: Policy | None = None) -> CodeResult:
    """files: 경로 → (지금 내용 또는 None=새 파일, 고친 내용). 지우기는 받지 않는다."""
    p = policy or Policy()
    r = CodeResult(ok=False)
    if not files:
        r.errors.append("바뀌는 파일이 없습니다.")
    if len(files) > p.max_files:
        r.errors.append(f"파일 {len(files)}개를 바꿉니다 ({p.max_files}개까지). 원인에 해당하는 곳만 고치세요.")
    chunks: list[str] = []
    for path, (before, after) in sorted(files.items()):
        if path.startswith("/") or ".." in path.split("/"):
            r.errors.append(f"{path}: 저장소 안의 상대 경로만 됩니다.")
            continue
        if after is None:
            r.errors.append(f"{path}: 파일을 지울 수 없습니다.")
            continue
        if match(path, DEFAULT_DENY + p.deny):
            r.errors.append(f"{path}: 빌드·배포·의존성·CI·비밀 파일은 수정안으로 바꿀 수 없습니다.")
            continue
        if not match(path, p.paths):
            r.errors.append(f"{path}: 이 연결이 다루는 경로가 아닙니다 ({', '.join(p.paths)}).")
            continue
        if len(after.encode()) > MAX_FILE_BYTES or "\x00" in after:
            r.errors.append(f"{path}: 너무 크거나 텍스트가 아닙니다.")
            continue
        (r.tests if match(path, p.tests) else r.sources).append(path)
        a, b = (before or "").splitlines(keepends=True), after.splitlines(keepends=True)
        lines = list(difflib.unified_diff(a, b, f"a/{path}" if before is not None else "/dev/null", f"b/{path}", n=3))
        new = [x[1:] for x in lines if x.startswith("+") and not x.startswith("+++")]
        r.added += len(new)
        r.removed += sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
        if any(_SECRET.search(x) for x in new):
            r.errors.append(f"{path}: 키·토큰처럼 보이는 값을 넣습니다. 비밀은 코드에 두지 않습니다.")
        chunks += lines
    if r.added + r.removed > p.max_lines:
        r.errors.append(f"바뀐 줄이 {r.added + r.removed}줄입니다 ({p.max_lines}줄까지).")
    if files and not r.errors:
        if not r.sources:
            r.errors.append("코드 파일이 바뀌지 않습니다. 테스트만으로는 고칠 수 없습니다.")
        if not r.tests:
            r.errors.append("재현 테스트가 없습니다. 이 문제를 재현하는 테스트를 함께 넣으세요 (고치기 전엔 실패, 고친 뒤엔 통과).")
        if r.added + r.removed == 0:
            r.errors.append("원본과 달라진 곳이 없습니다.")
    r.diff = "".join(chunks)
    r.ok = not r.errors
    return r
