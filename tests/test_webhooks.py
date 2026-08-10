"""Webhook ingress, signatures, deduplication, matching and late acceptance.

Split by which proposed change is being demonstrated. Tests named
`..._as_is` assert the behaviour of contract v2.4 with the flags off; the
rest assert what changes when they are on.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import (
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


def sent_order(client: TestClient) -> dict:
    """An order sitting in SENT_TO_POS with the POS staying silent."""
    order = create_order(client)
    assert pay(client, order, "silent").status_code == 202
    return order


# --- ingress and signatures --------------------------------------------


def test_invalid_signature_is_401_and_still_leaves_an_ingress_row(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    order = sent_order(client)
    response = post_webhook(client, webhook_payload(order["display_id"]), secret="wrong-secret")

    assert response.status_code == 401
    assert response.json()["outcome"] == "INVALID_SIGNATURE"

    # The row is written before the signature is even checked.
    stored = client.app.state.ctx.store._ingress[response.json()["ingress_id"]]
    assert stored.signature_result == "invalid"
    assert stored.raw_external_id == order["display_id"]
    assert stored.event_type == "order.accepted"
    assert stored.source_ip

    assert get_order(client, order["order_id"])["status"] == "SENT_TO_POS"

    names = event_names(capsys)
    assert names.index("WEBHOOK_INGRESS") < names.index("POS_WEBHOOK_RECEIVED")


def test_missing_signature_is_401(client: TestClient) -> None:
    order = sent_order(client)
    response = client.post("/webhooks/kitchry", json=webhook_payload(order["display_id"]))
    assert response.status_code == 401


def test_pos_webhook_received_records_the_signature_result(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    order = sent_order(client)
    post_webhook(client, webhook_payload(order["display_id"]))

    received = [e for e in logged_events(capsys) if e["event"] == "POS_WEBHOOK_RECEIVED"][0]
    assert received["service"] == "pos-gateway"
    assert received["vendor"] == "kitchry"
    assert received["sig"] == "valid"
    assert received["event_type"] == "order.accepted"


def test_bad_signature_behaviour_from_the_fake_pos(capsys: pytest.CaptureFixture[str]) -> None:
    with build_fixed_client() as client:
        order = create_order(client)
        pay(client, order, "bad_signature")
        state = poll_until_terminal(client, order["order_id"], timeout=0.3)

    assert state["status"] == "SENT_TO_POS"
    checks = [e for e in logged_events(capsys) if e["event"] == "POS_WEBHOOK_RECEIVED"]
    assert checks and all(check["sig"] == "invalid" for check in checks)


# --- deduplication (WEBHOOK_EVENT_ID) ----------------------------------


def test_replaying_an_event_id_has_no_side_effect(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    order = sent_order(client)
    event = webhook_payload(order["display_id"])

    first = post_webhook(client, event)
    second = post_webhook(client, event)

    assert first.json()["outcome"] == "ACCEPTED"
    assert second.status_code == 200
    assert second.json()["outcome"] == "DUPLICATE_EVENT"

    names = event_names(capsys)
    assert "WEBHOOK_DEDUPED" in names
    assert names.count("ORDER_ACCEPTED") == 1
    assert names.count("PAYMENT_CAPTURED") == 1


def test_duplicate_accept_behaviour_captures_once(capsys: pytest.CaptureFixture[str]) -> None:
    with build_fixed_client() as client:
        order = create_order(client)
        pay(client, order, "duplicate_accept")
        final = poll_until_terminal(client, order["order_id"])

    assert final["status"] == "ACCEPTED"
    assert final["payment_state"] == "CAPTURED"
    names = event_names(capsys)
    assert names.count("PAYMENT_CAPTURED") == 1
    assert "WEBHOOK_DEDUPED" in names


def test_as_is_webhooks_carry_no_event_id_at_all(as_is_client: TestClient) -> None:
    """Contract v2.4: nothing in the payload to deduplicate on."""
    order = sent_order(as_is_client)
    simulator = as_is_client.app.state.ctx.fake_kitchry
    event = simulator._event(  # the payload the fake would send
        simulator.orders[order["display_id"]], "order.accepted", None
    )
    assert "event_id" not in event


def test_as_is_a_replayed_rejection_refunds_twice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The exposure. Legacy captures at 202, so a rejection means a refund,
    and with no event id there is nothing to stop it happening twice."""
    with build_client(legacy_flow=True) as client:
        order = create_order(client, test_behaviour="silent")
        assert pay(client, order).status_code == 200  # legacy: charged already
        event = webhook_payload(
            order["display_id"], event="order.rejected", event_id=None, reason="ITEM_UNAVAILABLE"
        )
        first = post_webhook(client, event)
        second = post_webhook(client, event)
        final = get_order(client, order["order_id"])
        payment = client.app.state.ctx.store._payments
        refunds = client.app.state.ctx.store._refunds

    assert first.json()["outcome"] == "REJECTED"
    assert second.json()["outcome"] == "REJECTED"  # not deduplicated
    assert final["status"] == "CANCELLED"
    assert len(payment) == 1
    assert len(refunds) == 2, "two refund rows for one payment: the money went back twice"
    assert event_names(capsys).count("REFUND_SUCCEEDED") == 2


def test_event_id_stops_the_double_refund(capsys: pytest.CaptureFixture[str]) -> None:
    """The same replay with WEBHOOK_EVENT_ID on. One refund."""
    with build_fixed_client(legacy_flow=False) as client:
        order = sent_order(client)
        event = webhook_payload(
            order["display_id"], event="order.rejected", reason="ITEM_UNAVAILABLE"
        )
        post_webhook(client, event)
        second = post_webhook(client, event)
        final = get_order(client, order["order_id"])

    assert second.json()["outcome"] == "DUPLICATE_EVENT"
    assert final["status"] == "REJECTED"
    # The corrected flow never captured, so the reversal is a void anyway.
    assert final["payment_state"] == "VOIDED"
    assert event_names(capsys).count("PAYMENT_VOIDED") == 1


# --- matching (MATCH_WITHOUT_WINDOW) -----------------------------------


def test_unmatched_webhook_is_recorded_and_still_returns_200(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    response = post_webhook(client, webhook_payload("ORD-does-not-exist"))
    assert response.status_code == 200
    assert response.json()["outcome"] == "UNMATCHED"

    unmatched = [e for e in logged_events(capsys) if e["event"] == "POS_WEBHOOK_UNMATCHED"][0]
    assert unmatched["severity"] == "WARNING"
    assert unmatched["action"] == "discarded"


def test_as_is_an_acceptance_at_34_minutes_is_discarded(
    as_is_client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second defect, exactly as it happened: a legitimate acceptance
    arrives outside the fixed 30 minute window and is thrown away."""
    order = sent_order(as_is_client)
    stored = as_is_client.app.state.ctx.store._orders[order["order_id"]]
    stored.created_at = datetime.now(timezone.utc) - timedelta(minutes=34)

    response = post_webhook(as_is_client, webhook_payload(order["display_id"], event_id=None))

    assert response.json()["outcome"] == "OUTSIDE_MATCH_WINDOW"
    final = get_order(as_is_client, order["order_id"])
    assert final["status"] == "SENT_TO_POS"
    assert final["payment_state"] == "AUTHORISED"

    unmatched = [e for e in logged_events(capsys) if e["event"] == "POS_WEBHOOK_UNMATCHED"][0]
    assert "30m active window" in unmatched["note"]


def test_match_without_window_accepts_the_same_webhook(client: TestClient) -> None:
    """The same 34-minute acceptance, with the window removed."""
    order = sent_order(client)
    stored = client.app.state.ctx.store._orders[order["order_id"]]
    stored.created_at = datetime.now(timezone.utc) - timedelta(minutes=34)

    response = post_webhook(client, webhook_payload(order["display_id"]))

    assert response.json()["outcome"] == "ACCEPTED"
    final = get_order(client, order["order_id"])
    assert final["status"] == "ACCEPTED"
    assert final["payment_state"] == "CAPTURED"


def test_malformed_body_with_a_valid_signature_returns_200(client: TestClient) -> None:
    from app.services.signatures import sign
    from tests.conftest import WEBHOOK_SECRET

    body = b"this is not json"
    response = client.post(
        "/webhooks/kitchry",
        content=body,
        headers={"X-Kitchry-Signature": sign(body, WEBHOOK_SECRET)},
    )
    assert response.status_code == 200
    assert response.json()["outcome"] == "MALFORMED_PAYLOAD"


def test_unknown_event_type_changes_nothing(client: TestClient) -> None:
    order = sent_order(client)
    event = webhook_payload(order["display_id"], event="order.reheated")

    response = post_webhook(client, event)

    assert response.status_code == 200
    assert response.json()["outcome"] == "IGNORED_UNKNOWN_EVENT"
    assert get_order(client, order["order_id"])["status"] == "SENT_TO_POS"


# --- late acceptance ---------------------------------------------------


def test_late_acceptance_of_an_expired_order_changes_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The deadline passed, the order was expired and voided, and only then
    does Kitchry accept. Nothing leaves a terminal state, and the event is
    loud rather than silent: it means the deadline is set too short."""
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = sent_order(client)
        sweep(client)
        assert get_order(client, order["order_id"])["status"] == "EXPIRED_NO_RESPONSE"

        response = post_webhook(
            client, webhook_payload(order["display_id"], event_id="evt_LATE00000000000000000001")
        )
        final = get_order(client, order["order_id"])

    assert response.status_code == 200
    assert response.json()["outcome"] == "LATE_ACCEPT_NO_CHANGE"
    assert final["status"] == "EXPIRED_NO_RESPONSE"
    assert final["payment_state"] == "VOIDED"
    assert final["collection_number"] is None

    events = logged_events(capsys)
    late = [e for e in events if e["event"] == "LATE_POS_ACCEPT"]
    assert len(late) == 1
    assert late[0]["severity"] == "WARNING"
    assert late[0]["service"] == "order-service"
    assert late[0]["status"] == "EXPIRED_NO_RESPONSE"
    assert [e["event"] for e in events].count("PAYMENT_CAPTURED") == 0

    handled = [e for e in events if e["event"] == "POS_WEBHOOK_HANDLED"][-1]
    assert handled["action"] == "no_change"


def test_late_acceptance_is_recorded_as_terminal_no_change(client: TestClient) -> None:
    order = sent_order(client)
    post_webhook(client, webhook_payload(order["display_id"]))

    late = webhook_payload(order["display_id"], event_id="evt_LATE00000000000000000002")
    response = post_webhook(client, late)

    ingress = client.app.state.ctx.store._ingress[response.json()["ingress_id"]]
    assert ingress.match_result == "terminal_no_change"


def test_late_rejection_of_an_accepted_order_changes_nothing(client: TestClient) -> None:
    order = sent_order(client)
    post_webhook(client, webhook_payload(order["display_id"]))

    event = webhook_payload(
        order["display_id"],
        event="order.rejected",
        event_id="evt_LATE00000000000000000003",
        reason="ITEM_UNAVAILABLE",
    )
    response = post_webhook(client, event)

    assert response.json()["outcome"] == "ALREADY_TERMINAL_NO_CHANGE"
    final = get_order(client, order["order_id"])
    assert final["status"] == "ACCEPTED"
    assert final["payment_state"] == "CAPTURED"
    assert final["refunds"] == 0
