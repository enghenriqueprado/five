"""Firestore store, selected by STORE=firestore.

Firestore is the source of truth and the low-latency store, and is
overwritten in place: it holds current state only. History lives in the
BigQuery mirror.

Collections: kiosk_order, payment, refund, pos_event, webhook_ingress, plus
`counters`, which is an implementation detail rather than part of the schema.

The google-cloud-firestore import is deliberately inside the constructor so
that STORE=memory runs with the dependency absent.
"""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any

from app.domain import (
    KioskOrder,
    MatchResult,
    OrderStatus,
    Payment,
    PaymentState,
    PosEvent,
    Refund,
    SignatureResult,
    WebhookIngress,
)
from app.identifiers import collection_number, display_id
from app.status_vocabulary import (
    ORDER_STATUS_TO_LEGACY,
    PAYMENT_STATE_TO_LEGACY,
)
from app.store.base import (
    COUNTERS,
    KIOSK_ORDER,
    PAYMENT,
    POS_EVENT,
    REFUND,
    WEBHOOK_INGRESS,
    Store,
)
from app.store.bigquery_mirror import BigQueryMirror
from app.store.memory import FIRST_DISPLAY_NUMBER

# The status column may hold either vocabulary, so reading has to accept both.
_LEGACY_TO_ORDER_STATUS = {str(v): k for k, v in ORDER_STATUS_TO_LEGACY.items()}
_LEGACY_TO_PAYMENT_STATE = {str(v): k for k, v in PAYMENT_STATE_TO_LEGACY.items()}


def _encode(value: Any) -> Any:
    if isinstance(value, Enum):
        return str(value)
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_encode(v) for v in value]
    return value


def _decode(cls: type, data: dict[str, Any]) -> Any:
    """Rebuild a dataclass, ignoring unknown keys."""
    known = {f.name for f in dataclass_fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})


def _order_status(raw: str) -> OrderStatus:
    try:
        return OrderStatus(raw)
    except ValueError:
        # A legacy row: NEW | ACCEPTED | CANCELLED. NEW and CANCELLED are both
        # ambiguous by design, which is the point of the whole case; the
        # earliest matching state is the safe reading.
        return _LEGACY_TO_ORDER_STATUS[raw]


def _payment_state(raw: str) -> PaymentState:
    try:
        return PaymentState(raw)
    except ValueError:
        return _LEGACY_TO_PAYMENT_STATE[raw]


def _as_order(data: dict[str, Any]) -> KioskOrder:
    order = _decode(KioskOrder, data)
    order.status = _order_status(data["status"])
    return order


def _as_payment(data: dict[str, Any]) -> Payment:
    payment = _decode(Payment, data)
    payment.state = _payment_state(data["state"])
    return payment


def _as_ingress(data: dict[str, Any]) -> WebhookIngress:
    ingress = _decode(WebhookIngress, data)
    ingress.signature_result = SignatureResult(data["signature_result"])
    ingress.match_result = MatchResult(data["match_result"])
    return ingress


class FirestoreStore(Store):
    def __init__(self, mirror: BigQueryMirror, project: str, legacy: bool = False) -> None:
        super().__init__(mirror, legacy)
        from google.cloud import firestore  # imported only when selected

        self._firestore = firestore
        self.db = firestore.AsyncClient(project=project or None)

    # --- counters ------------------------------------------------------

    async def _next(self, name: str, start: int) -> int:
        ref = self.db.collection(COUNTERS).document(name)

        @self._firestore.async_transactional
        async def increment(transaction: Any) -> int:
            snapshot = await ref.get(transaction=transaction)
            current = snapshot.get("value") if snapshot.exists else start - 1
            value = int(current) + 1
            transaction.set(ref, {"counter": name, "value": value})
            return value

        value: int = await increment(self.db.transaction())
        return value

    async def next_display_id(self) -> str:
        return display_id(await self._next("display_id", FIRST_DISPLAY_NUMBER))

    async def next_collection_number(self) -> str:
        return collection_number(await self._next("collection_number", 1))

    async def next_pos_event_id(self) -> int:
        return await self._next("pos_event", 1)

    # --- kiosk_order ---------------------------------------------------

    async def save_order(self, order: KioskOrder) -> None:
        record = order.to_record(self.legacy)
        await self.db.collection(KIOSK_ORDER).document(order.id).set(_encode(record))
        self._mirror(KIOSK_ORDER, record)

    async def get_order(self, order_id: str) -> KioskOrder | None:
        snapshot = await self.db.collection(KIOSK_ORDER).document(order_id).get()
        return _as_order(snapshot.to_dict()) if snapshot.exists else None

    async def _query_one_order(self, *filters: tuple[str, str, Any]) -> KioskOrder | None:
        query: Any = self.db.collection(KIOSK_ORDER)
        for field, op, value in filters:
            query = query.where(filter=self._firestore.FieldFilter(field, op, value))
        async for snapshot in query.limit(1).stream():
            return _as_order(snapshot.to_dict())
        return None

    async def get_order_by_display_id(self, display: str) -> KioskOrder | None:
        return await self._query_one_order(("display_id", "==", display))

    async def get_order_by_idempotency_key(
        self, merchant_id: str, idempotency_key: str
    ) -> KioskOrder | None:
        return await self._query_one_order(
            ("merchant_id", "==", merchant_id),
            ("idempotency_key", "==", idempotency_key),
        )

    async def orders_past_deadline(self, now: datetime) -> list[KioskOrder]:
        # Legacy rows write NEW, so the SENT_TO_POS filter cannot be pushed
        # into the query for them; deadline_at only exists on corrected rows
        # anyway, so filtering on it is enough and the status check runs here.
        query = self.db.collection(KIOSK_ORDER).where(
            filter=self._firestore.FieldFilter("deadline_at", "<=", now)
        )
        orders = [_as_order(snapshot.to_dict()) async for snapshot in query.stream()]
        return [o for o in orders if o.status == OrderStatus.SENT_TO_POS]

    async def orders_created_on(self, day: date) -> list[KioskOrder]:
        start = datetime.combine(day, time.min, tzinfo=timezone.utc)
        end = datetime.combine(day, time.max, tzinfo=timezone.utc)
        query = (
            self.db.collection(KIOSK_ORDER)
            .where(filter=self._firestore.FieldFilter("created_at", ">=", start))
            .where(filter=self._firestore.FieldFilter("created_at", "<=", end))
        )
        return [_as_order(snapshot.to_dict()) async for snapshot in query.stream()]

    # --- payment / refund ----------------------------------------------

    async def save_payment(self, payment: Payment) -> None:
        record = payment.to_record(self.legacy)
        await self.db.collection(PAYMENT).document(payment.id).set(_encode(record))
        self._mirror(PAYMENT, record)

    async def get_payment_for_order(self, order_id: str) -> Payment | None:
        query = self.db.collection(PAYMENT).where(
            filter=self._firestore.FieldFilter("order_id", "==", order_id)
        )
        async for snapshot in query.limit(1).stream():
            return _as_payment(snapshot.to_dict())
        return None

    async def list_payments_for_orders(self, order_ids: list[str]) -> list[Payment]:
        payments: list[Payment] = []
        # Firestore's `in` takes 30 values at a time.
        for chunk_start in range(0, len(order_ids), 30):
            chunk = order_ids[chunk_start : chunk_start + 30]
            if not chunk:
                continue
            query = self.db.collection(PAYMENT).where(
                filter=self._firestore.FieldFilter("order_id", "in", chunk)
            )
            payments += [_as_payment(snapshot.to_dict()) async for snapshot in query.stream()]
        return payments

    async def save_refund(self, refund: Refund) -> None:
        record = refund.to_record()
        await self.db.collection(REFUND).document(refund.id).set(_encode(record))
        self._mirror(REFUND, record)

    async def list_refunds(self, payment_id: str) -> list[Refund]:
        query = self.db.collection(REFUND).where(
            filter=self._firestore.FieldFilter("payment_id", "==", payment_id)
        )
        return [_decode(Refund, snapshot.to_dict()) async for snapshot in query.stream()]

    # --- pos_event -----------------------------------------------------

    async def append_pos_event(self, event: PosEvent) -> None:
        record = event.to_record()
        await self.db.collection(POS_EVENT).document(str(event.id)).set(_encode(record))
        self._mirror(POS_EVENT, record)

    async def list_pos_events(self, display: str) -> list[PosEvent]:
        query = self.db.collection(POS_EVENT).where(
            filter=self._firestore.FieldFilter("order_display_id", "==", display)
        )
        return [_decode(PosEvent, snapshot.to_dict()) async for snapshot in query.stream()]

    # --- webhook_ingress -----------------------------------------------

    async def save_webhook_ingress(self, ingress: WebhookIngress) -> None:
        record = ingress.to_record()
        await self.db.collection(WEBHOOK_INGRESS).document(ingress.id).set(_encode(record))
        self._mirror(WEBHOOK_INGRESS, record)

    async def get_webhook_ingress(self, ingress_id: str) -> WebhookIngress | None:
        snapshot = await self.db.collection(WEBHOOK_INGRESS).document(ingress_id).get()
        return _as_ingress(snapshot.to_dict()) if snapshot.exists else None

    async def claim_event_id(self, event_id: str) -> bool:
        """Create-if-absent on pos_event/{event_id}. Firestore's create()
        fails when the document exists, which is the atomic claim."""
        ref = self.db.collection(POS_EVENT).document(event_id)
        try:
            await ref.create({"event_id": event_id, "claimed_at": datetime.now(timezone.utc)})
            return True
        except Exception as exc:  # AlreadyExists
            if type(exc).__name__ == "AlreadyExists":
                return False
            raise
