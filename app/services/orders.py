"""Order creation."""

from __future__ import annotations

from datetime import datetime, timezone

from app.catalogue import UnknownSku, price_line
from app.domain import CURRENCY, KioskOrder, OrderLine, OrderStatus
from app.identifiers import new_uuid
from app.logging_setup import ORDER_CREATED, ORDER_SERVICE, log
from app.schemas import CreateOrderRequest
from app.status_vocabulary import order_status_column
from app.store import Store


class UnsupportedCurrency(Exception):
    pass


class OrderService:
    def __init__(self, store: Store, legacy: bool) -> None:
        self.store = store
        self.legacy = legacy

    async def create(self, request: CreateOrderRequest) -> tuple[KioskOrder, bool]:
        """Create an order, or return the existing one for a replayed key.

        The idempotency key arrives in the request body, not as a header —
        that is what contract v2.4 specifies — and its format in the case is
        the kiosk session id plus a counter, e.g. 6f1c9a02-1. It is scoped to
        the merchant, so two merchants can use the same key without colliding.

        The second element of the tuple is True when this was a replay.
        """
        existing = await self.store.get_order_by_idempotency_key(
            request.merchant_id, request.idempotency_key
        )
        if existing is not None:
            log(
                ORDER_CREATED,
                ORDER_SERVICE,
                order_id=existing.id,
                display_id=existing.display_id,
                merchant=existing.merchant_id,
                device=existing.channel_id,
                total_minor=existing.total_minor,
                currency=CURRENCY,
                status=order_status_column(existing.status, self.legacy),
                replayed=True,
            )
            return existing, True

        if request.currency.upper() != CURRENCY:
            raise UnsupportedCurrency(request.currency)

        lines: list[OrderLine] = []
        total_minor = 0
        for requested in request.lines:
            sku, line_total = price_line(requested.sku, requested.qty)  # raises UnknownSku
            lines.append(
                OrderLine(
                    sku=sku.sku,
                    name=sku.name,
                    qty=requested.qty,
                    unit_price_minor=sku.unit_price_minor,
                    line_total_minor=line_total,
                )
            )
            total_minor += line_total

        order = KioskOrder(
            id=new_uuid(),
            display_id=await self.store.next_display_id(),
            channel_id=request.device_id,
            merchant_id=request.merchant_id,
            created_at=datetime.now(timezone.utc),
            accepted_at=None,
            status=OrderStatus.CREATED,
            total_minor=total_minor,
            idempotency_key=request.idempotency_key,
            lines=lines,
        )
        await self.store.save_order(order)
        log(
            ORDER_CREATED,
            ORDER_SERVICE,
            order_id=order.id,
            display_id=order.display_id,
            merchant=order.merchant_id,
            device=order.channel_id,
            total_minor=order.total_minor,
            currency=CURRENCY,
            status=order_status_column(order.status, self.legacy),
        )
        return order, False


__all__ = ["OrderService", "UnknownSku", "UnsupportedCurrency"]
