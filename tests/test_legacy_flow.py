"""LEGACY_FLOW=true: the contract as it stands, and the defect it produced.

These tests assert the broken behaviour on purpose. They are the control
group — without them there is nothing to compare the fix against.
"""

from __future__ import annotations

import pytest

from tests.conftest import (
    DEFAULT_TOTAL_MINOR,
    build_client,
    build_fixed_client,
    create_order,
    event_names,
    get_order,
    logged_events,
    pay,
    poll_until_terminal,
    post_webhook,
    sweep,
    webhook_payload,
)


def test_legacy_confirms_the_order_on_payment_success() -> None:
    with build_client(legacy_flow=True) as client:
        order = create_order(client, test_behaviour="silent")
        response = pay(client, order)

    body = response.json()
    assert response.status_code == 200
    assert body["status"] == "SUCCEEDED"
    assert body["payment_state"] == "SUCCEEDED"
    assert body["order_status"] == "NEW"
    # A collection number for food that nobody has agreed to make.
    assert body["collection_number"] is not None


def test_legacy_silent_pos_charges_the_customer_and_nothing_reacts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """ORD-8842: charged GBP 24.60, never accepted, no retry, no timeout, no
    alert, no refund, and still NEW days later."""
    with build_client(legacy_flow=True, accept_deadline_seconds=0) as client:
        order = create_order(client, test_behaviour="silent")
        pay(client, order)

        result = sweep(client).json()
        final = get_order(client, order["order_id"])

    assert final["total_minor"] == DEFAULT_TOTAL_MINOR
    assert final["payment_state"] == "SUCCEEDED"
    assert final["status"] == "NEW"
    assert final["terminal"] is False
    assert final["deadline_at"] is None
    assert result["candidates"] == 0

    names = event_names(capsys)
    assert "PAYMENT_SUCCEEDED" in names
    assert "ORDER_CONFIRMED_TO_KIOSK" in names
    assert "ORDER_EXPIRED_NO_RESPONSE" not in names
    assert "PAYMENT_VOIDED" not in names


def test_legacy_status_cannot_tell_paid_from_brand_new() -> None:
    """Two orders in completely different situations, one status value."""
    with build_client(legacy_flow=True) as client:
        untouched = create_order(client, idempotency_key="6f1c9a02-1", test_behaviour="silent")
        paid = create_order(client, idempotency_key="6f1c9a02-2", test_behaviour="silent")
        pay(client, paid)

        assert get_order(client, untouched["order_id"])["status"] == "NEW"
        assert get_order(client, paid["order_id"])["status"] == "NEW"


def test_legacy_captures_before_the_pos_has_accepted() -> None:
    with build_client(legacy_flow=True) as client:
        order = create_order(client, test_behaviour="silent")
        pay(client, order)
        # Captured on the strength of the 202, with no acceptance in sight.
        final = get_order(client, order["order_id"])

    assert final["payment_state"] == "SUCCEEDED"
    assert final["status"] == "NEW"


def test_legacy_rejection_after_payment_has_to_refund_rather_than_void(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The ordering the old flow handles: pay, then the rejection lands."""
    with build_client(legacy_flow=True) as client:
        order = create_order(client, test_behaviour="silent")
        pay(client, order)
        post_webhook(
            client,
            webhook_payload(
                order["display_id"],
                event="order.rejected",
                event_id=None,
                reason="ITEM_UNAVAILABLE",
            ),
        )
        final = get_order(client, order["order_id"])

    assert final["status"] == "CANCELLED"
    assert final["reason"] == "ITEM_UNAVAILABLE"
    # The money already left the customer's account and has to go back.
    assert final["refunds"] == 1
    names = event_names(capsys)
    assert "REFUND_INITIATED" in names
    assert "REFUND_SUCCEEDED" in names


def test_legacy_charges_for_an_order_the_kitchen_already_rejected() -> None:
    """The ordering the old flow does not handle at all.

    The order is queued at POST /orders, so Kitchry can reject it while the
    customer is still at the payment screen. Nothing couples the two calls:
    the payment goes through anyway, on an order that is already CANCELLED,
    and there is no refund because there was nothing captured when the
    rejection arrived.
    """
    with build_client(legacy_flow=True) as client:
        order = create_order(client, test_behaviour="reject")
        rejected = poll_until_terminal(client, order["order_id"])
        assert rejected["status"] == "CANCELLED"

        response = pay(client, order)
        final = get_order(client, order["order_id"])

    assert response.status_code == 200
    assert response.json()["status"] == "SUCCEEDED"
    assert final["status"] == "CANCELLED"
    assert final["payment_state"] == "SUCCEEDED"
    assert final["refunds"] == 0, "charged for a rejected order, with no refund"


def test_legacy_forces_every_proposed_change_off() -> None:
    """LEGACY_FLOW means the contract exactly as it is, not a hybrid."""
    with build_fixed_client(legacy_flow=True) as client:
        flags = client.get("/healthz").json()["flags"]

    assert flags["LEGACY_FLOW"] is True
    assert flags["POS_IDEMPOTENCY_KEY"] is False
    assert flags["WEBHOOK_EVENT_ID"] is False
    assert flags["MATCH_WITHOUT_WINDOW"] is False
    assert flags["POS_STATUS_LOOKUP"] is False


def test_healthz_reports_which_flow_is_running() -> None:
    with build_client(legacy_flow=True) as client:
        assert client.get("/healthz").json()["flow"] == "legacy"
    with build_client() as client:
        assert client.get("/healthz").json()["flow"] == "corrected"


def test_liveness_is_served_on_both_paths() -> None:
    """Google's frontend swallows /healthz on *.run.app, so /health is the
    one to call there. Both must answer identically."""
    with build_client() as client:
        healthz = client.get("/healthz")
        health = client.get("/health")

    assert healthz.status_code == health.status_code == 200
    assert healthz.json() == health.json()


def test_legacy_daily_rollup_warns_about_the_unaccounted_orders(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The original rollup read orders=241 accepted=236 cancelled=3 paid=239
    and said nothing. Here the two missing orders are named."""
    with build_client(legacy_flow=True) as client:
        for index in range(2):
            order = create_order(client, idempotency_key=f"6f1c9a02-{index}", test_behaviour="silent")
            pay(client, order)  # charged, never accepted, never cancelled

        result = client.post(
            "/internal/rollup", headers={"X-Internal-Secret": "test-internal-secret"}
        ).json()

    assert result["merchants"][0]["orders"] == 2
    assert result["merchants"][0]["paid"] == 2
    assert result["merchants"][0]["accepted"] == 0
    assert result["merchants"][0]["cancelled"] == 0
    assert result["unaccounted_total"] == 2

    rollups = [e for e in logged_events(capsys) if e["event"] == "DAILY_ROLLUP"]
    assert rollups[-1]["severity"] == "WARNING"
    assert rollups[-1]["merchant"] == "4f2a-camden"
    assert rollups[-1]["unaccounted"] == 2
