"""The corrected flow.

Authorise at the tap, send to the POS, and capture only when the POS says it
accepted the order. If the POS rejects or never answers, the authorisation is
voided and the customer is not charged.

POST /payments returns 202 SENT_TO_POS. It is not a confirmation and it does
not carry a collection number: the kiosk has nothing to confirm yet.

The status column carries the state machine's own values here, so
SENT_TO_POS — "paid for, waiting on the POS" — is a thing the schema can say.
That is the situation NEW could not express.
"""

from __future__ import annotations

from datetime import datetime

from app.domain import CURRENCY, KioskOrder, OrderStatus, PosEventType
from app.flows.base import NO_RESPONSE_REASON, Flow, PaymentOutcome
from app.logging_setup import ORDER_CONFIRMED_TO_KIOSK, ORDER_SERVICE, log
from app.state_machine import transition

POLL_AFTER_MS = 1500


class CorrectedFlow(Flow):
    name = "corrected"
    legacy = False

    async def take_payment(
        self, order: KioskOrder, amount_minor: int, test_behaviour: str | None
    ) -> PaymentOutcome:
        payment = await self.payments.authorise(order, amount_minor)
        transition(order, OrderStatus.AUTHORISED)
        await self.store.save_order(order)

        order = await self._send_to_pos(order, test_behaviour)

        assert order.sent_to_pos_at is not None
        order.deadline_at = self.deadline_for(order.sent_to_pos_at)
        await self.store.save_order(order)

        return PaymentOutcome(
            http_status=202,
            body={
                "order_id": order.id,
                "display_id": order.display_id,
                "status": self.status_column(order),
                "payment_state": str(payment.state),
                "amount_minor": payment.amount_minor,
                "currency": CURRENCY,
                "deadline_at": order.deadline_at,
                "poll_after_ms": POLL_AFTER_MS,
                "message": "Authorised and sent to the POS. Not confirmed yet — poll the order.",
            },
        )

    async def on_pos_accepted(
        self,
        order: KioskOrder,
        *,
        occurred_at: datetime | None,
        vendor_ref: str | None,
        source: str,
    ) -> str:
        if vendor_ref and not order.vendor_ref:
            order.vendor_ref = vendor_ref
        await self._mark_accepted(order, source=source)
        payment = await self._payment_for(order)
        if payment is not None:
            await self.payments.capture(payment, reason="POS_ACCEPTED")

        # Only now is there anything to confirm to the customer.
        log(
            ORDER_CONFIRMED_TO_KIOSK,
            ORDER_SERVICE,
            display_id=order.display_id,
            http=200,
            collection_number=order.collection_number,
        )
        return "captured"

    async def on_pos_rejected(
        self,
        order: KioskOrder,
        *,
        reason: str | None,
        occurred_at: datetime | None,
        source: str,
    ) -> str:
        await self._mark_rejected(order, reason=reason, source=source)
        payment = await self._payment_for(order)
        if payment is not None:
            await self.payments.void(payment, reason=reason or "POS_REJECTED")
            return "voided"
        return "no_payment"

    async def on_deadline_expired(self, order: KioskOrder) -> None:
        await self._mark_expired(order)
        await self.record_pos_event(
            order.display_id,
            PosEventType.QUEUED,
            {"vendor_ref": order.vendor_ref, "reason": NO_RESPONSE_REASON},
        )
        payment = await self._payment_for(order)
        if payment is not None:
            await self.payments.void(payment, reason=NO_RESPONSE_REASON)
