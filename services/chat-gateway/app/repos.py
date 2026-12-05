"""저장소 연결: n8n 이 GitHub 에 쓰는 일을 이 서비스가 대신 한다.

- 연결 목록(JSON 파일, 비밀 없음)이 "어느 저장소의 어느 파일을 어떤 방식으로 고쳐도 되는가" 를 정한다.
  워크플로 코드에는 저장소 이름이 없다. 다른 클러스터에서는 이 파일만 바꾼다.
- GitHub 인증은 이 서비스만 갖는다. GitHub App(권장: 설치한 저장소에만, 요청마다 1시간짜리 토큰을 그 저장소 하나로 좁혀 받는다)
  또는 토큰 하나(fine-grained PAT). n8n 에는 GitHub 자격 증명이 없다.
- 판단(`check`)과 집행(`Broker.call`)을 나눈다. `check` 는 연결 목록만 보는 순수 함수다.

연결 하나의 모양 (이름 → 값):
  repo            "owner/name"
  branch          기본 브랜치 (없으면 main)
  paths           고칠 수 있는 파일 (fnmatch 패턴. `*` 는 `/` 도 넘는다)
  deny            paths 에 맞아도 막을 파일 (선택)
  file            용도가 파일 하나일 때 그 경로 (선택, paths 에 자동 포함). `{name}` 을 한 번 넣으면 항목마다 파일 하나:
                  워크플로가 `contents/@file:<이름>` 으로 부르고(이름은 소문자·숫자·-), paths 에는 `{name}` 자리를 `*` 로 넣는다
  direct_commit   기본 브랜치에 바로 커밋해도 되는가 (없으면 false)
  pull_request    브랜치를 만들고 PR 을 올려도 되는가 (없으면 false)
  branch_prefix   만들 수 있는 브랜치 이름의 앞부분 (없으면 "policy/")
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import aiohttp

API = "https://api.github.com"
HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "kube-chatops-gateway"}
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_PATH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
_SHA = re.compile(r"^[a-f0-9]{7,40}$")
_FILE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
NAME_SLOT = "{name}"


@dataclass(frozen=True)
class Connection:
    name: str
    repo: str
    branch: str = "main"
    paths: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    file: str | None = None
    direct_commit: bool = False
    pull_request: bool = False
    branch_prefix: str = "policy/"

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "repo": self.repo, "branch": self.branch, "paths": list(self.paths), "file": self.file,
                "direct_commit": self.direct_commit, "pull_request": self.pull_request, "branch_prefix": self.branch_prefix}

    def allows_path(self, path: str) -> bool:
        if not _PATH.match(path) or ".." in path.split("/"):
            return False
        if any(fnmatchcase(path, p) for p in self.deny):
            return False
        return any(fnmatchcase(path, p) for p in self.paths)

    def allows_new_branch(self, branch: str) -> bool:
        return bool(self.pull_request and _BRANCH.match(branch) and ".." not in branch and branch != self.branch
                    and branch.startswith(self.branch_prefix) and len(branch) > len(self.branch_prefix))


def parse(raw: dict[str, Any]) -> dict[str, Connection]:
    """연결 목록을 읽는다. 틀린 항목이 하나라도 있으면 전체를 거절한다 (반쯤 맞는 설정으로 뜨지 않게)."""
    out: dict[str, Connection] = {}
    for name, v in raw.items():
        if not _NAME.match(str(name)) or not isinstance(v, dict):
            raise ValueError(f"연결 이름이 올바르지 않습니다: {name!r}")
        unknown = set(v) - {"repo", "branch", "paths", "deny", "file", "direct_commit", "pull_request", "branch_prefix"}
        if unknown:
            raise ValueError(f"{name}: 모르는 항목 {sorted(unknown)}")
        repo, branch = str(v.get("repo", "")), str(v.get("branch", "main"))
        if not _REPO.match(repo) or not _BRANCH.match(branch):
            raise ValueError(f"{name}: repo 는 owner/name, branch 는 브랜치 이름이어야 합니다")
        file = v.get("file")
        if file is not None and (not _PATH.match(str(file).replace(NAME_SLOT, "x", 1)) or str(file).count(NAME_SLOT) > 1):
            raise ValueError(f"{name}: file 경로가 올바르지 않습니다")
        paths = tuple(str(p) for p in v.get("paths", [])) + ((str(file).replace(NAME_SLOT, "*"),) if file else ())
        deny = tuple(str(p) for p in v.get("deny", []))
        if not paths or any(not p or p.startswith("/") or ".." in p for p in paths + deny):
            raise ValueError(f"{name}: paths 가 비었거나 올바르지 않습니다")
        prefix = str(v.get("branch_prefix", "policy/"))
        if not _BRANCH.match(prefix) or not prefix.endswith("/"):
            raise ValueError(f"{name}: branch_prefix 는 '/' 로 끝나는 브랜치 앞부분이어야 합니다")
        out[name] = Connection(name=name, repo=repo, branch=branch, paths=paths, deny=deny, file=str(file) if file else None,
                               direct_commit=v.get("direct_commit") is True, pull_request=v.get("pull_request") is True, branch_prefix=prefix)
    return out


def load(path: str) -> dict[str, Connection]:
    p = Path(path)
    if not path or not p.is_file():
        return {}
    return parse(json.loads(p.read_text()))


def resolve(conn: Connection, rest: str, query: dict[str, str], body: dict[str, Any] | None) -> tuple[str, dict[str, str], dict[str, Any] | None]:
    """워크플로가 몰라도 되는 것을 연결에서 채운다: `@file` → 연결의 파일 (`@file:<이름>` → 항목마다 파일), `@default` → 기본 브랜치."""
    if conn.file and NAME_SLOT not in conn.file and rest == "contents/@file":
        rest = f"contents/{conn.file}"
    elif conn.file and NAME_SLOT in conn.file and rest.startswith("contents/@file:"):
        item = rest.removeprefix("contents/@file:")
        if _FILE_NAME.match(item):  # 틀린 이름은 그대로 두면 check 가 거절한다
            rest = f"contents/{conn.file.replace(NAME_SLOT, item)}"
    if rest == "git/ref/heads/@default":
        rest = f"git/ref/heads/{conn.branch}"
    query = {k: conn.branch if k in ("ref", "sha") and v == "@default" else v for k, v in query.items()}
    if body is not None:
        body = {k: conn.branch if k in ("base", "branch") and v == "@default" else v for k, v in body.items()}
    return rest, query, body


def check(conn: Connection, method: str, rest: str, query: dict[str, str], body: dict[str, Any] | None) -> str | None:
    """이 연결로 이 GitHub 호출을 해도 되는가. 되면 None, 안 되면 이유.

    여는 것은 워크플로가 실제로 쓰는 다섯 가지뿐이다: 파일 읽기, 파일의 커밋 목록, 기본 브랜치 위치, 브랜치 만들기,
    파일 커밋, PR 만들기. 그 밖의 GitHub API 는 모두 거절한다.
    """
    body = body or {}
    if method == "GET" and rest.startswith("contents/"):
        ref = query.get("ref", conn.branch)
        if set(query) - {"ref"} or not (ref == conn.branch or _SHA.match(ref) or conn.allows_new_branch(ref)):
            return "읽을 수 있는 것은 기본 브랜치, 커밋, 이 연결이 만든 브랜치뿐입니다"
        return None if conn.allows_path(rest.removeprefix("contents/")) else "이 연결이 다루는 파일이 아닙니다"
    if method == "GET" and rest == "commits":
        if set(query) - {"sha", "path", "per_page"} or query.get("sha", conn.branch) != conn.branch:
            return "커밋 목록은 기본 브랜치의 것만 봅니다"
        if not str(query.get("per_page", "2")).isdigit() or int(query.get("per_page", "2")) > 10:
            return "per_page 는 10 이하"
        return None if conn.allows_path(query.get("path", "")) else "이 연결이 다루는 파일이 아닙니다"
    if method == "GET" and rest == f"git/ref/heads/{conn.branch}":
        return None if not query else "인자를 받지 않습니다"
    if method == "POST" and rest == "git/refs":
        ref = str(body.get("ref", ""))
        if set(body) - {"ref", "sha"} or not _SHA.match(str(body.get("sha", ""))):
            return "ref 와 sha 만 받습니다"
        if not ref.startswith("refs/heads/") or not conn.allows_new_branch(ref.removeprefix("refs/heads/")):
            return f"이 연결은 '{conn.branch_prefix}' 로 시작하는 브랜치만 만들 수 있습니다" if conn.pull_request else "이 연결은 브랜치를 만들 수 없습니다"
        return None
    if method == "PUT" and rest.startswith("contents/"):
        if query or set(body) - {"message", "content", "sha", "branch"} or not isinstance(body.get("content"), str) or not body.get("message"):
            return "message, content, sha, branch 만 받습니다"
        if not conn.allows_path(rest.removeprefix("contents/")):
            return "이 연결이 다루는 파일이 아닙니다"
        branch = str(body.get("branch", conn.branch))
        if branch == conn.branch:
            return None if conn.direct_commit else "이 연결은 기본 브랜치에 바로 커밋할 수 없습니다 (PR 로만)"
        return None if conn.allows_new_branch(branch) else "이 연결이 만들 수 있는 브랜치가 아닙니다"
    if method == "POST" and rest == "pulls":
        if set(body) - {"title", "head", "base", "body"} or not body.get("title"):
            return "title, head, base, body 만 받습니다"
        if body.get("base") != conn.branch or not conn.allows_new_branch(str(body.get("head", ""))):
            return "PR 은 이 연결이 만든 브랜치에서 기본 브랜치로만 올립니다"
        return None
    return "이 연결로는 할 수 없는 호출입니다"


def _permissions(method: str, rest: str) -> dict[str, str]:
    """설치 토큰에 담을 권한: 이 호출에 필요한 만큼만."""
    if rest == "pulls":
        return {"pull_requests": "write"}
    return {"contents": "write" if method != "GET" else "read"}


@dataclass
class Broker:
    """집행: 허용된 호출을 GitHub 에 보내고 응답 코드와 본문을 그대로 돌려준다."""

    connections: dict[str, Connection]
    token: str | None = None  # 토큰 하나 (PAT)
    app_id: str | None = None  # GitHub App
    app_key: str | None = None
    api: str = API
    _installs: dict[str, int] = field(default_factory=dict)
    _tokens: dict[tuple[str, str], tuple[str, float]] = field(default_factory=dict)

    @property
    def mode(self) -> str:
        return "app" if self.app_id and self.app_key else "token" if self.token else "none"

    def _jwt(self) -> str:
        import jwt  # App 방식일 때만 필요하다

        now = int(time.time())
        return jwt.encode({"iat": now - 30, "exp": now + 540, "iss": self.app_id}, self.app_key, algorithm="RS256")

    async def _app_token(self, session: aiohttp.ClientSession, conn: Connection, perms: dict[str, str]) -> str:
        key = (conn.repo, json.dumps(perms, sort_keys=True))
        cached = self._tokens.get(key)
        if cached and cached[1] - time.time() > 300:
            return cached[0]
        head = {**HEADERS, "Authorization": f"Bearer {self._jwt()}"}
        if conn.repo not in self._installs:
            async with session.get(f"{self.api}/repos/{conn.repo}/installation", headers=head) as r:
                if r.status != 200:
                    raise PermissionError(f"GitHub App 이 저장소 {conn.repo} 에 설치되어 있지 않습니다 (GitHub {r.status})")
                self._installs[conn.repo] = int((await r.json())["id"])
        ask = {"repositories": [conn.repo.split("/", 1)[1]], "permissions": perms}
        async with session.post(f"{self.api}/app/installations/{self._installs[conn.repo]}/access_tokens", headers=head, json=ask) as r:
            if r.status != 201:
                self._installs.pop(conn.repo, None)
                raise PermissionError(f"저장소 {conn.repo} 의 토큰을 받지 못했습니다 (GitHub {r.status}). 앱 권한(Contents, Pull requests)을 확인하세요")
            data = await r.json()
        self._tokens[key] = (data["token"], time.time() + 3300)
        return data["token"]

    async def call(self, session: aiohttp.ClientSession, conn: Connection, method: str, rest: str,
                   query: dict[str, str], body: dict[str, Any] | None) -> tuple[int, Any]:
        if self.mode == "none":
            return 503, {"message": "GitHub 인증이 설정되지 않았습니다 (GitHub App 또는 토큰)"}
        try:
            token = await self._app_token(session, conn, _permissions(method, rest)) if self.mode == "app" else self.token
        except PermissionError as e:
            return 502, {"message": str(e)}
        head = {**HEADERS, "Authorization": f"Bearer {token}"}
        async with session.request(method, f"{self.api}/repos/{conn.repo}/{rest}", headers=head, params=query or None,
                                   json=body if method != "GET" else None, timeout=aiohttp.ClientTimeout(total=20)) as r:
            try:
                data = await r.json(content_type=None)
            except ValueError:
                data = {"message": (await r.text())[:300]}
            return r.status, data

    async def probe(self, session: aiohttp.ClientSession) -> dict[str, int]:
        """뜰 때 한 번: 연결마다 기본 브랜치를 읽어 본다 (읽기만). 결과는 로그와 /repos 에 보인다."""
        out: dict[str, int] = {}
        for name, conn in self.connections.items():
            try:
                out[name] = (await self.call(session, conn, "GET", f"git/ref/heads/{conn.branch}", {}, None))[0]
            except (aiohttp.ClientError, TimeoutError):
                out[name] = 0
        return out
