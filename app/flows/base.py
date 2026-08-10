"""What the two flows share.

There are exactly two flows and they are separate classes, chosen once at
startup from LEGACY_FLOW. Everything they genuinely share — sending to the
POS, moving the order into a terminal state, the shape of the log lines —
lives here. Nothing in the request path branches on LEGACY_FLOW.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import Config
from app.domain import KioskOrder, OrderStatus, Payment, PosEvent, PosEventType
from app.logging_setup import (
    ORDER_ACCEPTED,
    ORDER_EXPIRED_NO_RESPONSE,
    ORDER_REJECTED,
    ORDER_SERVICE,
    log,
)
from app.services.kitchry_client import KitchryClient
from app.services.payments import PaymentService
from app.state_machine import transition
from app.status_vocabulary import order_status_column
from app.store import Store

NO_RESPONSE_REASON = "NO_POS_RESPONSE_BEFORE_DEADLINE"


def now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class PaymentOutcome:
    """What POST /payments returns. The two flows answer differently, and
    that difference is the defect."""

    http_status: int
    body: dict[str, Any]


class Flow(ABC):
    name: str
    legacy: bool

    def __init__(
        self,
        config: Config,
        store: Store,
        payments: PaymentService,
        kitchry: KitchryClient,
    ) -> None:
        self.config = config
        self.store = store
        self.payments = payments
        self.kitchry = kitchry

    # --- kiosk-facing ---------------------------------------------------

    @abstractmethod
    async def take_payment(
        self, order: KioskOrder, amount_minor: int, test_behaviour: str | None
    ) -> PaymentOutcome: ...

    # --- POS-facing -----------------------------------------------------

    @abstractmethod
    async def on_pos_accepted(
        self,
        order: KioskOrder,
        *,
        occurred_at: datetime | None,
        vendor_ref: str | None,
        source: str,
    ) -> str: ...

    @abstractmethod
    async def on_pos_rejected(
        self,
        order: KioskOrder,
        *,
        reason: str | None,
        occurred_at: datetime | None,
        source: str,
    ) -> str: ...

    @abstractmethod
    async def on_deadline_expired(self, order: KioskOrder) -> None: ...

    # --- shared ---------------------------------------------------------

    def status_column(self, order: KioskOrder) -> str:
        return order_status_column(order.status, self.legacy)

    async def dispatch_to_pos(self, order: KioskOrder, test_behaviour: str | None) -> KioskOrder:
        """Actually send the order to Kitchry. Raises PosSendFailed.

        Records the vendor_ref, the send timestamp and the pos_event row, but
        does not touch the order status — the two flows send at different
        moments and reach SENT_TO_POS by different routes.
        """
        vendor_ref = await self.kitchry.send_order(order, test_behaviour)
        order.vendor_ref = vendor_ref
        order.sent_to_pos_at = now()
        await self.store.save_order(order)
        await self.record_pos_event(
            order.display_id,
            PosEventType.QUEUED,
            {"vendor_ref": vendor_ref, "reason": None},
        )
        return order

    async def _send_to_pos(self, order: KioskOrder, test_behaviour: str | None) -> KioskOrder:
        """AUTHORISED order -> SENT_TO_POS, sending as part of the payment."""
        order = await self.dispatch_to_pos(order, test_behaviour)
        transition(order, OrderStatus.SENT_TO_POS)
        await self.store.save_order(order)
        return order

    async def on_order_created(
        self, order: KioskOrder, test_behaviour: str | None
    ) -> KioskOrder:
        """Called at the end of POST /orders.

        The corrected flow does nothing here: it will not put an order on the
        pass before the card is authorised. Legacy sends it straight away,
        which is what the contract does today.
        """
        return order

    async def record_pos_event(
        self, display_id: str, event_type: PosEventType | str, payload: dict[str, Any]
    ) -> None:
        await self.store.append_pos_event(
            PosEvent(
                id=await self.store.next_pos_event_id(),
                order_display_id=display_id,
                event_type=event_type,
                received_at=now(),
                payload=payload,
            )
        )

    def deadline_for(self, sent_at: datetime) -> datetime:
        return sent_at + timedelta(seconds=self.config.accept_deadline_seconds)

    async def _mark_accepted(self, order: KioskOrder, *, source: str) -> KioskOrder:
        transition(order, OrderStatus.ACCEPTED)
        order.accepted_at = now()
        order.resolved_at = order.accepted_at
        order.resolution_reason = "POS_ACCEPTED"
        if order.collection_number is None:
            order.collection_number = await self.store.next_collection_number()
        await self.store.save_order(order)
        log(
            ORDER_ACCEPTED,
            ORDER_SERVICE,
            display_id=order.display_id,
            accepted_at=order.accepted_at,
            status=self.status_column(order),
            elapsed_from_send_ms=self.elapsed_from_send_ms(order),
            source=source,
        )
        return order

    async def _mark_rejected(
        self, order: KioskOrder, *, reason: str | None, source: str
    ) -> KioskOrder:
        transition(order, OrderStatus.REJECTED)
        order.resolved_at = now()
        order.resolution_reason = reason or "POS_REJECTED"
        await self.store.save_order(order)
        log(
            ORDER_REJECTED,
            ORDER_SERVICE,
            display_id=order.display_id,
            status=self.status_column(order),
            reason=order.resolution_reason,
            elapsed_from_send_ms=self.elapsed_from_send_ms(order),
            source=source,
        )
        return order

    async def _mark_expired(self, order: KioskOrder) -> KioskOrder:
        transition(order, OrderStatus.EXPIRED_NO_RESPONSE)
        order.resolved_at = now()
        order.resolution_reason = NO_RESPONSE_REASON
        await self.store.save_order(order)
        log(
            ORDER_EXPIRED_NO_RESPONSE,
            ORDER_SERVICE,
            severity="WARNING",
            display_id=order.display_id,
            status=self.status_column(order),
            deadline_at=order.deadline_at,
            elapsed_from_send_ms=self.elapsed_from_send_ms(order),
        )
        return order

    @staticmethod
    def elapsed_from_send_ms(order: KioskOrder, at: datetime | None = None) -> int | None:
        """Measured from sent_to_pos_at, never from created_at.

        The original could only measure from created_at, which is when the row
        was written — the gap between the two is why acceptance latency was
        not measurable.
        """
        if order.sent_to_pos_at is None:
            return None
        end = at or order.resolved_at or now()
        return int((end - order.sent_to_pos_at).total_seconds() * 1000)

    async def _payment_for(self, order: KioskOrder) -> Payment | None:
        return await self.store.get_payment_for_order(order.id)
