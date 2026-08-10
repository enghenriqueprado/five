"""Payments and refunds.

Payment state lives on the `payment` row and only there:

    AUTHORISED -> CAPTURED | VOIDED
    CAPTURED   -> REFUNDED

The order record never carries payment state. "Was the customer charged?" is
answered by reading the payment, which is the whole point: in the original
defect the order said NEW and there was nothing to contradict it.

Under LEGACY_FLOW the same three states are written in the original
vocabulary — CREATED | SUCCEEDED | FAILED — because that is all the column
takes today. Note what is missing from it: there is no way to say "money is
held but not taken", which is exactly the state the fix depends on.

Refunds are rows in `refund`, not a state on the payment, as in the original.
Two rows for one payment is the duplicate-refund exposure made visible.

The card processor is simulated: `cardproc`, as in the case. This service
holds no card data and talks to nobody.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from app.domain import CURRENCY, PROCESSOR, KioskOrder, Payment, PaymentState, Refund
from app.identifiers import new_uuid, processor_ref
from app.logging_setup import (
    PAYMENT_AUTHORISED,
    PAYMENT_CAPTURED,
    PAYMENT_INTENT_CREATED,
    PAYMENT_SERVICE,
    PAYMENT_SUCCEEDED,
    PAYMENT_VOIDED,
    REFUND_INITIATED,
    REFUND_SUCCEEDED,
    log,
)
from app.store import Store

ALLOWED_PAYMENT_TRANSITIONS: dict[PaymentState, frozenset[PaymentState]] = {
    PaymentState.AUTHORISED: frozenset({PaymentState.CAPTURED, PaymentState.VOIDED}),
    PaymentState.CAPTURED: frozenset({PaymentState.REFUNDED}),
    PaymentState.VOIDED: frozenset(),
    PaymentState.REFUNDED: frozenset(),
}


class IllegalPaymentTransition(Exception):
    def __init__(self, payment_id: str, current: PaymentState, target: PaymentState) -> None:
        super().__init__(f"illegal payment transition {current} -> {target} for {payment_id}")
        self.payment_id = payment_id
        self.current = current
        self.target = target


class AmountMismatch(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PaymentService:
    def __init__(self, store: Store, legacy: bool) -> None:
        self.store = store
        self.legacy = legacy

    async def authorise(self, order: KioskOrder, amount_minor: int) -> Payment:
        """Hold the funds. Nothing is taken from the customer yet.

        In legacy this is the CREATED intent and nothing more — the same call,
        one word away from the same behaviour.
        """
        if amount_minor != order.total_minor:
            raise AmountMismatch(
                f"amount_minor {amount_minor} does not match order total {order.total_minor}"
            )

        log(
            PAYMENT_INTENT_CREATED,
            PAYMENT_SERVICE,
            order_ref=order.display_id,
            amount_minor=amount_minor,
            currency=CURRENCY,
            processor=PROCESSOR,
        )

        started = time.monotonic()
        payment = Payment(
            id=new_uuid(),
            created_at=_now(),
            state=PaymentState.AUTHORISED,
            amount_minor=amount_minor,
            processor=PROCESSOR,
            processor_ref=processor_ref(),
            order_ref=order.display_id,
            order_id=order.id,
            authorised_at=_now(),
        )
        await self.store.save_payment(payment)

        if not self.legacy:
            # The original has no name for this, because it never did it.
            log(
                PAYMENT_AUTHORISED,
                PAYMENT_SERVICE,
                order_ref=payment.order_ref,
                amount_minor=payment.amount_minor,
                processor_ref=payment.processor_ref,
                duration_ms=_elapsed_ms(started),
            )
        return payment

    async def capture(self, payment: Payment, *, reason: str) -> Payment:
        """Take the money.

        In the corrected flow this only ever runs after the POS has accepted.
        In legacy it runs the moment Kitchry returns 202 queued, which is the
        defect.
        """
        self._guard(payment, PaymentState.CAPTURED)
        started = time.monotonic()
        payment.state = PaymentState.CAPTURED
        payment.captured_at = _now()
        await self.store.save_payment(payment)

        log(
            PAYMENT_SUCCEEDED if self.legacy else PAYMENT_CAPTURED,
            PAYMENT_SERVICE,
            order_ref=payment.order_ref,
            amount_minor=payment.amount_minor,
            processor_ref=payment.processor_ref,
            duration_ms=_elapsed_ms(started),
            reason=None if self.legacy else reason,
        )
        return payment

    async def void(self, payment: Payment, *, reason: str) -> Payment:
        """Release the hold. The customer is never charged.

        Unreachable in legacy: nothing is ever left un-captured to release.
        """
        self._guard(payment, PaymentState.VOIDED)
        started = time.monotonic()
        payment.state = PaymentState.VOIDED
        payment.voided_at = _now()
        await self.store.save_payment(payment)

        log(
            PAYMENT_VOIDED,
            PAYMENT_SERVICE,
            order_ref=payment.order_ref,
            amount_minor=payment.amount_minor,
            processor_ref=payment.processor_ref,
            duration_ms=_elapsed_ms(started),
            reason=reason,
        )
        return payment

    async def refund(self, payment: Payment, *, reason: str, trigger: str) -> Refund:
        """Give the money back, as a row in `refund`.

        Only reachable once money has actually moved, which in the corrected
        flow means only after an acceptance. In legacy it is reachable for
        every rejection, because legacy captures at 202.

        The guard is skipped in legacy on purpose. The original had nothing
        stopping a second refund for the same payment, and that is the
        exposure a replayed order.rejected used to open: two rows in `refund`,
        two REFUND_SUCCEEDED lines, twice the money back.
        """
        if not self.legacy:
            self._guard(payment, PaymentState.REFUNDED)
        log(
            REFUND_INITIATED,
            PAYMENT_SERVICE,
            order_ref=payment.order_ref,
            amount_minor=payment.amount_minor,
            reason=reason,
            trigger=trigger,
        )

        refund = Refund(
            id=new_uuid(),
            payment_id=payment.id,
            amount_minor=payment.amount_minor,
            reason=reason,
            created_at=_now(),
        )
        await self.store.save_refund(refund)

        payment.state = PaymentState.REFUNDED
        await self.store.save_payment(payment)

        log(
            REFUND_SUCCEEDED,
            PAYMENT_SERVICE,
            order_ref=payment.order_ref,
            amount_minor=refund.amount_minor,
            processor_ref=payment.processor_ref,
        )
        return refund

    @staticmethod
    def _guard(payment: Payment, target: PaymentState) -> None:
        if target not in ALLOWED_PAYMENT_TRANSITIONS[payment.state]:
            raise IllegalPaymentTransition(payment.id, payment.state, target)


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
