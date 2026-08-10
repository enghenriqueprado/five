"""HTTP surface of the fake Kitchry POS, mounted under /fake-kitchry.

Separate router, separate module, separate prefix: it should be obvious at a
glance that none of this is part of the real service.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.fake_kitchry.simulator import DEFAULT_BEHAVIOUR, FakeKitchry, TestBehaviour

router = APIRouter(prefix="/fake-kitchry", tags=["fake-kitchry (not the real service)"])


class KitchryItem(BaseModel):
    plu: str
    qty: int = 1


class KitchryOrderRequest(BaseModel):
    external_id: str
    location: str | None = None
    items: list[KitchryItem] = []
    # A test affordance, not a contract field. See the module docstring.
    test_behaviour: str | None = None


def _simulator(request: Request) -> FakeKitchry:
    return request.app.state.ctx.fake_kitchry


def _resolve_behaviour(header: str | None, body_value: str | None) -> TestBehaviour | None:
    """The header wins, so a behaviour can be forced without touching the
    body. Absent everywhere means accept_fast."""
    raw = header or body_value
    if raw is None or raw == "":
        return DEFAULT_BEHAVIOUR
    try:
        return TestBehaviour(raw.strip().lower())
    except ValueError:
        return None


@router.get("/v2/health")
async def health() -> dict[str, str]:
    """What the POS_HEALTHCHECK job pings."""
    return {"status": "ok", "vendor": "kitchry"}


@router.post("/v2/orders")
async def create_order(
    payload: KitchryOrderRequest,
    request: Request,
    x_test_behaviour: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    simulator = _simulator(request)

    behaviour = _resolve_behaviour(x_test_behaviour, payload.test_behaviour)
    if behaviour is None:
        return JSONResponse(
            status_code=400,
            content={
                "error": "unknown test_behaviour",
                "supported": [b.value for b in TestBehaviour],
            },
        )

    if idempotency_key and idempotency_key in simulator.idempotency:
        # Only reachable when the caller sends the header, which the contract
        # does not: same key, original 202, original vendor_ref, and no second
        # order on the pass.
        return JSONResponse(status_code=202, content=simulator.idempotency[idempotency_key])

    if behaviour is TestBehaviour.ERROR_5XX:
        # Never recorded and never idempotent: the point is that the caller
        # retries, and that the retries are what duplicate a kitchen order.
        return JSONResponse(
            status_code=503,
            content={"error": "kitchen_queue_unavailable", "retry": True},
        )

    body: dict[str, Any] = payload.model_dump()
    response = simulator.receive_order(payload.external_id, behaviour, body)
    if idempotency_key:
        simulator.idempotency[idempotency_key] = response
    return JSONResponse(status_code=202, content=response)


@router.get("/v2/orders/{external_id}")
async def get_order(external_id: str, request: Request) -> JSONResponse:
    """Status lookup. Only exists once POS_STATUS_LOOKUP is agreed.

    With the flag off this answers 501, because today there is no such
    endpoint to call — which is why a lost webhook is indistinguishable from a
    POS that never accepted.
    """
    simulator = _simulator(request)
    if not simulator.config.use_pos_status_lookup:
        return JSONResponse(
            status_code=501,
            content={
                "error": "not_implemented",
                "note": "status lookup is not part of contract v2.4",
            },
        )
    status_code, body = simulator.lookup(external_id)
    return JSONResponse(status_code=status_code, content=body)
