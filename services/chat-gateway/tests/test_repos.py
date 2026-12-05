import pytest

from app.repos import check, parse, resolve

CONNS = parse({
    "policy": {"repo": "acme/platform", "file": "policies/learned.yaml", "pull_request": True},
    "workloads": {"repo": "acme/deploy", "paths": ["*/*/*.yaml"], "deny": ["aiops/*", ".github/*"], "direct_commit": True, "pull_request": True},
    "model": {"repo": "acme/deploy", "file": "mlops/serve/isvc.yaml", "direct_commit": True},
})
SHA = "a" * 40
PUT = {"message": "m", "content": "eA=="}


def ok(name, method, rest, query=None, body=None):
    return check(CONNS[name], method, rest, query or {}, body) is None


def test_policy_connection_is_pull_request_only():
    assert ok("policy", "GET", "git/ref/heads/main")
    assert ok("policy", "POST", "git/refs", body={"ref": "refs/heads/policy/abc123", "sha": SHA})
    assert ok("policy", "GET", "contents/policies/learned.yaml", {"ref": "main"})
    assert ok("policy", "PUT", "contents/policies/learned.yaml", body={**PUT, "branch": "policy/abc123"})
    assert ok("policy", "POST", "pulls", body={"title": "t", "head": "policy/abc123", "base": "main", "body": "b"})
    # 기본 브랜치에 바로 쓰기, 다른 파일, 다른 이름의 브랜치는 안 된다
    assert not ok("policy", "PUT", "contents/policies/learned.yaml", body=PUT)
    assert not ok("policy", "PUT", "contents/policies/learned.yaml", body={**PUT, "branch": "main"})
    assert not ok("policy", "PUT", "contents/policies/other.yaml", body={**PUT, "branch": "policy/abc123"})
    assert not ok("policy", "PUT", "contents/.github/workflows/ci.yml", body={**PUT, "branch": "policy/abc123"})
    assert not ok("policy", "POST", "git/refs", body={"ref": "refs/heads/release", "sha": SHA})
    assert not ok("policy", "POST", "git/refs", body={"ref": "refs/heads/policy/", "sha": SHA})
    assert not ok("policy", "POST", "git/refs", body={"ref": "refs/tags/policy/x", "sha": SHA})
    assert not ok("policy", "POST", "pulls", body={"title": "t", "head": "policy/abc123", "base": "release"})
    assert not ok("policy", "POST", "pulls", body={"title": "t", "head": "main", "base": "main"})


def test_only_known_calls():
    for method, rest in [("GET", ""), ("GET", "actions/secrets"), ("POST", "merges"), ("PUT", "pulls/1/merge"), ("GET", "git/ref/heads/release"),
                         ("POST", "contents/policies/learned.yaml"), ("GET", "contents/"), ("GET", "contents/../../other/repo")]:
        assert not ok("policy", method, rest, body={} if method != "GET" else None), (method, rest)
    assert not ok("policy", "PUT", "contents/policies/learned.yaml", body={**PUT, "branch": "policy/x", "committer": {"name": "x"}})
    assert not ok("policy", "GET", "contents/policies/learned.yaml", {"ref": "release"})
    assert ok("policy", "GET", "contents/policies/learned.yaml", {"ref": SHA[:12]})


def test_workloads_direct_commit_and_deny():
    assert ok("workloads", "PUT", "contents/demo/demo-app/deployment.yaml", body=PUT)
    assert ok("workloads", "GET", "commits", {"sha": "main", "per_page": "2", "path": "demo/demo-app/deployment.yaml"})
    assert not ok("workloads", "GET", "commits", {"sha": "main", "path": "aiops/n8n/deployment.yaml"})
    assert not ok("workloads", "GET", "commits", {"sha": "main"})
    assert not ok("workloads", "PUT", "contents/aiops/n8n/deployment.yaml", body=PUT)
    assert not ok("workloads", "PUT", "contents/demo/demo-app/run.sh", body=PUT)
    assert not ok("model", "PUT", "contents/demo/demo-app/deployment.yaml", body=PUT)
    assert not ok("model", "POST", "git/refs", body={"ref": "refs/heads/policy/x", "sha": SHA})


def test_resolve_fills_file_and_default_branch():
    conn = parse({"policy": {"repo": "a/b", "branch": "trunk", "file": "p/learned.yaml", "pull_request": True}})["policy"]
    assert resolve(conn, "contents/@file", {"ref": "@default"}, None) == ("contents/p/learned.yaml", {"ref": "trunk"}, None)
    assert resolve(conn, "git/ref/heads/@default", {}, None)[0] == "git/ref/heads/trunk"
    rest, query, body = resolve(conn, "pulls", {}, {"title": "t", "head": "policy/x", "base": "@default"})
    assert check(conn, "POST", rest, query, body) is None and body["base"] == "trunk"
    assert check(CONNS["workloads"], "GET", *resolve(CONNS["workloads"], "contents/@file", {}, None)[:2], None) is not None  # 파일이 없는 연결


def test_parse_rejects_bad_config():
    for bad in [{"x": {"repo": "no-slash", "paths": ["a"]}}, {"x": {"repo": "a/b"}}, {"x": {"repo": "a/b", "paths": ["../x"]}},
                {"x": {"repo": "a/b", "paths": ["a"], "token": "t"}}, {"Bad Name": {"repo": "a/b", "paths": ["a"]}},
                {"x": {"repo": "a/b", "paths": ["a"], "branch_prefix": "policy"}}]:
        with pytest.raises(ValueError):
            parse(bad)
    assert "token" not in str(CONNS["policy"].public())


def test_broker_app_mode_scopes_token_to_repo_and_call():
    """가짜 GitHub 로 App 방식 전체: JWT → 설치 찾기 → 저장소 하나·필요한 권한의 토큰 → 호출. 토큰은 다시 쓴다."""
    import asyncio

    import jwt
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.repos import Broker

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    seen: list = []

    async def installation(req):
        claims = jwt.decode(req.headers["Authorization"].removeprefix("Bearer "), key.public_key(), algorithms=["RS256"])
        seen.append(("install", claims["iss"]))
        return web.json_response({"id": 77})

    async def tokens(req):
        seen.append(("token", await req.json()))
        return web.json_response({"token": f"ghs_{len(seen)}"}, status=201)

    async def ref(req):
        seen.append(("ref", req.headers["Authorization"]))
        return web.json_response({"object": {"sha": SHA}})

    async def pulls(req):
        seen.append(("pulls", req.headers["Authorization"]))
        return web.json_response({"number": 5}, status=201)

    async def run():
        app = web.Application()
        app.router.add_get("/repos/acme/platform/installation", installation)
        app.router.add_post("/app/installations/77/access_tokens", tokens)
        app.router.add_get("/repos/acme/platform/git/ref/heads/main", ref)
        app.router.add_post("/repos/acme/platform/pulls", pulls)
        async with TestServer(app) as server:
            import aiohttp

            broker = Broker(connections=CONNS, app_id="123", app_key=pem, api=str(server.make_url("")).rstrip("/"))
            async with aiohttp.ClientSession() as s:
                assert broker.mode == "app"
                assert await broker.call(s, CONNS["policy"], "GET", "git/ref/heads/main", {}, None) == (200, {"object": {"sha": SHA}})
                assert (await broker.call(s, CONNS["policy"], "GET", "git/ref/heads/main", {}, None))[0] == 200
                assert await broker.call(s, CONNS["policy"], "POST", "pulls", {}, {"title": "t"}) == (201, {"number": 5})
                # 앱이 설치되지 않은 저장소: GitHub 에 호출하지 않고 이유를 돌려준다
                status, data = await broker.call(s, CONNS["model"], "GET", "git/ref/heads/main", {}, None)
                assert status == 502 and "설치" in data["message"]
                assert (await Broker(connections=CONNS).call(s, CONNS["policy"], "GET", "git/ref/heads/main", {}, None))[0] == 503

    asyncio.run(run())
    kinds = [k for k, _ in seen]
    assert kinds == ["install", "token", "ref", "ref", "token", "pulls"]  # 설치 조회 한 번, 같은 권한의 토큰은 다시 쓴다
    assert seen[0][1] == "123"
    assert seen[1][1] == {"repositories": ["platform"], "permissions": {"contents": "read"}}
    assert seen[4][1] == {"repositories": ["platform"], "permissions": {"pull_requests": "write"}}
    assert seen[2][1] == "Bearer ghs_2" and seen[5][1] == "Bearer ghs_5"


def test_file_per_item():
    conns = parse({"policy": {"repo": "me/homelab", "file": "policies/learned-{name}.yaml", "pull_request": True}})
    c = conns["policy"]
    assert c.paths == ("policies/learned-*.yaml",)
    rest, _, _ = resolve(c, "contents/@file:f96cb2ef592f", {}, None)
    assert rest == "contents/policies/learned-f96cb2ef592f.yaml"
    assert check(c, "GET", rest, {}, None) is None
    # 틀린 이름·이름 없는 @file 은 바뀌지 않고, check 가 거절한다
    for bad in ("contents/@file:../x", "contents/@file:A_B", "contents/@file"):
        r, _, _ = resolve(c, bad, {}, None)
        assert r == bad and check(c, "GET", r, {}, None) is not None
    with pytest.raises(ValueError):
        parse({"p": {"repo": "me/h", "file": "a/{name}-{name}.yaml", "pull_request": True}})

