"""Client for the Kitchry POS API.

Retry behaviour is contract v2.4 exactly: on a 5xx or a timeout the send is
retried twice, at 1s and then 3s, and if the third attempt fails the kiosk's
POST /orders call fails with a 502. POS_ORDER_SEND_START is logged per
attempt carrying attempt=1|2|3.

The contract sends no idempotency key, so a retry after a 5xx that Kitchry
actually processed puts the order on the pass twice. POS_IDEMPOTENCY_KEY
turns that off by sending Idempotency-Key: {order_id}.

Points at the bundled fake by default (KITCHRY_BASE_URL=self, dispatched
in-process so no self-addressed network call is needed), or at any real base
URL. Nothing in this module knows that the fake exists.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

from app.config import Config
from app.domain import KioskOrder
from app.logging_setup import (
    POS_GATEWAY,
    POS_HEALTHCHECK,
    POS_ORDER_SEND_FAILED,
    POS_ORDER_SEND_START,
    POS_ORDER_SENT,
    VENDOR,
    log,
)

# Contract v2.4: two retries, at 1s and then 3s.
RETRY_DELAYS_SECONDS: tuple[float, ...] = (1.0, 3.0)
SEND_ATTEMPTS = len(RETRY_DELAYS_SECONDS) + 1
REQUEST_TIMEOUT_SECONDS = 10.0


class PosSendFailed(Exception):
    """Kitchry did not accept the order for queueing after every retry."""

    def __init__(self, message: str, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


class PosUnavailable(Exception):
    """The status lookup could not be completed. Not the same as 'unknown'."""


class KitchryClient:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._app: Any | None = None

    def bind_app(self, app: Any) -> None:
        """Give the client the ASGI app so KITCHRY_BASE_URL=self can dispatch
        to the bundled fake without a network round trip."""
        self._app = app

    @property
    def endpoint_base(self) -> str:
        return (
            "self:/fake-kitchry" if self.config.kitchry_is_in_process else self.config.kitchry_base_url
        )

    def _client(self) -> httpx.AsyncClient:
        if self.config.kitchry_is_in_process:
            if self._app is None:
                raise PosUnavailable("in-process Kitchry selected but no app bound")
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._app),
                base_url="http://five.internal/fake-kitchry",
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        return httpx.AsyncClient(
            base_url=self.config.kitchry_base_url, timeout=REQUEST_TIMEOUT_SECONDS
        )

    async def send_order(self, order: KioskOrder, test_behaviour: str | None) -> str:
        """POST the order to Kitchry and return its vendor_ref."""
        payload: dict[str, Any] = {
            "external_id": order.display_id,
            "location": order.merchant_id.split("-")[-1],
            "items": [{"plu": line.sku, "qty": line.qty} for line in order.lines],
        }
        if test_behaviour:
            payload["test_behaviour"] = test_behaviour

        headers: dict[str, str] = {}
        if self.config.send_pos_idempotency_key:
            # POS_IDEMPOTENCY_KEY: a retry Kitchry already processed returns
            # the original 202 instead of queueing a second kitchen order.
            headers["Idempotency-Key"] = order.id

        last_error = "unknown"
        for attempt in range(1, SEND_ATTEMPTS + 1):
            log(
                POS_ORDER_SEND_START,
                POS_GATEWAY,
                display_id=order.display_id,
                vendor=VENDOR,
                endpoint=f"{self.endpoint_base}/v2/orders",
                attempt=attempt,
            )
            started = time.monotonic()
            status_code: int | None = None
            try:
                async with self._client() as client:
                    response = await client.post("/v2/orders", json=payload, headers=headers)
                status_code = response.status_code
                if status_code < 500:
                    response.raise_for_status()
                    body = response.json()
                    vendor_ref = str(body["vendor_ref"])
                    log(
                        POS_ORDER_SENT,
                        POS_GATEWAY,
                        display_id=order.display_id,
                        vendor=VENDOR,
                        http=status_code,
                        duration_ms=_elapsed_ms(started),
                        vendor_ref=vendor_ref,
                        body=json.dumps(body, separators=(",", ":")),
                        attempt=attempt,
                    )
                    return vendor_ref
                last_error = f"http {status_code}"
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"

            log(
                POS_ORDER_SEND_FAILED,
                POS_GATEWAY,
                severity="WARNING" if attempt < SEND_ATTEMPTS else "ERROR",
                display_id=order.display_id,
                vendor=VENDOR,
                http=status_code,
                duration_ms=_elapsed_ms(started),
                attempt=attempt,
                attempts_allowed=SEND_ATTEMPTS,
                error=last_error,
            )
            if attempt <= len(RETRY_DELAYS_SECONDS):
                await asyncio.sleep(
                    RETRY_DELAYS_SECONDS[attempt - 1] * self.config.test_delay_scale
                )

        raise PosSendFailed(last_error, SEND_ATTEMPTS)

    async def get_status(self, external_id: str) -> dict[str, Any] | None:
        """Fallback status lookup, behind POS_STATUS_LOOKUP.

        Returns None when Kitchry has never heard of the order (404), which is
        what tells "Kitchry never accepted" apart from "Kitchry accepted and
        the webhook was lost".
        """
        try:
            async with self._client() as client:
                response = await client.get(f"/v2/orders/{external_id}")
        except httpx.HTTPError as exc:
            raise PosUnavailable(str(exc)) from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise PosUnavailable(f"http {response.status_code}")
        return dict(response.json())

    async def healthcheck(self) -> int:
        """Ping Kitchry and log POS_HEALTHCHECK. Returns the HTTP status."""
        started = time.monotonic()
        try:
            async with self._client() as client:
                response = await client.get("/v2/health")
            status_code = response.status_code
        except httpx.HTTPError:
            status_code = 0
        log(
            POS_HEALTHCHECK,
            POS_GATEWAY,
            severity="INFO" if status_code == 200 else "WARNING",
            vendor=VENDOR,
            http=status_code,
            duration_ms=_elapsed_ms(started),
        )
        return status_code


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
