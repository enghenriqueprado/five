"""The fake POS itself, and the POS_IDEMPOTENCY_KEY change."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.store.bigquery_mirror import flatten_row
from tests.conftest import build_client, build_fixed_client, create_order, logged_events, pay


def send(
    client: TestClient,
    external_id: str,
    behaviour: str = "silent",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "external_id": external_id,
        "location": "camden",
        "items": [{"plu": "LATTE_L", "qty": 1}],
        "test_behaviour": behaviour,
    }
    return client.post("/fake-kitchry/v2/orders", json=body, headers=headers)


def test_queues_and_returns_a_vendor_ref(client: TestClient) -> None:
    response = send(client, "ORD-9001")
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert body["vendor_ref"].startswith("ktc_q_")
    assert len(body["vendor_ref"]) == len("ktc_q_") + 6
    assert body["received_at"].endswith("Z")


def test_idempotency_key_returns_the_original_queue_entry(client: TestClient) -> None:
    headers = {"Idempotency-Key": "7c1f-order-uuid"}
    first = send(client, "ORD-9002", headers=headers)
    second = send(client, "ORD-9002", headers=headers)

    assert first.json()["vendor_ref"] == second.json()["vendor_ref"]
    assert second.status_code == 202


def test_pos_idempotency_key_is_sent_only_when_the_flag_is_on() -> None:
    with build_fixed_client() as client:
        order = create_order(client)
        pay(client, order, "silent")
        assert order["order_id"] in client.app.state.ctx.fake_kitchry.idempotency

    with build_client() as client:
        order = create_order(client)
        pay(client, order, "silent")
        # Contract v2.4 sends no key, so Kitchry has nothing to match a retry
        # against and a retried send becomes a second kitchen order.
        assert client.app.state.ctx.fake_kitchry.idempotency == {}


def test_header_overrides_the_body_behaviour(client: TestClient) -> None:
    send(client, "ORD-9003", "accept_fast", headers={"X-Test-Behaviour": "silent"})
    assert client.app.state.ctx.fake_kitchry.orders["ORD-9003"].behaviour == "silent"


def test_status_lookup_404s_for_an_unknown_order(client: TestClient) -> None:
    response = client.get("/fake-kitchry/v2/orders/ORD-nope")
    assert response.status_code == 404
    assert response.json()["status"] == "unknown"


def test_status_lookup_is_not_part_of_the_contract_today(as_is_client: TestClient) -> None:
    response = as_is_client.get("/fake-kitchry/v2/orders/ORD-8842")
    assert response.status_code == 501


def test_status_lookup_reports_queued_then_accepted(client: TestClient) -> None:
    order = create_order(client)
    pay(client, order, "silent")

    response = client.get(f"/fake-kitchry/v2/orders/{order['display_id']}")
    assert response.status_code == 200
    assert response.json()["status"] == "queued"

    client.app.state.ctx.fake_kitchry.orders[order["display_id"]].status = "accepted"
    assert client.get(f"/fake-kitchry/v2/orders/{order['display_id']}").json()["status"] == (
        "accepted"
    )


def test_error_5xx_is_never_queued(client: TestClient) -> None:
    response = send(client, "ORD-9004", "error_5xx")
    assert response.status_code == 503
    assert "ORD-9004" not in client.app.state.ctx.fake_kitchry.orders


def test_healthcheck_job_pings_the_pos(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    response = client.post(
        "/internal/healthcheck", headers={"X-Internal-Secret": "test-internal-secret"}
    )
    assert response.json() == {"vendor": "kitchry", "http": 200, "healthy": True}

    healthcheck = [e for e in logged_events(capsys) if e["event"] == "POS_HEALTHCHECK"][0]
    assert healthcheck["service"] == "pos-gateway"
    assert healthcheck["http"] == 200
    assert healthcheck["duration_ms"] >= 0


def test_bigquery_mirror_is_a_no_op_when_disabled(client: TestClient) -> None:
    mirror = client.app.state.ctx.store.mirror
    assert mirror.enabled is False
    mirror.write("kiosk_order", {"id": "x"})  # must not raise or connect


def test_bigquery_rows_are_flat_and_typed() -> None:
    from datetime import datetime, timezone

    from app.domain import OrderStatus

    row = flatten_row(
        {
            "id": "abc",
            "status": OrderStatus.ACCEPTED,
            "total_minor": 2460,
            "created_at": datetime(2026, 7, 24, 13, 14, 44, tzinfo=timezone.utc),
            "payload": {"vendor_ref": "ktc_q_ab12cd", "reason": None},
            "resolved_at": None,
        }
    )
    assert row["status"] == "ACCEPTED"
    assert row["created_at"] == "2026-07-24T13:14:44Z"
    assert row["total_minor"] == 2460
    assert isinstance(row["payload"], str)  # the one JSON column
    assert row["resolved_at"] is None
