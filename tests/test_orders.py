"""Order creation, pricing and idempotency."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import DEFAULT_TOTAL_MINOR, create_order, logged_events, pay


def test_create_order_prices_from_the_catalogue(client: TestClient) -> None:
    order = create_order(client)
    assert order["total_minor"] == DEFAULT_TOTAL_MINOR
    assert order["currency"] == "GBP"
    assert order["status"] == "CREATED"
    assert order["display_id"].startswith("ORD-")


def test_order_created_log_uses_the_original_field_names(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    create_order(client)
    created = [e for e in logged_events(capsys) if e["event"] == "ORDER_CREATED"][0]
    assert created["service"] == "order-service"
    assert created["merchant"] == "4f2a-camden"
    assert created["device"] == "kiosk-cmdn-01"
    assert created["currency"] == "GBP"
    assert created["total_minor"] == DEFAULT_TOTAL_MINOR
    assert created["status"] == "CREATED"


def test_replaying_an_idempotency_key_returns_the_original_order(client: TestClient) -> None:
    """Contract v2.4: the key is a body field, e.g. session id plus counter."""
    first = create_order(client, idempotency_key="6f1c9a02-1")
    second = create_order(client, idempotency_key="6f1c9a02-1")
    assert first["order_id"] == second["order_id"]
    assert first["display_id"] == second["display_id"]


def test_different_idempotency_keys_create_different_orders(client: TestClient) -> None:
    first = create_order(client, idempotency_key="6f1c9a02-1")
    second = create_order(client, idempotency_key="6f1c9a02-2")
    assert first["order_id"] != second["order_id"]
    assert first["display_id"] != second["display_id"]


def test_unknown_sku_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/orders",
        json={
            "device_id": "kiosk-cmdn-01",
            "idempotency_key": "6f1c9a02-9",
            "merchant_id": "4f2a-camden",
            "currency": "GBP",
            "lines": [{"sku": "UNICORN_TEARS", "qty": 1}],
        },
    )
    assert response.status_code == 400
    assert "UNICORN_TEARS" in response.json()["detail"]


def test_payment_amount_must_match_the_order_total(client: TestClient) -> None:
    order = create_order(client)
    response = client.post("/payments", json={"order_id": order["order_id"], "amount_minor": 1})
    assert response.status_code == 400


def test_payment_for_an_unknown_order_is_404(client: TestClient) -> None:
    response = client.post("/payments", json={"order_id": "does-not-exist", "amount_minor": 2460})
    assert response.status_code == 404


def test_paying_twice_is_rejected(client: TestClient) -> None:
    order = create_order(client)
    assert pay(client, order, "silent").status_code == 202
    assert pay(client, order, "silent").status_code == 409
