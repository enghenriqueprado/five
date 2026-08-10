"""Request and response models for the kiosk-facing API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, Field


class OrderLineRequest(BaseModel):
    sku: str
    qty: Annotated[int, Field(ge=1, le=99)]


class CreateOrderRequest(BaseModel):
    device_id: str
    # Contract v2.4: the idempotency key is a body field, not a header. The
    # format in the case is the kiosk session id plus a counter, e.g. 6f1c9a02-1.
    idempotency_key: str
    merchant_id: str
    currency: str = "GBP"
    lines: Annotated[list[OrderLineRequest], Field(min_length=1)]
    # Demo control only, and only read by the legacy flow, which is the one
    # that sends the order to Kitchry here rather than at payment time.
    test_behaviour: str | None = None


class CreateOrderResponse(BaseModel):
    order_id: str
    display_id: str
    total_minor: int
    currency: str
    status: str


class PaymentRequest(BaseModel):
    order_id: str
    amount_minor: Annotated[int, Field(ge=1)]
    # Demo control only: passed straight through to the fake Kitchry so a
    # tester can force any POS outcome. Not a contract field, and a real kiosk
    # would never send it.
    test_behaviour: str | None = None


class OrderStatusResponse(BaseModel):
    order_id: str
    display_id: str
    status: str  # the value in kiosk_order.status, in whichever vocabulary
    total_minor: int
    currency: str
    terminal: bool
    payment_state: str | None = None
    created_at: datetime | None = None
    accepted_at: datetime | None = None
    sent_to_pos_at: datetime | None = None
    deadline_at: datetime | None = None
    resolved_at: datetime | None = None
    outcome: str | None = None
    reason: str | None = None
    collection_number: str | None = None
    vendor_ref: str | None = None
    refunds: int = 0
    poll_after_ms: int | None = None


class SweepResponse(BaseModel):
    swept_at: datetime
    candidates: int
    expired: int
    accepted_via_status_fallback: int
    rejected_via_status_fallback: int
    status_lookup_enabled: bool
    details: list[dict[str, Any]]


class HealthcheckResponse(BaseModel):
    vendor: str
    http: int
    healthy: bool


class RollupResponse(BaseModel):
    day: str
    merchants: list[dict[str, Any]]
    unaccounted_total: int
