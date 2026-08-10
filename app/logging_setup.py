"""Structured JSON logging that matches the production log the case is drawn
from, line for line.

Three services emit: order-service, payment-service, pos-gateway. Every
record carries service, severity, event and timestamp, and the payload keys
are spelled the way backend-events.log spells them — `merchant` and `device`
rather than merchant_id and device_id, `vendor` rather than vendor_name, `sig`
rather than signature_result. Anyone diffing this output against the original
log should recognise it.

One deviation, deliberate: the original writes `WARN`, and this writes
`WARNING`, because WARNING is the token Cloud Logging's LogSeverity accepts.
Everything else is as the original has it.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any, Final

# --- services ----------------------------------------------------------

ORDER_SERVICE: Final = "order-service"
PAYMENT_SERVICE: Final = "payment-service"
POS_GATEWAY: Final = "pos-gateway"

# --- events that exist in the original log -----------------------------
# The spelling of these is not ours to change.

ORDER_CREATED: Final = "ORDER_CREATED"
POS_ORDER_SEND_START: Final = "POS_ORDER_SEND_START"
POS_ORDER_SENT: Final = "POS_ORDER_SENT"
POS_WEBHOOK_RECEIVED: Final = "POS_WEBHOOK_RECEIVED"
POS_WEBHOOK_HANDLED: Final = "POS_WEBHOOK_HANDLED"
POS_WEBHOOK_UNMATCHED: Final = "POS_WEBHOOK_UNMATCHED"
PAYMENT_INTENT_CREATED: Final = "PAYMENT_INTENT_CREATED"
PAYMENT_SUCCEEDED: Final = "PAYMENT_SUCCEEDED"
ORDER_CONFIRMED_TO_KIOSK: Final = "ORDER_CONFIRMED_TO_KIOSK"
ORDER_STATE: Final = "ORDER_STATE"
ORDER_ACCEPTED: Final = "ORDER_ACCEPTED"
ORDER_REJECTED: Final = "ORDER_REJECTED"
REFUND_INITIATED: Final = "REFUND_INITIATED"
REFUND_SUCCEEDED: Final = "REFUND_SUCCEEDED"
POS_HEALTHCHECK: Final = "POS_HEALTHCHECK"
DAILY_ROLLUP: Final = "DAILY_ROLLUP"

# --- events the corrected flow needs and the original had no name for ---

WEBHOOK_INGRESS: Final = "WEBHOOK_INGRESS"
WEBHOOK_DEDUPED: Final = "WEBHOOK_DEDUPED"
PAYMENT_AUTHORISED: Final = "PAYMENT_AUTHORISED"
PAYMENT_CAPTURED: Final = "PAYMENT_CAPTURED"
PAYMENT_VOIDED: Final = "PAYMENT_VOIDED"
ORDER_EXPIRED_NO_RESPONSE: Final = "ORDER_EXPIRED_NO_RESPONSE"
LATE_POS_ACCEPT: Final = "LATE_POS_ACCEPT"
ILLEGAL_TRANSITION: Final = "ILLEGAL_TRANSITION"
SWEEP_RUN: Final = "SWEEP_RUN"
POS_ORDER_SEND_FAILED: Final = "POS_ORDER_SEND_FAILED"

VENDOR: Final = "kitchry"

_SEVERITY_ORDER: Final[dict[str, int]] = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
}

_threshold = _SEVERITY_ORDER["INFO"]


def configure(log_level: str) -> None:
    """Set the minimum severity that reaches stdout."""
    global _threshold
    _threshold = _SEVERITY_ORDER.get(log_level.upper(), _SEVERITY_ORDER["INFO"])


def log(event: str, service: str, /, severity: str = "INFO", **fields: Any) -> None:
    """Emit one structured log line. Keys with a None value are dropped.

    `event` and `service` are positional-only so that callers can pass an
    `event=` payload field — several of the original log lines carry one,
    holding the vendor's event type — without colliding with them.
    """
    if _SEVERITY_ORDER.get(severity, 20) < _threshold:
        return
    line: dict[str, Any] = {
        "severity": severity,
        "service": service,
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    line.update({k: v for k, v in fields.items() if v is not None})
    print(json.dumps(line, default=str), file=sys.stdout, flush=True)
