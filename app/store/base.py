"""The storage interface.

Collections, in Firestore and in BigQuery alike: kiosk_order, payment,
refund, pos_event, webhook_ingress. The names are the schema's names.

`counters` is an implementation detail of the Firestore store — display ids
and the pos_event serial have to come from somewhere — and is not mirrored to
BigQuery, because it is not part of the schema.

Two implementations sit behind this: `MemoryStore` (STORE=memory, no GCP
credentials needed) and `FirestoreStore` (STORE=firestore).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from typing import Any

from app.domain import KioskOrder, Payment, PosEvent, Refund, WebhookIngress
from app.store.bigquery_mirror import BigQueryMirror

KIOSK_ORDER = "kiosk_order"
PAYMENT = "payment"
REFUND = "refund"
POS_EVENT = "pos_event"
WEBHOOK_INGRESS = "webhook_ingress"
COUNTERS = "counters"


class Store(ABC):
    def __init__(self, mirror: BigQueryMirror, legacy: bool) -> None:
        self.mirror = mirror
        # Which status vocabulary gets written to the status columns.
        self.legacy = legacy

    # --- counters ------------------------------------------------------

    @abstractmethod
    async def next_display_id(self) -> str:
        """Allocate the next customer-facing order id, e.g. ORD-8852."""

    @abstractmethod
    async def next_collection_number(self) -> str:
        """Allocate the next collection number, shown only once accepted."""

    @abstractmethod
    async def next_pos_event_id(self) -> int:
        """Stands in for pos_event.id bigserial."""

    # --- kiosk_order ---------------------------------------------------

    @abstractmethod
    async def save_order(self, order: KioskOrder) -> None: ...

    @abstractmethod
    async def get_order(self, order_id: str) -> KioskOrder | None: ...

    @abstractmethod
    async def get_order_by_display_id(self, display_id: str) -> KioskOrder | None:
        """Look up by external id. Any time window belongs to the caller."""

    @abstractmethod
    async def get_order_by_idempotency_key(
        self, merchant_id: str, idempotency_key: str
    ) -> KioskOrder | None: ...

    @abstractmethod
    async def orders_past_deadline(self, now: datetime) -> list[KioskOrder]:
        """Every SENT_TO_POS order whose deadline has passed."""

    @abstractmethod
    async def orders_created_on(self, day: date) -> list[KioskOrder]:
        """Everything created on a given UTC day. Used by the daily rollup."""

    # --- payment / refund ----------------------------------------------

    @abstractmethod
    async def save_payment(self, payment: Payment) -> None: ...

    @abstractmethod
    async def get_payment_for_order(self, order_id: str) -> Payment | None: ...

    @abstractmethod
    async def list_payments_for_orders(self, order_ids: list[str]) -> list[Payment]: ...

    @abstractmethod
    async def save_refund(self, refund: Refund) -> None: ...

    @abstractmethod
    async def list_refunds(self, payment_id: str) -> list[Refund]: ...

    # --- pos_event -----------------------------------------------------

    @abstractmethod
    async def append_pos_event(self, event: PosEvent) -> None: ...

    @abstractmethod
    async def list_pos_events(self, display_id: str) -> list[PosEvent]: ...

    # --- webhook_ingress -----------------------------------------------

    @abstractmethod
    async def save_webhook_ingress(self, ingress: WebhookIngress) -> None:
        """Create or update. Called at least twice per inbound webhook."""

    @abstractmethod
    async def get_webhook_ingress(self, ingress_id: str) -> WebhookIngress | None: ...

    @abstractmethod
    async def claim_event_id(self, event_id: str) -> bool:
        """Atomically claim `event_id`.

        Returns True the first time an event id is seen and False for every
        replay. Only reachable when WEBHOOK_EVENT_ID is on — the contract as
        it stands has no event id to claim.
        """

    # --- shared helpers -------------------------------------------------

    def _mirror(self, table: str, record: dict[str, Any]) -> None:
        self.mirror.write(table, record)
