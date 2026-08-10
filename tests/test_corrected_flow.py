"""The corrected flow, end to end against the fake POS."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import (
    DEFAULT_TOTAL_MINOR,
    build_fixed_client,
    create_order,
    event_names,
    get_order,
    logged_events,
    pay,
    poll_until_terminal,
    sweep,
)


def test_payment_does_not_confirm_the_order(client: TestClient) -> None:
    """202 SENT_TO_POS, no collection number, and nothing captured."""
    order = create_order(client)
    response = pay(client, order, "silent")

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "SENT_TO_POS"
    assert body["payment_state"] == "AUTHORISED"
    assert "collection_number" not in body
    assert body["poll_after_ms"] > 0


def test_happy_path_captures_only_after_acceptance(client: TestClient) -> None:
    order = create_order(client)
    assert pay(client, order, "accept_fast").status_code == 202

    final = poll_until_terminal(client, order["order_id"])
    assert final["status"] == "ACCEPTED"
    assert final["outcome"] == "ACCEPTED"
    assert final["payment_state"] == "CAPTURED"
    assert final["collection_number"] is not None
    assert final["accepted_at"] is not None
    assert final["reason"] == "POS_ACCEPTED"
    assert final["sent_to_pos_at"] is not None


def test_accepted_log_carries_elapsed_from_send(capsys: pytest.CaptureFixture[str]) -> None:
    with build_fixed_client() as client:
        order = create_order(client)
        pay(client, order, "accept_fast")
        poll_until_terminal(client, order["order_id"])

    accepted = [e for e in logged_events(capsys) if e["event"] == "ORDER_ACCEPTED"]
    assert len(accepted) == 1
    assert accepted[0]["service"] == "order-service"
    assert accepted[0]["elapsed_from_send_ms"] >= 0
    assert accepted[0]["display_id"] == order["display_id"]
    assert accepted[0]["accepted_at"] is not None


def test_rejection_voids_the_authorisation_and_surfaces_the_reason(client: TestClient) -> None:
    order = create_order(client)
    pay(client, order, "reject")

    final = poll_until_terminal(client, order["order_id"])
    assert final["status"] == "REJECTED"
    assert final["reason"] == "ITEM_UNAVAILABLE"
    assert final["payment_state"] == "VOIDED"
    assert final["collection_number"] is None
    # Nothing was ever captured, so there is nothing to refund.
    assert final["refunds"] == 0


def test_silent_pos_is_the_ord_8842_case(capsys: pytest.CaptureFixture[str]) -> None:
    """The POS queues the order and never answers.

    The old system left this charged and stuck on NEW. Here the deadline
    passes, the sweeper expires it, and the hold is released.
    """
    with build_fixed_client(accept_deadline_seconds=0) as client:
        order = create_order(client)
        assert pay(client, order, "silent").status_code == 202

        before_sweep = get_order(client, order["order_id"])
        assert before_sweep["status"] == "SENT_TO_POS"
        assert before_sweep["payment_state"] == "AUTHORISED"

        result = sweep(client).json()
        assert result["candidates"] == 1
        assert result["expired"] == 1

        final = get_order(client, order["order_id"])

    assert final["status"] == "EXPIRED_NO_RESPONSE"
    assert final["reason"] == "NO_POS_RESPONSE_BEFORE_DEADLINE"
    assert final["payment_state"] == "VOIDED"
    assert final["collection_number"] is None
    assert final["total_minor"] == DEFAULT_TOTAL_MINOR

    names = event_names(capsys)
    assert "ORDER_EXPIRED_NO_RESPONSE" in names
    assert "PAYMENT_VOIDED" in names
    assert "PAYMENT_CAPTURED" not in names
    assert "PAYMENT_SUCCEEDED" not in names


def test_pos_send_failure_releases_the_authorisation(client: TestClient) -> None:
    """error_5xx exhausts the two retries; the kiosk gets a 502 and the
    customer is not left holding a charge for an order nobody queued."""
    order = create_order(client)
    response = pay(client, order, "error_5xx")

    assert response.status_code == 502
    state = get_order(client, order["order_id"])
    assert state["status"] == "AUTHORISED"
    assert state["payment_state"] == "VOIDED"


def test_pos_send_retries_twice_and_logs_each_attempt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Contract v2.4: three attempts in total, at 0s, 1s and 3s."""
    with build_fixed_client() as client:
        order = create_order(client)
        pay(client, order, "error_5xx")

    events = logged_events(capsys)
    starts = [e for e in events if e["event"] == "POS_ORDER_SEND_START"]
    assert [e["attempt"] for e in starts] == [1, 2, 3]
    assert all(e["service"] == "pos-gateway" and e["vendor"] == "kitchry" for e in starts)

    failures = [e for e in events if e["event"] == "POS_ORDER_SEND_FAILED"]
    assert len(failures) == 3
    assert failures[-1]["severity"] == "ERROR"
    assert failures[-1]["http"] == 503


def test_pos_order_sent_log_matches_the_original_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with build_fixed_client() as client:
        order = create_order(client)
        pay(client, order, "silent")

    sent = [e for e in logged_events(capsys) if e["event"] == "POS_ORDER_SENT"][0]
    assert sent["service"] == "pos-gateway"
    assert sent["vendor"] == "kitchry"
    assert sent["http"] == 202
    assert sent["duration_ms"] >= 0
    assert sent["vendor_ref"].startswith("ktc_q_")
    assert len(sent["vendor_ref"]) == len("ktc_q_") + 6
    assert "queued" in sent["body"]


def test_unknown_test_behaviour_is_rejected_by_the_fake(client: TestClient) -> None:
    response = client.post(
        "/fake-kitchry/v2/orders",
        json={"external_id": "ORD-1", "items": [], "test_behaviour": "explode"},
    )
    assert response.status_code == 400
    assert "accept_late" in response.json()["supported"]
