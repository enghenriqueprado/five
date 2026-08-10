"""The two scheduled jobs from the original log: POS_HEALTHCHECK and
DAILY_ROLLUP.

Both are real jobs, called on a schedule by Cloud Scheduler through
/internal/healthcheck and /internal/rollup, the same way the sweeper is.

DAILY_ROLLUP is the interesting one. In the original log it read:

    orders=241 accepted=236 cancelled=3 paid=239

which does not balance: 236 + 3 = 239 orders resolved, but 241 were created,
so two orders were paid for and never resolved either way. Nobody noticed,
because nothing in the rollup said anything was wrong. Here, `paid` exceeding
`accepted + cancelled` is logged at WARNING with the gap spelled out.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from app.domain import OrderStatus, PaymentState
from app.logging_setup import DAILY_ROLLUP, ORDER_SERVICE, log
from app.services.kitchry_client import KitchryClient
from app.status_vocabulary import is_cancelled_column
from app.store import Store

# A payment in either of these states means money left the customer.
PAID_STATES = frozenset({PaymentState.CAPTURED, PaymentState.REFUNDED})


@dataclass
class MerchantRollup:
    merchant: str
    orders: int
    accepted: int
    cancelled: int
    paid: int

    @property
    def unaccounted(self) -> int:
        """`paid - (accepted + cancelled)`, the original rollup's arithmetic.

        Positive means orders were charged and resolved neither way, which is
        the ORD-8842 shape and always worth a warning. Negative simply means
        orders were resolved without money moving — in the corrected flow a
        rejected or expired order is voided, never charged — so it is normal
        and is not warned about.
        """
        return self.paid - (self.accepted + self.cancelled)

    def to_dict(self) -> dict[str, Any]:
        return {
            "merchant": self.merchant,
            "orders": self.orders,
            "accepted": self.accepted,
            "cancelled": self.cancelled,
            "paid": self.paid,
            "unaccounted": self.unaccounted,
        }


class HealthcheckJob:
    def __init__(self, kitchry: KitchryClient) -> None:
        self.kitchry = kitchry

    async def run(self) -> dict[str, Any]:
        http = await self.kitchry.healthcheck()
        return {"vendor": "kitchry", "http": http, "healthy": http == 200}


class DailyRollupJob:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def run(self, day: date | None = None) -> dict[str, Any]:
        day = day or datetime.now(timezone.utc).date()
        orders = await self.store.orders_created_on(day)
        payments = await self.store.list_payments_for_orders([o.id for o in orders])
        paid_order_ids = {p.order_id for p in payments if p.state in PAID_STATES}

        by_merchant: dict[str, MerchantRollup] = {}
        for order in orders:
            rollup = by_merchant.setdefault(
                order.merchant_id, MerchantRollup(order.merchant_id, 0, 0, 0, 0)
            )
            rollup.orders += 1
            if order.status is OrderStatus.ACCEPTED:
                rollup.accepted += 1
            elif is_cancelled_column(order.status):
                rollup.cancelled += 1
            if order.id in paid_order_ids:
                rollup.paid += 1

        for rollup in by_merchant.values():
            unaccounted = rollup.unaccounted
            log(
                DAILY_ROLLUP,
                ORDER_SERVICE,
                severity="WARNING" if unaccounted > 0 else "INFO",
                merchant=rollup.merchant,
                orders=rollup.orders,
                accepted=rollup.accepted,
                cancelled=rollup.cancelled,
                paid=rollup.paid,
                day=str(day),
                # The line the original rollup did not have. 241/236/3/239
                # balanced to nobody's satisfaction because nothing subtracted.
                unaccounted=unaccounted if unaccounted > 0 else None,
                note=(
                    "paid exceeds accepted + cancelled: orders charged and never resolved"
                    if unaccounted > 0
                    else None
                ),
            )

        return {
            "day": str(day),
            "merchants": [r.to_dict() for r in by_merchant.values()],
            "unaccounted_total": sum(max(r.unaccounted, 0) for r in by_merchant.values()),
        }
