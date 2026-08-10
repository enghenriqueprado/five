"""Wiring.

Everything is constructed once, at startup, and hung off `app.state.ctx`.
The flow is chosen here — the one place LEGACY_FLOW is read — so no request
handler has to know which flow it is running.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.config import Config
from app.fake_kitchry import FakeKitchry
from app.flows import CorrectedFlow, Flow, LegacyFlow
from app.services.jobs import DailyRollupJob, HealthcheckJob
from app.services.kitchry_client import KitchryClient
from app.services.orders import OrderService
from app.services.payments import PaymentService
from app.services.sweeper import Sweeper
from app.services.webhooks import WebhookProcessor
from app.store import Store, build_store


@dataclass
class AppContext:
    config: Config
    store: Store
    orders: OrderService
    payments: PaymentService
    kitchry: KitchryClient
    flow: Flow
    webhooks: WebhookProcessor
    sweeper: Sweeper
    healthcheck: HealthcheckJob
    rollup: DailyRollupJob
    fake_kitchry: FakeKitchry

    def bind_app(self, app: Any) -> None:
        """Hand the ASGI app to the two components that dispatch into it."""
        self.kitchry.bind_app(app)
        self.fake_kitchry.bind_app(app)


def build_context(config: Config, store: Store | None = None) -> AppContext:
    store = store or build_store(config)
    payments = PaymentService(store, config.legacy_flow)
    kitchry = KitchryClient(config)
    flow: Flow = (
        LegacyFlow(config, store, payments, kitchry)
        if config.legacy_flow
        else CorrectedFlow(config, store, payments, kitchry)
    )
    return AppContext(
        config=config,
        store=store,
        orders=OrderService(store, config.legacy_flow),
        payments=payments,
        kitchry=kitchry,
        flow=flow,
        webhooks=WebhookProcessor(store, flow, config),
        sweeper=Sweeper(store, flow, kitchry, config),
        healthcheck=HealthcheckJob(kitchry),
        rollup=DailyRollupJob(store),
        fake_kitchry=FakeKitchry(config),
    )
