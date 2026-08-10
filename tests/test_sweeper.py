"""The sweeper, including the status-lookup fallback (POS_STATUS_LOOKUP)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import (
    build_client,
    build_fixed_client,
    create_order,
    get_order,
    logged_events,
    pay,
    sweep,
)


def test_sweep_requires_the_internal_secret(client: TestClient) -> None:
    assert client.post("/internal/sweep").status_code == 401
    assert sweep(client, secret="nope").status_code == 401


def test_sweep_ignores_orders_before_their_deadline(client: TestClient) -> None:
    order = create_order(client)
    pay(client, order, "silent")

    result = sweep(client).json()

    assert result["candidates"] == 0
    assert get_order(client, order["order_id"])["status"] == "SENT_TO_POS"


def test_sweep_expires_and_voids_past_the_deadline() -> None:
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")

        result = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert result["expired"] == 1
    assert result["details"][0]["pos_status"] == "queued"
    assert result["details"][0]["resolution"] == "EXPIRED_NO_RESPONSE"
    assert final["status"] == "EXPIRED_NO_RESPONSE"
    assert final["payment_state"] == "VOIDED"


def test_sweep_is_idempotent() -> None:
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")

        first = sweep(client).json()
        second = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert first["expired"] == 1
    assert second["candidates"] == 0
    assert second["expired"] == 0
    assert final["status"] == "EXPIRED_NO_RESPONSE"


def test_sweep_captures_when_the_pos_accepted_but_the_webhook_was_lost(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The distinction the status lookup exists to make: Kitchry accepted,
    the webhook never arrived, so the customer gets their food, not a void."""
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")

        # Kitchry accepted it on its side; the webhook is simply lost.
        client.app.state.ctx.fake_kitchry.orders[order["display_id"]].status = "accepted"

        result = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert result["accepted_via_status_fallback"] == 1
    assert result["expired"] == 0
    assert final["status"] == "ACCEPTED"
    assert final["payment_state"] == "CAPTURED"
    assert final["collection_number"] is not None

    accepted = [e for e in logged_events(capsys) if e["event"] == "ORDER_ACCEPTED"]
    assert accepted[0]["source"] == "status_fallback"


def test_as_is_a_lost_webhook_is_indistinguishable_from_no_acceptance() -> None:
    """Without POS_STATUS_LOOKUP there is no endpoint to ask, so an order
    Kitchry accepted is expired anyway and the customer loses the food."""
    with build_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")
        client.app.state.ctx.fake_kitchry.orders[order["display_id"]].status = "accepted"

        result = sweep(client).json()
        final = get_order(client, order["order_id"])
        lookup = client.get(f"/fake-kitchry/v2/orders/{order['display_id']}")

    assert result["status_lookup_enabled"] is False
    assert result["details"][0]["pos_status"] is None
    assert result["details"][0]["pos_status_error"] == "POS_STATUS_LOOKUP disabled"
    assert result["expired"] == 1
    assert final["status"] == "EXPIRED_NO_RESPONSE"
    # The endpoint is not part of contract v2.4 at all.
    assert lookup.status_code == 501


def test_sweep_voids_when_the_pos_rejected_but_the_webhook_was_lost() -> None:
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")
        client.app.state.ctx.fake_kitchry.orders[order["display_id"]].status = "rejected"

        result = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert result["rejected_via_status_fallback"] == 1
    assert final["status"] == "REJECTED"
    assert final["payment_state"] == "VOIDED"


def test_sweep_expires_orders_the_pos_has_never_heard_of() -> None:
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")

        # Kitchry forgot the order entirely: its lookup 404s.
        client.app.state.ctx.fake_kitchry.orders.clear()

        result = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert result["details"][0]["pos_status"] == "unknown"
    assert result["expired"] == 1
    assert final["status"] == "EXPIRED_NO_RESPONSE"


def test_sweep_run_is_logged(capsys: pytest.CaptureFixture[str]) -> None:
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        pay(client, order, "silent")
        sweep(client)

    runs = [e for e in logged_events(capsys) if e["event"] == "SWEEP_RUN"]
    assert runs[-1]["candidates"] == 1
    assert runs[-1]["expired"] == 1
    assert runs[-1]["severity"] == "WARNING"
    assert runs[-1]["service"] == "order-service"


def test_sweep_never_touches_legacy_orders() -> None:
    """Legacy sets no deadline, so the sweeper cannot see its orders. That is
    the defect, kept faithful."""
    with build_client(legacy_flow=True, accept_deadline_seconds=0) as client:
        order = create_order(client, test_behaviour="silent")
        pay(client, order)

        result = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert result["candidates"] == 0
    assert final["status"] == "NEW"
    assert final["deadline_at"] is None


def test_pos_event_row_is_written_for_the_outbound_send(client: TestClient) -> None:
    order = create_order(client)
    pay(client, order, "silent")

    events = client.app.state.ctx.store._pos_events
    queued = [e for e in events if e.order_display_id == order["display_id"]]
    assert len(queued) == 1
    assert queued[0].event_type == "order.queued"
    assert queued[0].payload["vendor_ref"].startswith("ktc_q_")
    assert queued[0].id == 1  # stands in for bigserial
