"""GitHub App 설치 스크립트: 매니페스트, state 검사, 코드 교환, 저장 명령."""

import argparse
import importlib.util
import io
import json
import stat
import urllib.error
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("github_app_setup", Path(__file__).parent.parent / "tools" / "github_app_setup.py")
setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup)

PEM = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def opener(body, seen=None):
    def _open(req, timeout=0):
        if seen is not None:
            seen.append((req.get_method(), req.full_url))
        return _Resp(json.dumps(body).encode())
    return _open


def flow(body=None, seen=None):
    return setup.Flow("https://github.example/settings/apps/new?state=s3cret", setup.manifest("n", "https://h", "http://127.0.0.1:1/callback"),
                      "s3cret", "https://api.example", opener(body or {"id": 42, "pem": PEM, "slug": "n"}, seen))


def test_manifest_asks_only_what_the_broker_uses():
    m = setup.manifest("kube-chatops-x", "https://example.com", "http://127.0.0.1:9/callback")
    assert m["default_permissions"] == {"contents": "write", "pull_requests": "write", "metadata": "read"}
    assert m["public"] is False and m["default_events"] == []
    assert m["hook_attributes"] == {"url": "https://example.com", "active": False}  # 웹훅은 끈다


def test_new_app_url_for_user_and_org():
    assert setup.new_app_url("https://github.com", None, "a b") == "https://github.com/settings/apps/new?state=a%20b"
    assert setup.new_app_url("https://github.com", "my org", "s") == "https://github.com/organizations/my%20org/settings/apps/new?state=s"


def test_start_page_escapes_the_manifest():
    page = setup.start_page("https://github.com/x?state=\"><script>", {"name": "<b>\"x\""})
    assert "<script>document" in page and "\"><script>" not in page and "<b>" not in page
    assert "&quot;name&quot;" in page


def test_callback_needs_the_right_state_and_runs_once():
    seen = []
    f = flow(seen=seen)
    assert f.handle("/callback?code=abc&state=wrong")[0] == 400
    assert f.handle("/callback?code=abc")[0] == 400
    assert not f.done.is_set() and seen == []
    assert f.handle("/callback?code=abc123&state=s3cret")[0] == 200
    assert seen == [("POST", "https://api.example/app-manifests/abc123/conversions")]
    assert f.app["id"] == 42 and f.done.is_set()
    assert f.handle("/callback?code=abc123&state=s3cret")[0] == 409
    assert f.handle("/other")[0] == 404
    assert "manifest" in f.handle("/")[1]


def test_callback_never_shows_the_key():
    f = flow()
    assert "PRIVATE KEY" not in f.handle("/callback?code=abc&state=s3cret")[1]


@pytest.mark.parametrize("code", ["", "../x", "a/b", "a?b=1", "x" * 201])
def test_convert_rejects_odd_codes(code):
    with pytest.raises(ValueError):
        setup.convert("https://api.example", code, opener({"id": 1, "pem": PEM}))


def test_convert_reports_github_refusal_and_bad_bodies():
    def refuse(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
    with pytest.raises(RuntimeError, match="404"):
        setup.convert("https://api.example", "abc", refuse)
    with pytest.raises(RuntimeError):
        setup.convert("https://api.example", "abc", opener({"id": 1}))
    f = flow(body={"message": "nope"})
    assert f.handle("/callback?code=abc&state=s3cret")[0] == 502 and f.app is None and f.error


def test_files_are_owner_only(tmp_path):
    app_id, key = setup.write_files({"id": 42, "pem": PEM}, tmp_path / "out")
    assert app_id.read_text() == "42" and key.read_text() == PEM
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and stat.S_IMODE(key.parent.stat().st_mode) == 0o700


def test_store_commands_pass_paths_not_values():
    args = argparse.Namespace(context="c1", namespace="ns", vault_path="secret/a/b", vault_app_id_key="github_app_id", vault_key_key="github_app_private_key")
    k = setup.store_commands("kubectl", Path("/t/app_id"), Path("/t/private_key"), args)
    assert k[0][:8] == ["kubectl", "--context", "c1", "-n", "ns", "create", "secret", "generic"]
    assert "--from-file=private_key=/t/private_key" in k[0] and "--dry-run=client" in k[0] and k[1][-3:] == ["apply", "-f", "-"]
    assert setup.store_commands("files", Path("a"), Path("b"), args) == []


def test_repos_of_reads_the_connection_list(tmp_path):
    f = tmp_path / "repos.json"
    f.write_text(json.dumps({"model": {"repo": "o/a"}, "workloads": {"repo": "o/a"}, "policy": {"repo": "o/b"}}))
    assert setup.repos_of(str(f)) == ["o/a", "o/b"]
    assert setup.repos_of(str(tmp_path / "none.json")) == [] and setup.repos_of(None) == []


def _vault(replies):
    """(상태, 본문) 을 차례로 돌려주는 가짜 Vault. 본문이 bytes 면 그대로 (JSON 이 아닌 응답)."""
    seen, left = [], list(replies)

    def _open(req, timeout=0):
        seen.append((req.get_method(), req.full_url.split("/v1/")[1], req.headers.get("Content-type"), json.loads(req.data) if req.data else None))
        assert req.headers["X-vault-token"] == "tok" and req.headers["User-agent"] == setup.UA
        status, body = left.pop(0)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(raw))
        r = _Resp(raw)
        r.status = status
        return r
    return seen, _open


P = "secret/kube-chatops/mlops"


def test_vault_check_passes_writers_and_stops_everyone_else():
    for caps in (["root"], ["patch"], ["read", "update"], ["create", "update"]):
        seen, o = _vault([(200, {"data": {"capabilities": caps}})])
        assert setup.vault_check("https://v/", "tok", P, o) == caps
        assert seen == [("POST", "sys/capabilities-self", "application/json", {"paths": ["secret/data/kube-chatops/mlops"]})]
    with pytest.raises(RuntimeError, match="쓸 수 없습니다"):
        setup.vault_check("https://v", "tok", P, _vault([(200, {"capabilities": ["read"]})])[1])
    with pytest.raises(RuntimeError, match="토큰"):
        setup.vault_check("https://v", "tok", P, _vault([(403, {"errors": ["permission denied"]})])[1])
    with pytest.raises(RuntimeError, match="마운트/경로"):
        setup.vault_check("https://v", "tok", "secret", _vault([])[1])


def test_vault_behind_a_login_proxy_is_reported_as_such():
    # 2026-12-05: Cloudflare 가 403 "error code: 1010" 을, Access 가 로그인 화면으로 302 를 돌려줬다
    for reply in ((403, b"error code: 1010\n"), (302, b"<html>Sign in</html>")):
        with pytest.raises(RuntimeError, match="port-forward"):
            setup.vault_check("https://v", "tok", P, _vault([reply])[1])


def test_vault_patch_adds_keys_without_reading():
    seen, o = _vault([(200, {})])
    setup.vault_patch("https://v", "tok", P, {"a": "1"}, ["patch"], o)
    assert seen == [("PATCH", "secret/data/kube-chatops/mlops", "application/merge-patch+json", {"data": {"a": "1"}})]
    seen, o = _vault([(404, {"errors": []}), (200, {})])
    setup.vault_patch("https://v", "tok", P, {"a": "1"}, ["root"], o)
    assert [(m, c) for m, _, c, _ in seen] == [("PATCH", "application/merge-patch+json"), ("POST", "application/json")]


def test_vault_without_patch_merges_and_writes_that_version_only():
    seen, o = _vault([(200, {"data": {"data": {"old": "keep", "a": "0"}, "metadata": {"version": 7}}}), (200, {})])
    setup.vault_patch("https://v", "tok", P, {"a": "1"}, ["read", "update"], o)
    assert seen[1] == ("POST", "secret/data/kube-chatops/mlops", "application/json", {"data": {"old": "keep", "a": "1"}, "options": {"cas": 7}})
    with pytest.raises(RuntimeError, match="403"):
        setup.vault_patch("https://v", "tok", P, {"a": "1"}, ["patch"], _vault([(403, {"errors": ["denied"]})])[1])


def test_existing_app_is_stored_without_creating_one(tmp_path, capsys):
    key = tmp_path / "k.pem"
    key.write_text(PEM)
    assert setup.main(["--app-id", "4242", "--key-file", str(key), "--store", "files", "--out", str(tmp_path / "o"), "--no-browser"]) == 0
    assert (tmp_path / "o" / "app_id").read_text() == "4242" and (tmp_path / "o" / "private_key").read_text() == PEM
    assert "PRIVATE KEY" not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        setup.main(["--app-id", "4242", "--store", "files"])
