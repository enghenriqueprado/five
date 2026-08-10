from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter(tags=["ops"])


@router.get("/healthz")
@router.get("/health")
async def healthz(request: Request) -> dict[str, object]:
    """Liveness, plus which mode this instance is in.

    "Which flags is this running with" is the first question anyone asks
    during a demo, and the Postman folders check it before asserting anything.

    Served on two paths, and the second one is not decoration. Google's
    frontend swallows the exact lowercase path /healthz on *.run.app and
    never forwards it to the container — verified on this service, where
    /healthz returned Google's own HTML 404 while /Healthz returned our
    JSON one. /healthz is what the brief asked for and works everywhere
    else, including behind a custom domain; /health is what to call on a
    run.app URL.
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
