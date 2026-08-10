"""The fake Kitchry POS.

NOT PART OF THE REAL SERVICE. This stands in for the third-party point of
sale so the whole case is demonstrable end to end with nobody else involved.
It keeps its own state, in memory, and the real service only ever reaches it
over the HTTP client in app/services/kitchry_client.py.

`test_behaviour` is a test affordance, not part of the contract. No such
field exists in Kitchry's real API; it is here so a tester can force any
outcome from the POS, including the ones that caused the incident.

The fake follows the contract in the two places the contract is the point:
webhooks carry an `event_id` only when WEBHOOK_EVENT_ID is on, and the status
lookup only answers when POS_STATUS_LOOKUP is on.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

import httpx

from app.config import Config
from app.identifiers import event_id, vendor_ref
from app.logging_setup import POS_GATEWAY, log
from app.services.signatures import sign

WEBHOOK_PATH = "/webhooks/kitchry"
INTERNAL_BASE_URL = "http://five.internal"


class TestBehaviour(StrEnum):
    ACCEPT_FAST = "accept_fast"
    ACCEPT_SLOW = "accept_slow"
    ACCEPT_LATE = "accept_late"
    REJECT = "reject"
    SILENT = "silent"
    DUPLICATE_ACCEPT = "duplicate_accept"
    BAD_SIGNATURE = "bad_signature"
    ERROR_5XX = "error_5xx"


DEFAULT_BEHAVIOUR = TestBehaviour.ACCEPT_FAST

# Seconds before the webhook fires, before TEST_DELAY_SCALE is applied.
BASE_DELAYS: dict[TestBehaviour, float] = {
    TestBehaviour.ACCEPT_FAST: 2.0,
    TestBehaviour.ACCEPT_SLOW: 45.0,
    TestBehaviour.ACCEPT_LATE: 35 * 60.0,  # past any sane deadline, and past the 30m window
    TestBehaviour.REJECT: 3.0,
    TestBehaviour.DUPLICATE_ACCEPT: 2.0,
    TestBehaviour.BAD_SIGNATURE: 2.0,
}

DUPLICATE_GAP_SECONDS = 1.0
REJECT_REASON = "ITEM_UNAVAILABLE"


@dataclass
class QueuedOrder:
    external_id: str
    vendor_ref: str
    behaviour: TestBehaviour
    received_at: datetime
    status: str = "queued"
    occurred_at: datetime | None = None
    payload: dict[str, Any] = field(default_factory=dict)


def now() -> datetime:
    return datetime.now(timezone.utc)


def rfc3339(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


class FakeKitchry:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.orders: dict[str, QueuedOrder] = {}
        self.idempotency: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._app: Any | None = None

    def bind_app(self, app: Any) -> None:
        """The app to deliver webhooks back into."""
        self._app = app

    # --- API surface used by the router --------------------------------

    def receive_order(
        self, external_id: str, behaviour: TestBehaviour, body: dict[str, Any]
    ) -> dict[str, Any]:
        queued = QueuedOrder(
            external_id=external_id,
            vendor_ref=vendor_ref(),
            behaviour=behaviour,
            received_at=now(),
            payload=body,
        )
        # No idempotency key means no way to tell a retry from a new order:
        # the second send simply replaces the first and the kitchen gets two.
        self.orders[external_id] = queued
        self._schedule(queued)
        return {
            "status": "queued",
            "received_at": rfc3339(queued.received_at),
            "vendor_ref": queued.vendor_ref,
        }

    def lookup(self, external_id: str) -> tuple[int, dict[str, Any]]:
        queued = self.orders.get(external_id)
        if queued is None:
            return 404, {"external_id": external_id, "status": "unknown"}
        return 200, {
            "external_id": external_id,
            "status": queued.status,
            "vendor_ref": queued.vendor_ref,
            "occurred_at": rfc3339(queued.occurred_at or queued.received_at),
        }

    async def wait_for_pending(self, timeout: float = 5.0) -> None:
        """Used by the tests: settle every scheduled webhook."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    # --- scheduling ----------------------------------------------------

    def _schedule(self, queued: QueuedOrder) -> None:
        if queued.behaviour is TestBehaviour.SILENT:
            # 202 and then nothing, ever. This is ORD-8842.
            return
        delay = BASE_DELAYS[queued.behaviour] * self.config.test_delay_scale
        self._spawn(self._fire(queued, delay))

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _fire(self, queued: QueuedOrder, delay: float) -> None:
        await asyncio.sleep(delay)
        behaviour = queued.behaviour

        if behaviour is TestBehaviour.REJECT:
            queued.status = "rejected"
            queued.occurred_at = now()
            await self._deliver(self._event(queued, "order.rejected", REJECT_REASON))
            return

        queued.status = "accepted"
        queued.occurred_at = now()
        event = self._event(queued, "order.accepted", None)

        if behaviour is TestBehaviour.BAD_SIGNATURE:
            await self._deliver(event, valid_signature=False)
            return

        await self._deliver(event)
        if behaviour is TestBehaviour.DUPLICATE_ACCEPT:
            # Byte-for-byte the same payload. With WEBHOOK_EVENT_ID on that is
            # a replay of one event; without it the receiver has no way to
            # know it is not two.
            await asyncio.sleep(DUPLICATE_GAP_SECONDS * self.config.test_delay_scale)
            await self._deliver(event)

    def _event(self, queued: QueuedOrder, event: str, reason: str | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": event,
            "external_id": queued.external_id,
            "vendor_ref": queued.vendor_ref,
            "occurred_at": rfc3339(queued.occurred_at or now()),
            "reason": reason,
        }
        if self.config.use_webhook_event_id:
            # WEBHOOK_EVENT_ID: the contract change that makes deduplication
            # possible at all. Without it there is no stable id in the payload.
            payload = {"event_id": event_id(), **payload}
        return payload

    async def _deliver(self, event: dict[str, Any], valid_signature: bool = True) -> None:
        if self._app is None:
            return
        body = json.dumps(event).encode("utf-8")
        secret = self.config.kitchry_webhook_secret
        signature = sign(body, secret if valid_signature else f"{secret}-not-the-secret")
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._app),
                base_url=INTERNAL_BASE_URL,
                timeout=10.0,
            ) as client:
                response = await client.post(
                    WEBHOOK_PATH,
                    content=body,
                    headers={
                        "Content-Type": "application/json",
                        "X-Kitchry-Signature": signature,
                    },
                )
            log(
                "FAKE_KITCHRY_WEBHOOK_SENT",
                POS_GATEWAY,
                display_id=event["external_id"],
                event_type=event["event"],
                event_id=event.get("event_id"),
                valid_signature=valid_signature,
                http=response.status_code,
            )
        except Exception as exc:  # a fake POS failing must not crash the app
            log(
                "FAKE_KITCHRY_WEBHOOK_FAILED",
                POS_GATEWAY,
                severity="ERROR",
                display_id=event["external_id"],
                error=str(exc),
            )
