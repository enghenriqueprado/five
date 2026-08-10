"""Application entry point."""

from __future__ import annotations

from fastapi import FastAPI

from app.config import Config
from app.context import AppContext, build_context
from app.fake_kitchry import router as fake_kitchry_router
from app.logging_setup import ORDER_SERVICE, configure, log
from app.routers import health, internal, kiosk, webhooks
from app.store import Store

DESCRIPTION = """
Order integrity between a self-service kiosk and the Kitchry POS.

The card is authorised at the tap and captured only when the POS accepts. If
the POS rejects or never answers, the authorisation is voided and the
customer is not charged.
"""


def create_app(config: Config | None = None, store: Store | None = None) -> FastAPI:
    config = config or Config.from_env()
    configure(config.log_level)

    app = FastAPI(title="five — order integrity service", description=DESCRIPTION, version="1.0.0")
    context: AppContext = build_context(config, store)
    context.bind_app(app)
    app.state.ctx = context

    app.include_router(health.router)
    app.include_router(kiosk.router)
    app.include_router(webhooks.router)
    app.include_router(internal.router)
    # The third-party stand-in, clearly fenced off under its own prefix.
    app.include_router(fake_kitchry_router)

    log(
        "SERVICE_STARTED",
        ORDER_SERVICE,
        flow="legacy" if config.legacy_flow else "corrected",
        store=config.store,
        bigquery_enabled=config.bigquery_enabled,
        accept_deadline_seconds=config.accept_deadline_seconds,
        kitchry_base_url=config.kitchry_base_url,
        test_delay_scale=config.test_delay_scale,
        **config.flags(),
    )
    return app


app = create_app()


if __name__ == "__main__":  # local convenience only; Cloud Run uses the CMD
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=Config.from_env().port)
