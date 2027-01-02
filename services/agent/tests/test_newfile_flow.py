"""새 리소스 수정안의 흐름: 가짜 저장소·Argo CD 로 찾기 → 새 파일·kustomization 커밋 → 렌더 검사 → CI → 준비됨. 모델은 부르지 않는다."""

import asyncio
from types import SimpleNamespace as NS

import pytest

try:
    from app import fixcheck, handoff, main, newfile
    from app.argocd import Owner, Source
    from app.locate import Found
except Exception:  # noqa: BLE001 — 서비스 의존성이 없으면 건너뛴다
    main = None
pytestmark = pytest.mark.skipif(main is None, reason="agent 의존성 없음")

from test_newfile import page  # noqa: E402
from test_revise_flow import Runs  # noqa: E402

KUST = "resources:\n- d.yaml\n"


def go(monkeypatch, *, render_ok=True):
    h = handoff.from_page(page())
    runs = Runs({"id": "abcdef012345", "state": "queued", "kind": "config", "handoff": h, "attempts": 0, "history": [], "error": None, "work": {}})
    commits, llm = [], []

    async def locate_new(hd, argo, gw):
        src = Source("dir", "o/deploy", "shop/base", "main", 0)
        return newfile.Place(Found("workloads", "o/deploy", "shop/base/service-cart-api.yaml", "main", "", Owner("shop", "Service", "shop", "cart-api"), src),
                             "shop/base/kustomization.yaml")

    async def read(conn, path, ref=None):
        return (KUST, "k") if path.endswith("kustomization.yaml") else None

    async def commit(gw, conn, base, branch, path, content, msg):
        commits.append((path, content))
        return "base0", f"c{len(commits)}"

    async def render(argo, dry, app, src, base, new, target):
        assert (base, new, target["name"]) == ("base0", "c2", "cart-api")
        return fixcheck.Result(ok=render_ok, errors=[] if render_ok else ["다른 리소스가 바뀝니다"])

    async def ci(*a):
        return "success", ""

    async def discard(*a):
        pass

    async def model(*a, **k):
        llm.append(1)

    async def conns():
        return {}

    async def zero():
        return 0.0

    monkeypatch.setattr(main.newfile, "locate_new", locate_new)
    monkeypatch.setattr(main.newfile, "render_check", render)
    monkeypatch.setattr(main.g, "_llm", model)
    for name, fn in (("commit", commit), ("ci_result", ci), ("discard_branch", discard)):
        monkeypatch.setattr(main.fixwork, name, fn)
    monkeypatch.setattr(main.settings, "fix_enabled", True)
    state = NS(fixes=runs, fix_blocked=None, fix_pending=False, fix_tools=(None, NS(read=read, connections=conns), None), ledger=NS(spent_today=zero))
    asyncio.run(main._run_fix(state, "abcdef012345"))
    return runs.run, commits, llm


def test_create_flow_commits_file_and_kustomization(monkeypatch):
    run, commits, llm = go(monkeypatch)
    assert run["state"] == "ready" and not llm
    assert commits == [("shop/base/service-cart-api.yaml", page()["create"]["manifest"]),
                       ("shop/base/kustomization.yaml", KUST + "- service-cart-api.yaml\n")]
    assert "+kind: Service" in run["patch"] and "+- service-cart-api.yaml" in run["patch"]
    assert run["work"]["create"] and run["work"]["title"] == "새 Service shop/cart-api"


def test_create_flow_render_failure_ends_without_retry(monkeypatch):
    run, commits, _ = go(monkeypatch, render_ok=False)
    assert run["state"] == "failed" and len(commits) == 2
