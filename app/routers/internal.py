"""Internal endpoints. Not for the kiosk and not for Kitchry.

Three scheduled jobs, all protected by a shared secret header and all
designed to be driven by Cloud Scheduler:

    /internal/sweep        every minute — resolve orders past their deadline
    /internal/healthcheck  every minute — POS_HEALTHCHECK
    /internal/rollup       daily        — DAILY_ROLLUP
"""

from __future__ import annotations

import hmac
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Request

from app.schemas import HealthcheckResponse, RollupResponse, SweepResponse

router = APIRouter(prefix="/internal", tags=["internal"])


def _require_secret(request: Request, provided: str | None) -> None:
    expected = request.app.state.ctx.config.internal_secret
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="invalid or missing X-Internal-Secret")


@router.post("/sweep", response_model=SweepResponse)
async def sweep(
    request: Request,
    x_internal_secret: Annotated[str | None, Header()] = None,
) -> SweepResponse:
    """Resolve every SENT_TO_POS order past its deadline.

    Idempotent: a second run finds nothing, because the orders it resolved
    are no longer SENT_TO_POS.
    """
    _require_secret(request, x_internal_secret)
    return SweepResponse(**await request.app.state.ctx.sweeper.run())


@router.post("/healthcheck", response_model=HealthcheckResponse)
async def healthcheck(
    request: Request,
    x_internal_secret: Annotated[str | None, Header()] = None,
) -> HealthcheckResponse:
    """Ping Kitchry and emit POS_HEALTHCHECK."""
    _require_secret(request, x_internal_secret)
    return HealthcheckResponse(**await request.app.state.ctx.healthcheck.run())


@router.post("/rollup", response_model=RollupResponse)
async def rollup(
    request: Request,
    x_internal_secret: Annotated[str | None, Header()] = None,
    day: Annotated[date | None, Query(description="UTC day, defaults to today")] = None,
) -> RollupResponse:
    """Emit DAILY_ROLLUP per merchant.

    Warns when `paid` exceeds `accepted + cancelled` — orders charged and
    never resolved either way. The original rollup printed exactly that
    discrepancy and said nothing about it.
    """
    _require_secret(request, x_internal_secret)
    return RollupResponse(**await request.app.state.ctx.rollup.run(day))
