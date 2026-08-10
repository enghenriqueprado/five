"""In-process store, selected by STORE=memory.

Exists so the whole service — including the tests and the Postman collection —
runs locally with no GCP credentials. Records are deep-copied in and out so a
caller mutating an object it was handed cannot accidentally mutate the store.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import date, datetime

from app.domain import KioskOrder, OrderStatus, Payment, PosEvent, Refund, WebhookIngress
from app.identifiers import collection_number, display_id
from app.store.base import (
    KIOSK_ORDER,
    PAYMENT,
    POS_EVENT,
    REFUND,
    WEBHOOK_INGRESS,
    Store,
)
from app.store.bigquery_mirror import BigQueryMirror

FIRST_DISPLAY_NUMBER = 8852  # the incident order was ORD-8842


class MemoryStore(Store):
    def __init__(self, mirror: BigQueryMirror, legacy: bool = False) -> None:
        super().__init__(mirror, legacy)
        self._lock = asyncio.Lock()
        self._orders: dict[str, KioskOrder] = {}
        self._payments: dict[str, Payment] = {}
        self._refunds: dict[str, Refund] = {}
        self._pos_events: list[PosEvent] = []
        self._ingress: dict[str, WebhookIngress] = {}
        self._seen_event_ids: set[str] = set()
        self._counters: dict[str, int] = {}

    # --- counters ------------------------------------------------------

    async def _next(self, name: str, start: int) -> int:
        async with self._lock:
            value = self._counters.get(name, start - 1) + 1
            self._counters[name] = value
        return value

    async def next_display_id(self) -> str:
        return display_id(await self._next("display_id", FIRST_DISPLAY_NUMBER))

    async def next_collection_number(self) -> str:
        return collection_number(await self._next("collection_number", 1))

    async def next_pos_event_id(self) -> int:
        return await self._next("pos_event", 1)

    # --- kiosk_order ---------------------------------------------------

    async def save_order(self, order: KioskOrder) -> None:
        async with self._lock:
            self._orders[order.id] = copy.deepcopy(order)
        self._mirror(KIOSK_ORDER, order.to_record(self.legacy))

    async def get_order(self, order_id: str) -> KioskOrder | None:
        async with self._lock:
            found = self._orders.get(order_id)
            return copy.deepcopy(found) if found else None

    async def get_order_by_display_id(self, display: str) -> KioskOrder | None:
        async with self._lock:
            for order in self._orders.values():
                if order.display_id == display:
                    return copy.deepcopy(order)
        return None

    async def get_order_by_idempotency_key(
        self, merchant_id: str, idempotency_key: str
    ) -> KioskOrder | None:
        async with self._lock:
            for order in self._orders.values():
                if (
                    order.merchant_id == merchant_id
                    and order.idempotency_key == idempotency_key
                ):
                    return copy.deepcopy(order)
        return None

    async def orders_past_deadline(self, now: datetime) -> list[KioskOrder]:
        async with self._lock:
            return [
                copy.deepcopy(o)
                for o in self._orders.values()
                if o.status == OrderStatus.SENT_TO_POS
                and o.deadline_at is not None
                and o.deadline_at <= now
            ]

    async def orders_created_on(self, day: date) -> list[KioskOrder]:
        async with self._lock:
            return [
                copy.deepcopy(o) for o in self._orders.values() if o.created_at.date() == day
            ]

    # --- payment / refund ----------------------------------------------

    async def save_payment(self, payment: Payment) -> None:
        async with self._lock:
            self._payments[payment.id] = copy.deepcopy(payment)
        self._mirror(PAYMENT, payment.to_record(self.legacy))

    async def get_payment_for_order(self, order_id: str) -> Payment | None:
        async with self._lock:
            for payment in self._payments.values():
                if payment.order_id == order_id:
                    return copy.deepcopy(payment)
        return None

    async def list_payments_for_orders(self, order_ids: list[str]) -> list[Payment]:
        wanted = set(order_ids)
        async with self._lock:
            return [copy.deepcopy(p) for p in self._payments.values() if p.order_id in wanted]

    async def save_refund(self, refund: Refund) -> None:
        async with self._lock:
            self._refunds[refund.id] = copy.deepcopy(refund)
        self._mirror(REFUND, refund.to_record())

    async def list_refunds(self, payment_id: str) -> list[Refund]:
        async with self._lock:
            return [copy.deepcopy(r) for r in self._refunds.values() if r.payment_id == payment_id]

    # --- pos_event -----------------------------------------------------

    async def append_pos_event(self, event: PosEvent) -> None:
        async with self._lock:
            self._pos_events.append(copy.deepcopy(event))
        self._mirror(POS_EVENT, event.to_record())

    async def list_pos_events(self, display: str) -> list[PosEvent]:
        async with self._lock:
            return [copy.deepcopy(e) for e in self._pos_events if e.order_display_id == display]

    # --- webhook_ingress -----------------------------------------------

    async def save_webhook_ingress(self, ingress: WebhookIngress) -> None:
        async with self._lock:
            self._ingress[ingress.id] = copy.deepcopy(ingress)
        self._mirror(WEBHOOK_INGRESS, ingress.to_record())

    async def get_webhook_ingress(self, ingress_id: str) -> WebhookIngress | None:
        async with self._lock:
            found = self._ingress.get(ingress_id)
            return copy.deepcopy(found) if found else None

    async def claim_event_id(self, event_id: str) -> bool:
        async with self._lock:
            if event_id in self._seen_event_ids:
                return False
            self._seen_event_ids.add(event_id)
            return True
