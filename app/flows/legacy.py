"""The legacy (broken) flow, selected by LEGACY_FLOW=true.

This is the production behaviour the case is drawn from, kept runnable so the
failure and the fix can be demonstrated side by side:

* the order goes to Kitchry during POST /orders, before the card is touched,
  so an order abandoned at the payment screen may already be on the pass;
* the card is charged as soon as the payment call runs, on the strength of
  that earlier 202 queued;
* POST /payments answers 200 SUCCEEDED with a collection number, so the kiosk
  prints a receipt and shows "order confirmed";
* the status column takes NEW | ACCEPTED | CANCELLED and nothing else, so
  "paid but not accepted" is indistinguishable from a brand new order;
* no deadline is set, so the sweeper has nothing to find;
* a rejection arriving after the charge has to be refunded rather than
  voided, and nothing stops it being refunded twice;
* if the acceptance never arrives, nothing in the system ever reacts.

That last line is ORD-8842: charged GBP 24.60, never accepted, never
refunded, still NEW days later.

LEGACY_FLOW also forces the four proposed changes off — see Config — so this
is contract v2.4 exactly, not a half-fixed hybrid.
"""

from __future__ import annotations

from datetime import datetime

from app.domain import CURRENCY, KioskOrder, OrderStatus
from app.flows.base import Flow, PaymentOutcome
from app.logging_setup import (
    ORDER_CONFIRMED_TO_KIOSK,
    ORDER_REJECTED,
    ORDER_SERVICE,
    log,
)
from app.state_machine import transition


class LegacyFlow(Flow):
    name = "legacy"
    legacy = True

    async def on_order_created(
        self, order: KioskOrder, test_behaviour: str | None
    ) -> KioskOrder:
        """The order goes to the kitchen at POST /orders, before any payment.

        This is the contract as it stands: the kiosk creates the order, the
        backend forwards it to Kitchry, Kitchry answers 202 queued, and the
        kiosk gets its 201. The card has not been touched yet — so an order
        abandoned at the payment screen may already be on the pass, and
        Kitchry may accept it before the customer has paid a penny.

        The order walks to SENT_TO_POS here so both flows share one state
        machine. The status column reads NEW throughout — legacy has no word
        for any of this — and no authorisation has actually happened; the
        AUTHORISED hop is bookkeeping, and the honest reading of the state is
        "with the POS, unpaid".
        """
        order = await self.dispatch_to_pos(order, test_behaviour)
        transition(order, OrderStatus.AUTHORISED)
        transition(order, OrderStatus.SENT_TO_POS)
        await self.store.save_order(order)
        return order

    async def take_payment(
        self, order: KioskOrder, amount_minor: int, test_behaviour: str | None
    ) -> PaymentOutcome:
        # The order has been with the POS since POST /orders, and may already
        # have been accepted or rejected. This call only moves money, and
        # touches no order state — which is why it cannot notice either.
        payment = await self.payments.authorise(order, amount_minor)

        # The defect: 202 queued is treated as good enough to charge, and the
        # payment result is what confirms the order to the customer.
        await self.payments.capture(payment, reason="LEGACY_CAPTURE_ON_POS_202")
        order.collection_number = await self.store.next_collection_number()
        order.deadline_at = None  # no deadline, and no sweeper to enforce one
        await self.store.save_order(order)

        log(
            ORDER_CONFIRMED_TO_KIOSK,
            ORDER_SERVICE,
            display_id=order.display_id,
            http=200,
            collection_number=order.collection_number,
        )

        return PaymentOutcome(
            http_status=200,
            body={
                "order_id": order.id,
                "display_id": order.display_id,
                "status": "SUCCEEDED",
                "order_status": self.status_column(order),  # NEW. It is always NEW.
                "payment_state": "SUCCEEDED",
                "amount_minor": payment.amount_minor,
                "currency": CURRENCY,
                "collection_number": order.collection_number,
                "message": "Payment succeeded. Order confirmed to the customer.",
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
        if order.status is OrderStatus.ACCEPTED:
            # No dedupe and no terminal guard: the original just did it again.
            return "already_accepted"
        # Already captured at 202, so acceptance only updates the order.
        await self._mark_accepted(order, source=source)
        return "accepted"

    async def on_pos_rejected(
        self,
        order: KioskOrder,
        *,
        reason: str | None,
        occurred_at: datetime | None,
        source: str,
    ) -> str:
        if order.status is OrderStatus.REJECTED:
            log(
                ORDER_REJECTED,
                ORDER_SERVICE,
                display_id=order.display_id,
                status=self.status_column(order),
                reason=reason,
                repeat=True,
            )
        else:
            await self._mark_rejected(order, reason=reason, source=source)

        # The exposure: money has already left the customer, so a rejection
        # means a refund — and nothing here checks whether one was issued for
        # this payment already. A replayed order.rejected refunds twice.
        payment = await self._payment_for(order)
        if payment is not None:
            await self.payments.refund(
                payment, reason=reason or "POS_REJECTED", trigger="pos_rejected"
            )
            return "refunded"
        return "no_payment"

    async def on_deadline_expired(self, order: KioskOrder) -> None:
        # Unreachable: legacy orders never get a deadline_at, so the sweeper
        # never selects them. Kept explicit rather than left to inference.
        raise NotImplementedError("legacy flow has no deadline and no sweeper")
