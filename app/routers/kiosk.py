"""The kiosk-facing API."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.catalogue import UnknownSku
from app.context import AppContext
from app.domain import CURRENCY, KioskOrder, OrderStatus, Payment, PaymentState
from app.flows.corrected import POLL_AFTER_MS
from app.logging_setup import ORDER_SERVICE, ORDER_STATE, log
from app.schemas import (
    CreateOrderRequest,
    CreateOrderResponse,
    OrderStatusResponse,
    PaymentRequest,
)
from app.services.kitchry_client import PosSendFailed
from app.services.orders import UnsupportedCurrency
from app.services.payments import AmountMismatch
from app.status_vocabulary import order_status_column, payment_state_column

router = APIRouter(tags=["kiosk"])


def ctx(request: Request) -> AppContext:
    return request.app.state.ctx


@router.post("/orders", status_code=201, response_model=CreateOrderResponse)
async def create_order(payload: CreateOrderRequest, request: Request) -> CreateOrderResponse:
    """Create an order. Replaying an idempotency_key returns the original.

    Under LEGACY_FLOW this is also where the order is forwarded to Kitchry,
    which is what the contract does today: the kitchen has the order before
    the card has been touched. If Kitchry cannot be reached after the two
    retries, this call fails with a 502, as contract v2.4 specifies.
    """
    context = ctx(request)
    try:
        order, replayed = await context.orders.create(payload)
    except UnknownSku as exc:
        raise HTTPException(status_code=400, detail=f"unknown sku: {exc.sku}") from exc
    except UnsupportedCurrency as exc:
        raise HTTPException(status_code=400, detail=f"unsupported currency: {exc}") from exc

    if not replayed:
        try:
            order = await context.flow.on_order_created(order, payload.test_behaviour)
        except PosSendFailed as exc:
            raise HTTPException(
                status_code=502,
                detail=f"could not send the order to the POS after {exc.attempts} attempts",
            ) from exc

    return CreateOrderResponse(
        order_id=order.id,
        display_id=order.display_id,
        total_minor=order.total_minor,
        currency=CURRENCY,
        status=order_status_column(order.status, context.config.legacy_flow),
    )


@router.post("/payments")
async def take_payment(payload: PaymentRequest, request: Request) -> JSONResponse:
    """Authorise the card and send the order to the POS.

    In the corrected flow this returns 202 SENT_TO_POS: the money is held,
    nothing is captured, and the kiosk must poll. Under LEGACY_FLOW it
    returns 200 SUCCEEDED with a collection number, which is the defect.
    """
    context = ctx(request)
    order = await context.store.get_order(payload.order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    # Guard on the payment, not on the order status: under LEGACY_FLOW the
    # order is already with the POS by now, and may even have been accepted
    # before the customer reached the payment screen.
    if await context.store.get_payment_for_order(order.id) is not None:
        raise HTTPException(status_code=409, detail="this order has already been paid for")

    try:
        outcome = await context.flow.take_payment(
            order, payload.amount_minor, payload.test_behaviour
        )
    except AmountMismatch as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PosSendFailed as exc:
        # Contract v2.4: two retries, then the kiosk's call fails with a 502.
        # The authorisation is released, so the customer is not left holding a
        # charge for an order the POS never queued.
        payment = await context.store.get_payment_for_order(order.id)
        if payment is not None and payment.state is PaymentState.AUTHORISED:
            await context.payments.void(payment, reason="POS_SEND_FAILED")
        raise HTTPException(
            status_code=502,
            detail=f"could not send the order to the POS after {exc.attempts} attempts; "
            "the authorisation has been released",
        ) from exc

    return JSONResponse(status_code=outcome.http_status, content=_jsonable(outcome.body))


@router.get("/orders/{order_id}", response_model=OrderStatusResponse)
async def get_order(order_id: str, request: Request) -> OrderStatusResponse:
    """What the kiosk polls while it waits.

    Once terminal it carries the outcome, the reason where there is one, and
    the collection number only when ACCEPTED.
    """
    context = ctx(request)
    order = await context.store.get_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    payment = await context.store.get_payment_for_order(order_id)
    refunds = await context.store.list_refunds(payment.id) if payment else []
    legacy = context.config.legacy_flow

    log(
        ORDER_STATE,
        ORDER_SERVICE,
        severity="DEBUG",
        display_id=order.display_id,
        status=order_status_column(order.status, legacy),
        accepted_at=order.accepted_at,
        paid=bool(payment and payment.state in {PaymentState.CAPTURED, PaymentState.REFUNDED}),
    )
    return _order_status_response(order, payment, len(refunds), legacy)


def _order_status_response(
    order: KioskOrder, payment: Payment | None, refunds: int, legacy: bool
) -> OrderStatusResponse:
    terminal = order.is_terminal
    return OrderStatusResponse(
        order_id=order.id,
        display_id=order.display_id,
        status=order_status_column(order.status, legacy),
        total_minor=order.total_minor,
        currency=CURRENCY,
        terminal=terminal,
        payment_state=payment_state_column(payment.state, legacy) if payment else None,
        created_at=order.created_at,
        accepted_at=order.accepted_at,
        sent_to_pos_at=order.sent_to_pos_at,
        deadline_at=order.deadline_at,
        resolved_at=order.resolved_at,
        outcome=order_status_column(order.status, legacy) if terminal else None,
        reason=order.resolution_reason if terminal else None,
        collection_number=(
            order.collection_number if order.status is OrderStatus.ACCEPTED else None
        ),
        vendor_ref=order.vendor_ref,
        refunds=refunds,
        poll_after_ms=None if terminal else POLL_AFTER_MS,
    )


def _jsonable(body: dict) -> dict:
    """Datetimes to RFC 3339 for JSONResponse, which does not encode them."""
    return {
        key: (value.isoformat().replace("+00:00", "Z") if isinstance(value, datetime) else value)
        for key, value in body.items()
    }
