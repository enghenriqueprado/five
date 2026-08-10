"""Two status vocabularies, side by side.

`kiosk_order.status` in the original takes NEW | ACCEPTED | CANCELLED and
nothing else. Under LEGACY_FLOW that is exactly what is written. The
corrected flow writes the state machine's own values.

    Legacy      Corrected
    ---------   ------------------------------------------
    NEW         CREATED, AUTHORISED, SENT_TO_POS
    ACCEPTED    ACCEPTED
    CANCELLED   REJECTED, EXPIRED_NO_RESPONSE

The whole argument for the change is in the first row: NEW collapsed four
distinct situations — nothing sent yet, card authorised, waiting on the POS,
and paid-but-never-accepted — into one word, so nothing could tell them
apart. Showing both vocabularies is the demonstration, not an inconsistency.

`payment.state` gets the same treatment. The original takes
CREATED | SUCCEEDED | FAILED, which has no way to say "money is held but not
taken", which is the state the whole fix depends on.

    Legacy      Corrected
    ---------   ------------------------------------------
    CREATED     AUTHORISED
    SUCCEEDED   CAPTURED, REFUNDED   (refunds are rows in `refund`)
    FAILED      VOIDED
"""

from __future__ import annotations

from enum import StrEnum

from app.domain import OrderStatus, PaymentState


class LegacyOrderStatus(StrEnum):
    NEW = "NEW"
    ACCEPTED = "ACCEPTED"
    CANCELLED = "CANCELLED"


class LegacyPaymentState(StrEnum):
    CREATED = "CREATED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


ORDER_STATUS_TO_LEGACY: dict[OrderStatus, LegacyOrderStatus] = {
    OrderStatus.CREATED: LegacyOrderStatus.NEW,
    OrderStatus.AUTHORISED: LegacyOrderStatus.NEW,
    OrderStatus.SENT_TO_POS: LegacyOrderStatus.NEW,
    OrderStatus.ACCEPTED: LegacyOrderStatus.ACCEPTED,
    OrderStatus.REJECTED: LegacyOrderStatus.CANCELLED,
    OrderStatus.EXPIRED_NO_RESPONSE: LegacyOrderStatus.CANCELLED,
}

PAYMENT_STATE_TO_LEGACY: dict[PaymentState, LegacyPaymentState] = {
    PaymentState.AUTHORISED: LegacyPaymentState.CREATED,
    PaymentState.CAPTURED: LegacyPaymentState.SUCCEEDED,
    PaymentState.REFUNDED: LegacyPaymentState.SUCCEEDED,
    PaymentState.VOIDED: LegacyPaymentState.FAILED,
}


def order_status_column(status: OrderStatus, legacy: bool) -> str:
    """What goes in `kiosk_order.status`, and what the kiosk is told."""
    return str(ORDER_STATUS_TO_LEGACY[status]) if legacy else str(status)


def payment_state_column(state: PaymentState, legacy: bool) -> str:
    """What goes in `payment.state`."""
    return str(PAYMENT_STATE_TO_LEGACY[state]) if legacy else str(state)


def is_cancelled_column(status: OrderStatus) -> bool:
    """Used by the daily rollup, which counts in the legacy vocabulary."""
    return ORDER_STATUS_TO_LEGACY[status] is LegacyOrderStatus.CANCELLED
