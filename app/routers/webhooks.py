"""Inbound webhooks from Kitchry.

The handler reads the raw body and hands it straight to the processor: the
signature is computed over the exact bytes that arrived, so nothing may
re-serialise the payload first.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["kitchry webhooks"])


@router.post("/webhooks/kitchry")
async def kitchry_webhook(
    request: Request,
    x_kitchry_signature: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    raw_body = await request.body()
    source_ip = request.client.host if request.client else "unknown"
    result = await request.app.state.ctx.webhooks.process(
        raw_body, x_kitchry_signature, source_ip
    )
    return JSONResponse(status_code=result.http_status, content=result.body())
