import asyncio

import pytest

from app import handoff, newfile
from app.gateway import Denied
from app.locate import NotTarget

SVC = "apiVersion: v1\nkind: Service\nmetadata:\n  name: cart-api\nspec:\n  selector: {app: cart}\n  ports: [{port: 80}]\n"
TARGET = {"kind": "Service", "namespace": "shop", "name": "cart-api"}


def page(manifest=SVC, kind="Service"):
    return {"category": "config", "targets": [{**TARGET, "kind": kind}], "hypothesis": "새 Service shop/cart-api 를 저장소에 더한다",
            "evidence": [], "frames": [], "create": {"manifest": manifest},
            "done_when": {"language": "promql", "query": 'count(kube_service_created{namespace="shop",service="cart-api"})', "op": ">=",
                          "threshold": 1, "window": "30m"}}


def test_from_page_keeps_valid_create_only():
    h = handoff.from_page(page())
    assert h and h["create"]["manifest"] == SVC
    assert handoff.from_page(page(SVC.replace("cart-api", "other"))) is None  # 이름이 다름
    assert handoff.from_page(page(SVC + "---\n" + SVC)) is None  # 둘
    assert handoff.from_page(page(SVC.replace("Service", "Secret"), kind="Secret")) is None  # 받지 않는 종류
    assert handoff.from_page(page("x" * 7000)) is None
    assert handoff.from_page(page(SVC.replace("name: cart-api", "name: cart-api\n  namespace: other"))) is None
    plain = page()
    del plain["create"]
    assert "create" not in handoff.from_page(plain)


def test_add_to_kustomization_keeps_other_lines():
    text = "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - deployment.yaml  # 앱\n  - service.yaml\nimages:\n  - name: x\n"
    out = newfile.add_to_kustomization(text, "service-cart-api.yaml")
    assert out == text.replace("  - service.yaml\n", "  - service.yaml\n  - service-cart-api.yaml\n")
    flat = "resources:\n- a.yaml\n- b.yaml"
    assert newfile.add_to_kustomization(flat, "c.yaml") == "resources:\n- a.yaml\n- b.yaml\n- c.yaml\n"
    assert newfile.add_to_kustomization(out, "service-cart-api.yaml") == out
    with pytest.raises(ValueError):
        newfile.add_to_kustomization("resources: [a.yaml]\n", "c.yaml")
    with pytest.raises(ValueError):
        newfile.add_to_kustomization("kind: Kustomization\n", "c.yaml")


def test_check_rendered_one_new_resource():
    dep = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "cart", "namespace": "shop"}}
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "cart-api", "namespace": "shop"}}
    assert newfile.check_rendered([dep], [dep, svc], TARGET).ok
    nons = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "cart-api"}}
    assert newfile.check_rendered([dep], [dep, nons], TARGET).ok
    r = newfile.check_rendered([dep], [{**dep, "spec": {"replicas": 2}}, svc], TARGET)
    assert not r.ok and "~Deployment shop/cart" in r.errors[0]
    assert not newfile.check_rendered([dep], [dep], TARGET).ok


class Argo:
    def __init__(self, apps):
        self._apps = apps

    async def apps(self):
        return self._apps

    async def app(self, name):
        return next(a for a in self._apps if a["metadata"]["name"] == name)


class Gw:
    def __init__(self, files, allowed=("shop/",)):
        self.files, self.allowed = files, allowed

    async def connections(self):
        return {"workloads": {"role": "manifests", "repo": "o/deploy", "branch": "main"}}

    async def read(self, conn, path, ref=None):
        if not path.startswith(self.allowed):
            raise Denied("no")
        return (self.files[path], "sha") if path in self.files else None

    async def listdir(self, conn, path, ref=None):
        if not path.startswith(self.allowed):
            raise Denied("no")
        return [{"name": p.rsplit("/", 1)[1], "path": p} for p in self.files if p.rsplit("/", 1)[0] == path]


def app(name, path, dest, res=()):
    return {"metadata": {"name": name}, "spec": {"source": {"repoURL": "https://github.com/o/deploy", "path": path, "targetRevision": "main"},
                                                 "destination": {"namespace": dest}},
            "status": {"resources": [{"kind": k, "namespace": "shop", "name": n} for k, n in res]}}


def test_locate_new_picks_app_of_namespace_and_kustomization():
    apps = [app("other", "other", "other"), app("shop-extra", "shop/extra", "", [("ConfigMap", "x")]),
            app("shop", "shop/base", "shop", [("Deployment", "cart"), ("Service", "cart")])]
    files = {"shop/base/kustomization.yaml": "resources:\n- d.yaml\n", "shop/base/d.yaml": "kind: Deployment\n"}
    p = asyncio.run(newfile.locate_new(handoff.from_page(page()), Argo(apps), Gw(files)))
    assert (p.found.owner.app, p.found.path, p.kustomization) == ("shop", "shop/base/service-cart-api.yaml", "shop/base/kustomization.yaml")


def test_locate_new_reasons():
    h = handoff.from_page(page())
    with pytest.raises(NotTarget, match="맡는 Argo CD 앱이 없습니다"):
        asyncio.run(newfile.locate_new(h, Argo([app("other", "other", "other")]), Gw({})))
    with pytest.raises(NotTarget, match="이미 Argo CD 가 관리합니다"):
        asyncio.run(newfile.locate_new(h, Argo([app("shop", "shop/base", "shop", [("Service", "cart-api")])]), Gw({})))
    with pytest.raises(NotTarget, match="이미 있습니다"):
        asyncio.run(newfile.locate_new(h, Argo([app("shop", "shop/base", "shop")]), Gw({"shop/base/service-cart-api.yaml": SVC})))
    with pytest.raises(NotTarget, match="다루는 연결이 없음"):
        asyncio.run(newfile.locate_new(h, Argo([app("shop", "shop/base", "shop")]), Gw({}, allowed=("x/",))))
    # 대상 네임스페이스가 다른 앱에는 namespace 를 적은 YAML 만 둔다
    with pytest.raises(NotTarget, match="namespace 를 적으면"):
        asyncio.run(newfile.locate_new(h, Argo([app("mixed", "shop/m", "", [("ConfigMap", "x")])]), Gw({})))
