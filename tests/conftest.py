"""Test fixtures.

Everything runs against the memory store with no network: the fake Kitchry is
dispatched in-process, and TEST_DELAY_SCALE is 0 so no test waits on a timer.

Two starting points:

    build_client()        contract v2.4 as it stands — all four proposal
                          flags off, which is the shipped default
    build_fixed_client()  every proposed change on

The `client` fixture is the fixed one, because most tests are about the
corrected behaviour. Tests that assert the as-is behaviour ask for
build_client() explicitly.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.main import create_app
from app.services.signatures import sign

WEBHOOK_SECRET = "test-webhook-secret"
INTERNAL_SECRET = "test-internal-secret"

BASE_CONFIG = Config(
    store="memory",
    bigquery_enabled=False,
    legacy_flow=False,
    accept_deadline_seconds=120,
    kitchry_webhook_secret=WEBHOOK_SECRET,
    internal_secret=INTERNAL_SECRET,
    test_delay_scale=0.0,
    log_level="DEBUG",
)

ALL_FIXES = {
    "pos_idempotency_key": True,
    "webhook_event_id": True,
    "match_without_window": True,
    "pos_status_lookup": True,
}

# Avocado toast x2 + flat white x2 + espresso = 2460, the value of ORD-8842.
DEFAULT_LINES = [
    {"sku": "AVO_TOAST", "qty": 2},
    {"sku": "FLAT_WHITE", "qty": 2},
    {"sku": "ESPRESSO", "qty": 1},
]
DEFAULT_TOTAL_MINOR = 2460


def build_client(**overrides: Any) -> TestClient:
    """The service as it ships: contract v2.4, no proposed changes."""
    return TestClient(create_app(replace(BASE_CONFIG, **overrides)))


def build_fixed_client(**overrides: Any) -> TestClient:
    """Every proposed change switched on."""
    return TestClient(create_app(replace(BASE_CONFIG, **ALL_FIXES, **overrides)))


@pytest.fixture()
def client() -> Iterator[TestClient]:
    with build_fixed_client() as test_client:
        yield test_client


@pytest.fixture()
def as_is_client() -> Iterator[TestClient]:
    with build_client() as test_client:
        yield test_client


def create_order(
    client: TestClient,
    idempotency_key: str = "6f1c9a02-1",
    lines: list[dict] | None = None,
    test_behaviour: str | None = None,
) -> dict:
    """`test_behaviour` only matters under LEGACY_FLOW, which sends the order
    to Kitchry here rather than at payment time."""
    body: dict[str, Any] = {
        "device_id": "kiosk-cmdn-01",
        "idempotency_key": idempotency_key,
        "merchant_id": "4f2a-camden",
        "currency": "GBP",
        "lines": lines or DEFAULT_LINES,
    }
    if test_behaviour is not None:
        body["test_behaviour"] = test_behaviour
    response = client.post("/orders", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def pay(client: TestClient, order: dict, test_behaviour: str | None = None) -> Any:
    body: dict[str, Any] = {"order_id": order["order_id"], "amount_minor": order["total_minor"]}
    if test_behaviour is not None:
        body["test_behaviour"] = test_behaviour
    return client.post("/payments", json=body)


def get_order(client: TestClient, order_id: str) -> dict:
    response = client.get(f"/orders/{order_id}")
    assert response.status_code == 200, response.text
    return response.json()


def poll_until_terminal(client: TestClient, order_id: str, timeout: float = 5.0) -> dict:
    """The fake POS answers on a background task, so poll like a kiosk would."""
    deadline = time.monotonic() + timeout
    order = get_order(client, order_id)
    while not order["terminal"] and time.monotonic() < deadline:
        time.sleep(0.02)
        order = get_order(client, order_id)
    return order


def webhook_payload(
    display_id: str,
    event: str = "order.accepted",
    event_id: str | None = "evt_TEST0000000000000000000001",
    reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event": event,
        "external_id": display_id,
        "vendor_ref": "ktc_q_ab12cd",
        "occurred_at": "2026-07-24T13:14:44Z",
        "reason": reason,
    }
    if event_id is not None:
        payload = {"event_id": event_id, **payload}
    return payload


def post_webhook(
    client: TestClient,
    payload: dict[str, Any],
    secret: str = WEBHOOK_SECRET,
    signature: str | None = None,
) -> Any:
    body = json.dumps(payload).encode("utf-8")
    return client.post(
        "/webhooks/kitchry",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Kitchry-Signature": signature if signature is not None else sign(body, secret),
        },
    )


def sweep(client: TestClient, secret: str = INTERNAL_SECRET) -> Any:
    return client.post("/internal/sweep", headers={"X-Internal-Secret": secret})


def rollup(client: TestClient, secret: str = INTERNAL_SECRET) -> Any:
    return client.post("/internal/rollup", headers={"X-Internal-Secret": secret})


def logged_events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """Every structured log line emitted so far, parsed."""
    events = []
    for line in capsys.readouterr().out.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


def event_names(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [e.get("event") for e in logged_events(capsys)]
