"""The stored records must match the schema in the case materials.

Column names are not ours to improve. A rename here would make the
implementation unreadable next to the original schema, so it is asserted.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import build_client, create_order, pay, post_webhook, webhook_payload

ORIGINAL_KIOSK_ORDER_COLUMNS = [
    "id",
    "display_id",
    "channel_id",
    "merchant_id",
    "created_at",
    "accepted_at",
    "status",
    "total_minor",
]
ADDED_KIOSK_ORDER_COLUMNS = [
    "idempotency_key",
    "sent_to_pos_at",
    "deadline_at",
    "resolved_at",
    "resolution_reason",
    "vendor_ref",
    "collection_number",
]

ORIGINAL_PAYMENT_COLUMNS = [
    "id",
    "created_at",
    "state",
    "amount_minor",
    "processor",
    "processor_ref",
    "order_ref",
]

ORIGINAL_REFUND_COLUMNS = ["id", "payment_id", "amount_minor", "reason", "created_at"]

ORIGINAL_POS_EVENT_COLUMNS = [
    "id",
    "order_display_id",
    "event_type",
    "received_at",
    "payload",
]

WEBHOOK_INGRESS_COLUMNS = [
    "id",
    "received_at",
    "raw_external_id",
    "event_type",
    "signature_result",
    "match_result",
    "source_ip",
]


def test_kiosk_order_record_keeps_the_original_columns(client: TestClient) -> None:
    order = create_order(client)
    stored = client.app.state.ctx.store._orders[order["order_id"]]
    record = stored.to_record(legacy=False)

    assert list(record) == ORIGINAL_KIOSK_ORDER_COLUMNS + ADDED_KIOSK_ORDER_COLUMNS
    assert record["channel_id"] == "kiosk-cmdn-01"  # the device id lives here
    assert record["merchant_id"] == "4f2a-camden"
    assert record["display_id"].startswith("ORD-")
    # No currency column. Neither original table has one.
    assert "currency" not in record


def test_payment_record_keeps_the_original_columns_and_the_text_order_ref(
    client: TestClient,
) -> None:
    order = create_order(client)
    pay(client, order, "silent")
    payment = next(iter(client.app.state.ctx.store._payments.values()))
    record = payment.to_record(legacy=False)

    assert list(record)[: len(ORIGINAL_PAYMENT_COLUMNS)] == ORIGINAL_PAYMENT_COLUMNS
    # order_ref holds the display_id as text, with no foreign key. As in the
    # original, and reproduced deliberately.
    assert record["order_ref"] == order["display_id"]
    assert record["processor"] == "cardproc"
    assert record["processor_ref"].startswith("ch_")
    assert len(record["processor_ref"]) == len("ch_") + 16


def test_refund_record_keeps_the_original_columns() -> None:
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
        refund = next(iter(client.app.state.ctx.store._refunds.values()))

    assert list(refund.to_record()) == ORIGINAL_REFUND_COLUMNS
    assert refund.amount_minor == 2460


def test_pos_event_record_keeps_the_original_columns(client: TestClient) -> None:
    order = create_order(client)
    pay(client, order, "silent")
    event = client.app.state.ctx.store._pos_events[0]
    record = event.to_record()

    assert list(record) == ORIGINAL_POS_EVENT_COLUMNS
    # order_display_id is text with no foreign key, as in the original.
    assert record["order_display_id"] == order["display_id"]
    assert record["event_type"] == "order.queued"
    assert set(record["payload"]) >= {"vendor_ref", "reason"}


def test_webhook_ingress_record_shape(client: TestClient) -> None:
    order = create_order(client)
    pay(client, order, "silent")
    response = post_webhook(client, webhook_payload(order["display_id"]))
    ingress = client.app.state.ctx.store._ingress[response.json()["ingress_id"]]
    record = ingress.to_record()

    assert list(record) == WEBHOOK_INGRESS_COLUMNS
    assert record["signature_result"] == "valid"
    assert record["match_result"] == "matched"


def test_legacy_records_use_the_original_status_vocabulary() -> None:
    with build_client(legacy_flow=True) as client:
        order = create_order(client, test_behaviour="silent")
        pay(client, order)
        stored = client.app.state.ctx.store._orders[order["order_id"]]
        payment = next(iter(client.app.state.ctx.store._payments.values()))

    assert stored.to_record(legacy=True)["status"] == "NEW"
    assert payment.to_record(legacy=True)["state"] == "SUCCEEDED"
