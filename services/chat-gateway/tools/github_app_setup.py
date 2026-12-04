#!/usr/bin/env python3
"""저장소 연결에 쓸 GitHub App 을 만든다 (운영자 PC 에서 한 번 실행, 표준 라이브러리만 씀).

GitHub 의 "매니페스트로 앱 만들기" 흐름을 쓴다. 권한을 손으로 고르지 않아도 된다.
  1. 이 스크립트가 127.0.0.1 에 잠깐 서버를 띄우고 브라우저를 연다.
  2. 브라우저에서 GitHub 가 앱 이름을 확인받는다 (권한은 Contents·Pull requests 쓰기, Metadata 읽기로 정해져 있다. 웹훅 없음, 비공개 앱).
  3. GitHub 가 돌려준 일회용 코드로 앱 ID 와 개인 키를 받아 --store 로 정한 곳에 넣는다. 키는 화면에 찍지 않는다.
  4. 앱 설치 화면을 연다. 연결 목록(repos.json)에 있는 저장소만 골라 설치한다.

chat-gateway 자신은 이 일을 하지 않는다: 클러스터 API 권한도 바깥에서 들어오는 길도 없는 채로 둔다.

  python3 github_app_setup.py --store kubectl --namespace aiops
  python3 github_app_setup.py --store vault --vault-addr https://vault.example.com --vault-path secret/kube-chatops/mlops
      (vault CLI 가 없어도 된다. 토큰은 물어보며 화면에 보이지 않는다. 앱을 만들기 전에 Vault 에 쓸 수 있는지 먼저 본다.
       Vault 가 SSO 프록시 뒤에 있으면 kubectl port-forward 로 열고 http://127.0.0.1:8200 을 준다)
  python3 github_app_setup.py --app-id 123456 --key-file ./app.pem --store ...   # 이미 만든 앱의 키를 넣기만 한다
  python3 github_app_setup.py --store files --out ./github-app      # 파일로만 받아 직접 옮긴다
  python3 github_app_setup.py --org my-org ...                       # 조직 소유 앱
"""

from __future__ import annotations

import argparse
import getpass
import hmac
import html
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
SECRET_NAME = "chat-gateway-github-app"


def manifest(name: str, homepage: str, redirect: str) -> dict[str, Any]:
    """앱의 모양. 웹훅은 꺼 두고(active false, 주소는 형식상 필요해 소개 주소를 넣는다), 만든 계정 밖에서는 설치할 수 없다(public false)."""
    return {"name": name, "url": homepage, "redirect_url": redirect, "public": False,
            "hook_attributes": {"url": homepage, "active": False},
            "default_permissions": dict(PERMISSIONS), "default_events": []}


def new_app_url(github: str, org: str | None, state: str) -> str:
    base = f"{github}/organizations/{urllib.parse.quote(org)}/settings/apps/new" if org else f"{github}/settings/apps/new"
    return f"{base}?state={urllib.parse.quote(state)}"


def start_page(action: str, body: dict[str, Any]) -> str:
    """GitHub 로 매니페스트를 POST 하는 화면. 자동으로 넘어가고, 스크립트가 막힌 브라우저에서는 버튼을 누른다."""
    return ("<!doctype html><meta charset=utf-8><title>GitHub App 만들기</title>"
            f"<form id=f method=post action=\"{html.escape(action, quote=True)}\">"
            f"<input type=hidden name=manifest value=\"{html.escape(json.dumps(body), quote=True)}\">"
            "<p>GitHub 로 넘어갑니다. 넘어가지 않으면 누르세요. <button>GitHub App 만들기</button></p></form>"
            "<script>document.getElementById('f').submit()</script>")


def convert(api: str, code: str, opener: Callable[..., Any] = urllib.request.urlopen) -> dict[str, Any]:
    """일회용 코드를 앱 ID 와 개인 키로 바꾼다 (코드는 1시간 뒤 못 쓴다)."""
    if not code.replace("-", "").replace("_", "").isalnum() or len(code) > 200:
        raise ValueError("코드의 모양이 올바르지 않습니다")
    req = urllib.request.Request(f"{api}/app-manifests/{code}/conversions", method="POST", data=b"",
                                 headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "kube-chatops-setup"})
    try:
        with opener(req, timeout=20) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub 가 코드를 받지 않았습니다 (HTTP {e.code}). 처음부터 다시 실행하세요") from None
    if not isinstance(data, dict) or not data.get("id") or "PRIVATE KEY" not in str(data.get("pem", "")):
        raise RuntimeError("GitHub 응답에 앱 ID 나 개인 키가 없습니다")
    return data


class Flow:
    """한 번의 만들기. state 가 맞는 콜백을 한 번만 받는다."""

    def __init__(self, action: str, body: dict[str, Any], state: str, api: str, opener: Callable[..., Any] = urllib.request.urlopen) -> None:
        self.action, self.body, self.state, self.api, self.opener = action, body, state, api, opener
        self.done = threading.Event()
        self.app: dict[str, Any] | None = None
        self.error: str | None = None

    def handle(self, path: str) -> tuple[int, str]:
        url = urllib.parse.urlsplit(path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/":
            return 200, start_page(self.action, self.body)
        if url.path != "/callback":
            return 404, "없는 주소입니다"
        if self.done.is_set():
            return 409, "이미 끝난 요청입니다. 터미널을 보세요."
        if not hmac.compare_digest(q.get("state", "").encode(), self.state.encode()):
            return 400, "state 가 맞지 않습니다. 이 스크립트가 연 화면에서 시작한 요청이 아닙니다."
        try:
            self.app = convert(self.api, q.get("code", ""), self.opener)
            out = 200, "<!doctype html><meta charset=utf-8><p>앱을 만들었습니다. 터미널로 돌아가세요.</p>"
        except (ValueError, RuntimeError, OSError) as e:
            self.error = str(e)
            out = 502, html.escape(self.error)
        self.done.set()
        return out


def serve(flow: Flow, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            status, text = flow.handle(self.path)
            data = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_: Any) -> None:  # 코드가 든 주소를 터미널에 찍지 않는다
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def write_files(app: dict[str, Any], out: Path) -> tuple[Path, Path]:
    """app_id 와 private_key 를 본인만 읽는 파일로 쓴다."""
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out, 0o700)
    paths = out / "app_id", out / "private_key"
    for path, value in zip(paths, (str(app["id"]), str(app["pem"]))):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value)
    return paths


def store_commands(store: str, app_id: Path, key: Path, args: argparse.Namespace) -> list[list[str]]:
    """값을 넣는 명령. 값은 파일 경로로만 넘겨 명령줄(프로세스 목록)에 남지 않게 한다."""
    if store == "kubectl":
        ctx = ["--context", args.context] if args.context else []
        return [["kubectl", *ctx, "-n", args.namespace, "create", "secret", "generic", SECRET_NAME,
                 f"--from-file=app_id={app_id}", f"--from-file=private_key={key}", "--dry-run=client", "-o", "yaml"],
                ["kubectl", *ctx, "-n", args.namespace, "apply", "-f", "-"]]
    return []


UA = "kube-chatops-setup"  # 기본값(Python-urllib)은 일부 프록시가 봇으로 보고 막는다


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """로그인 화면으로 돌리는 앞단(SSO 프록시)을 따라가지 않는다: 토큰을 다른 곳에 보내지 않고, 막힌 것을 막혔다고 안다."""

    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


_vault_open = urllib.request.build_opener(_NoRedirect).open


def _vault_call(addr: str, token: str, method: str, path: str, body: dict[str, Any] | None, ctype: str = "application/json",
                opener: Callable[..., Any] | None = None) -> tuple[int, Any]:
    req = urllib.request.Request(f"{addr.rstrip('/')}/v1/{path}", method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-Vault-Token": token, "Content-Type": ctype, "User-Agent": UA})
    try:
        with (opener or _vault_open)(req, timeout=20) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read() if e.fp else b""
    except urllib.error.URLError as e:
        raise RuntimeError(f"Vault 에 닿지 못했습니다 ({addr}): {e.reason}") from None
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        # Vault 는 항상 JSON 으로 답한다. 아니면 Vault 가 아니라 그 앞의 것이 답한 것이다.
        raise RuntimeError(f"{addr} 의 응답이 Vault 의 것이 아닙니다 (HTTP {status}). 앞단의 로그인이나 방화벽에 막힌 것으로 보입니다. "
                           "kubectl port-forward 로 Vault 에 바로 붙어 --vault-addr http://127.0.0.1:8200 으로 다시 하세요") from None


def _vault_paths(path: str) -> tuple[str, str]:
    mount, _, rest = path.strip("/").partition("/")
    if not mount or not rest:
        raise RuntimeError("--vault-path 는 '마운트/경로' 모양이어야 합니다 (예: secret/kube-chatops/mlops)")
    return f"{urllib.parse.quote(mount)}/data/{urllib.parse.quote(rest)}", f"{mount}/data/{rest}"


def vault_check(addr: str, token: str, path: str, opener: Callable[..., Any] | None = None) -> list[str]:
    """앱을 만들기 전에: Vault 에 닿는가, 토큰이 맞는가, 이 경로에 쓸 수 있는가. 쓸 수 있으면 권한 목록을 돌려준다."""
    _, logical = _vault_paths(path)
    status, data = _vault_call(addr, token, "POST", "sys/capabilities-self", {"paths": [logical]}, opener=opener)
    if status != 200:
        raise RuntimeError(f"Vault 가 토큰을 받지 않았습니다 (HTTP {status}). 토큰이 만료됐거나 잘못 붙여 넣었습니다")
    caps = [str(c) for c in (data.get("data") or data).get("capabilities", [])]
    if "root" in caps or "patch" in caps or ("update" in caps and ("read" in caps or "create" in caps)):
        return caps
    raise RuntimeError(f"이 토큰은 {path} 에 쓸 수 없습니다 (권한: {', '.join(caps) or '없음'})")


def vault_patch(addr: str, token: str, path: str, values: dict[str, str], caps: list[str], opener: Callable[..., Any] | None = None) -> None:
    """Vault KV v2 에 키를 더한다 (HTTP API, vault CLI 가 없어도 된다). 같은 경로의 다른 키는 그대로 둔다."""
    url, _ = _vault_paths(path)
    if "root" in caps or "patch" in caps:
        status, _ = _vault_call(addr, token, "PATCH", url, {"data": values}, "application/merge-patch+json", opener)
        if status == 404:  # 그 경로에 아직 아무것도 없다 → 새로 만든다
            status, _ = _vault_call(addr, token, "POST", url, {"data": values}, opener=opener)
    else:  # patch 권한이 없는 토큰: 지금 값을 읽어 합친 뒤 그 판(cas)에만 쓴다. 읽은 값은 어디에도 남기지 않는다
        status, cur = _vault_call(addr, token, "GET", url, None, opener=opener)
        if status not in (200, 404):
            raise RuntimeError(f"Vault 가 거절했습니다 (HTTP {status})")
        old = (cur.get("data") or {}) if status == 200 else {}
        body = {"data": {**(old.get("data") or {}), **values}, "options": {"cas": int((old.get("metadata") or {}).get("version", 0))}}
        status, _ = _vault_call(addr, token, "POST", url, body, opener=opener)
    if status not in (200, 204):
        raise RuntimeError(f"Vault 가 거절했습니다 (HTTP {status})")


def run_store(cmds: list[list[str]]) -> None:
    data: bytes | None = None
    for i, cmd in enumerate(cmds):
        last = i == len(cmds) - 1
        r = subprocess.run(cmd, input=data, stdout=None if last else subprocess.PIPE, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"{cmd[0]} 실패 (종료 코드 {r.returncode})")
        data = r.stdout


def repos_of(path: str | None) -> list[str]:
    if not path:
        return []
    try:
        raw = json.loads(Path(path).read_text())
        return sorted({str(v["repo"]) for v in raw.values() if isinstance(v, dict) and v.get("repo")})
    except (OSError, ValueError, AttributeError):
        return []


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="저장소 연결에 쓸 GitHub App 을 만들어 app_id 와 private_key 를 넣는다.")
    p.add_argument("--name", default=f"kube-chatops-{secrets.token_hex(3)}", help="앱 이름 (GitHub 전체에서 겹치면 안 된다. GitHub 화면에서 고칠 수 있다)")
    p.add_argument("--homepage", default="https://github.com/UHeeJoon/kube-chatops", help="앱 소개에 보일 주소")
    p.add_argument("--org", help="조직 소유로 만들 때 조직 이름 (없으면 내 계정)")
    p.add_argument("--store", choices=["files", "kubectl", "vault"], default="files")
    p.add_argument("--out", default="./github-app", help="--store files 일 때 쓸 디렉터리")
    p.add_argument("--namespace", default="aiops")
    p.add_argument("--context", help="kubectl 컨텍스트")
    p.add_argument("--vault-addr", default=os.environ.get("VAULT_ADDR", ""), help="Vault 주소 (예: https://vault.example.com). 없으면 환경 변수 VAULT_ADDR")
    p.add_argument("--vault-path", help="--store vault 일 때 KV 경로 (예: secret/kube-chatops/mlops). 이미 있는 값은 그대로 두고 두 키만 더한다")
    p.add_argument("--vault-app-id-key", default="github_app_id")
    p.add_argument("--vault-key-key", default="github_app_private_key")
    p.add_argument("--app-id", help="이미 만든 앱의 ID. 앱을 새로 만들지 않고 --key-file 의 키와 함께 넣기만 한다")
    p.add_argument("--key-file", help="이미 만든 앱의 개인 키(.pem). 앱 설정 › Credentials › Key pairs › New key 로 받는다")
    p.add_argument("--connections", help="연결 목록(repos.json). 주면 설치할 저장소를 알려 준다")
    p.add_argument("--github-url", default="https://github.com")
    p.add_argument("--api-url", default="https://api.github.com")
    p.add_argument("--port", type=int, default=0, help="잠깐 띄울 서버의 포트 (기본: 빈 포트)")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--no-browser", action="store_true", help="브라우저를 열지 않고 주소만 찍는다")
    args = p.parse_args(argv)
    vault_token, vault_caps = "", []
    if args.store == "vault":
        if not args.vault_path or not args.vault_addr:
            p.error("--store vault 는 --vault-addr(또는 VAULT_ADDR)와 --vault-path 가 필요합니다")
        # 앱을 만들기 전에 받는다: 만든 뒤에 넣을 곳이 없으면 키를 잃는다. 입력은 화면에 보이지 않는다.
        vault_token = os.environ.get("VAULT_TOKEN") or getpass.getpass("Vault 토큰 (Vault 화면 오른쪽 위 사람 아이콘 › Copy token): ").strip()
        if not vault_token:
            p.error("Vault 토큰이 비었습니다")
        try:
            vault_caps = vault_check(args.vault_addr, vault_token, args.vault_path)
        except RuntimeError as e:
            print(f"시작하지 않았습니다 (앱도 만들지 않음): {e}", file=sys.stderr)
            return 1
    if bool(args.app_id) != bool(args.key_file):
        p.error("--app-id 와 --key-file 은 같이 줍니다")

    if args.app_id:  # 이미 있는 앱: 만들지 않고 넣기만 한다
        try:
            pem = Path(args.key_file).read_text()
        except OSError as e:
            p.error(f"--key-file 을 읽지 못했습니다: {e}")
        if not args.app_id.isdigit() or "PRIVATE KEY" not in pem:
            p.error("--app-id 는 숫자, --key-file 은 GitHub 에서 받은 개인 키(.pem)여야 합니다")
        return finish({"id": int(args.app_id), "pem": pem}, args, vault_token, vault_caps)

    state = secrets.token_urlsafe(24)
    flow = Flow("", {}, state, args.api_url.rstrip("/"))
    server = serve(flow, args.port)
    local = f"http://127.0.0.1:{server.server_address[1]}"
    flow.action = new_app_url(args.github_url.rstrip("/"), args.org, state)
    flow.body = manifest(args.name, args.homepage, f"{local}/callback")
    print(f"브라우저에서 앱 만들기를 확인하세요: {local}/")
    if not args.no_browser:
        webbrowser.open(f"{local}/")
    ok = flow.done.wait(args.timeout)
    server.shutdown()
    if not ok or flow.app is None:
        print(flow.error or "시간 안에 끝나지 않았습니다. 다시 실행하세요.", file=sys.stderr)
        return 1

    return finish(flow.app, args, vault_token, vault_caps)


def finish(app: dict[str, Any], args: argparse.Namespace, vault_token: str, vault_caps: list[str]) -> int:
    """받은 앱 ID 와 개인 키를 넣고 다음 할 일을 알려 준다."""
    try:
        if args.store == "files":
            write_files(app, Path(args.out))
            print(f"app_id 와 private_key 를 {Path(args.out).resolve()} 에 썼습니다 (본인만 읽기). Secret {SECRET_NAME} 의 같은 이름 키로 옮긴 뒤 지우세요.")
        elif args.store == "vault":
            vault_patch(args.vault_addr, vault_token, args.vault_path, {args.vault_app_id_key: str(app["id"]), args.vault_key_key: str(app["pem"])}, vault_caps)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                run_store(store_commands(args.store, *write_files(app, Path(tmp) / "app"), args))
            print("넣었습니다: " + (f"Secret {args.namespace}/{SECRET_NAME}" if args.store == "kubectl" else f"Vault {args.vault_path} 의 {args.vault_app_id_key}, {args.vault_key_key}"))
    except (RuntimeError, OSError) as e:
        # 여기서 실패하면 키를 잃는다. 앱은 GitHub 에 남아 있으니 앱 설정에서 새 키를 만들거나 앱을 지우고 다시 한다.
        print(f"저장 실패: {e}\n앱은 만들어졌습니다: {app.get('html_url')} (앱 설정 › Credentials › Key pairs › New key 로 키를 새로 받아 --app-id, --key-file 로 다시 넣으세요)", file=sys.stderr)
        return 1

    install = f"{args.github_url.rstrip('/')}/apps/{app['slug']}/installations/new" if app.get("slug") else None
    print(f"앱: {app.get('html_url') or '(GitHub 설정 › Developer settings › GitHub Apps)'} (ID {app['id']})")
    print(f"다음: 앱을 저장소에 설치하세요 → {install or '앱 화면의 Install App'}")
    wanted = repos_of(args.connections)
    print("  'Only select repositories' 로 " + (", ".join(wanted) if wanted else "연결 목록(repos.json)에 있는 저장소") + " 만 고릅니다.")
    print("  그 뒤 chat-gateway 를 다시 띄우면 로그의 auth 가 app 으로, 연결마다 probe 가 200 으로 나옵니다.")
    if install and not args.no_browser:
        webbrowser.open(install)
    return 0


if __name__ == "__main__":
    sys.exit(main())
