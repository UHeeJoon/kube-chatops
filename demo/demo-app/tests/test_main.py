"""demo-app 단위 테스트. 코드 수정안의 판정 검사(CI job demo-app)가 이 폴더를 돌린다."""

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture(autouse=True)
def _reset():
    main.state.update(latency_ms=0, error_rate=0.0, leak_kb_per_req=0)
    main.leak.clear()
    yield
    main.state.update(latency_ms=0, error_rate=0.0, leak_kb_per_req=0)
    main.leak.clear()


client = TestClient(main.app, raise_server_exceptions=False)


def test_health():
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_order():
    r = client.get("/api/orders/7")
    assert r.status_code == 200
    body = r.json()
    assert body["order_id"] == 7 and body["status"] == "shipped" and 10 <= body["amount"] <= 500


def test_order_with_id_ending_in_zero_does_not_divide_by_zero():
    r = client.get("/api/orders/10")
    assert r.status_code == 200
    body = r.json()
    assert body["per_bundle"] == body["amount"]


def test_order_id_must_be_int():
    assert client.get("/api/orders/abc").status_code == 422


def test_error_rate_one_fails_every_order():
    main.state["error_rate"] = 1.0
    r = client.get("/api/orders/1")
    assert r.status_code == 503 and r.json() == {"detail": "upstream unavailable"}


def test_chaos_bounds_and_reset():
    assert client.post("/chaos/latency?ms=999999").json()["value"] == 10000
    assert client.post("/chaos/error?rate=5").json()["value"] == 1.0
    assert client.post("/chaos/leak?mb=100").json()["value"] == 10 * 1024
    assert client.post("/chaos/reset").json()["state"] == {"latency_ms": 0, "error_rate": 0.0, "leak_kb_per_req": 0}


def test_chaos_token(monkeypatch):
    monkeypatch.setattr(main, "CHAOS_TOKEN", "t")
    assert client.post("/chaos/reset").status_code == 401
    assert client.post("/chaos/reset", headers={"x-chaos-token": "t"}).status_code == 200


def test_metrics_use_route_template():
    client.get("/api/orders/42")
    text = client.get("/metrics").text
    assert 'path="/api/orders/{order_id}"' in text and 'path="/api/orders/42"' not in text
