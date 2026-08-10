from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter(tags=["ops"])


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, object]:
    """Liveness, plus which mode this instance is in.

    "Which flags is this running with" is the first question anyone asks
    during a demo, and the Postman folders check it before asserting anything.
    """
    config = request.app.state.ctx.config
    return {
        "status": "ok",
        "flow": "legacy" if config.legacy_flow else "corrected",
        "store": config.store,
        "bigquery_enabled": config.bigquery_enabled,
        "accept_deadline_seconds": config.accept_deadline_seconds,
        "flags": config.flags(),
    }
