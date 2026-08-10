"""Records and enums, shaped to the schema in the case materials.

The four original tables keep their original names and their original
columns, including the awkward ones: `payment.order_ref` and
`pos_event.order_display_id` both hold a display_id as text with no foreign
key, and neither `kiosk_order` nor `payment` has a currency column at all
even though the log lines carry one. Those are weaknesses of the original
design and reproducing them keeps this honest against the case.

Columns the fix needs are added, and marked as additions rather than mixed in
silently. `sent_to_pos_at` is the important one: `created_at` is when the row
was written, not when the POS received the order, and the gap between the two
is why acceptance latency cannot be measured today.

Two status vocabularies live side by side on purpose — see status_vocabulary.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

# Neither original table has a currency column. Every price in the catalogue
# is GBP, so the service carries it as a constant and puts it in the log lines
# that the original log puts it in.
CURRENCY = "GBP"

PROCESSOR = "cardproc"


class OrderStatus(StrEnum):
    """The corrected vocabulary: the state machine's own states."""

    CREATED = "CREATED"
    AUTHORISED = "AUTHORISED"
    SENT_TO_POS = "SENT_TO_POS"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED_NO_RESPONSE = "EXPIRED_NO_RESPONSE"


TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.ACCEPTED, OrderStatus.REJECTED, OrderStatus.EXPIRED_NO_RESPONSE}
)


class PaymentState(StrEnum):
    """The corrected vocabulary for `payment.state`."""

    AUTHORISED = "AUTHORISED"
    CAPTURED = "CAPTURED"
    VOIDED = "VOIDED"
    REFUNDED = "REFUNDED"


class PosEventType(StrEnum):
    """`pos_event.event_type`, exactly the three values in the original."""

    QUEUED = "order.queued"
    ACCEPTED = "order.accepted"
    REJECTED = "order.rejected"


class SignatureResult(StrEnum):
    VALID = "valid"
    INVALID = "invalid"
    # Addition: the ingress row is written before validation is attempted, so
    # there is a moment where the result genuinely is not known yet.
    PENDING = "pending"


class MatchResult(StrEnum):
    MATCHED = "matched"
    UNMATCHED = "unmatched"
    TERMINAL_NO_CHANGE = "terminal_no_change"
    DUPLICATE = "duplicate"
    # Addition, for the same reason as SignatureResult.PENDING.
    PENDING = "pending"


@dataclass
class OrderLine:
    """In flight only.

    The original schema stores no line items — `kiosk_order` has `total_minor`
    and nothing else — so these are priced, sent to the POS and then dropped.
    """

    sku: str
    name: str
    qty: int
    unit_price_minor: int
    line_total_minor: int


@dataclass
class KioskOrder:
    """`kiosk_order`."""

    # --- original columns ---------------------------------------------
    id: str
    display_id: str
    channel_id: str  # the device id, e.g. kiosk-cmdn-01
    merchant_id: str
    created_at: datetime
    accepted_at: datetime | None
    status: OrderStatus
    total_minor: int
    # --- additions for the fix ----------------------------------------
    idempotency_key: str = ""
    sent_to_pos_at: datetime | None = None
    deadline_at: datetime | None = None
    resolved_at: datetime | None = None
    resolution_reason: str | None = None
    vendor_ref: str | None = None
    collection_number: str | None = None
    # --- not persisted ------------------------------------------------
    lines: list[OrderLine] = field(default_factory=list)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def to_record(self, legacy: bool) -> dict[str, Any]:
        """The row as the schema has it, in column order."""
        from app.status_vocabulary import order_status_column

        return {
            "id": self.id,
            "display_id": self.display_id,
            "channel_id": self.channel_id,
            "merchant_id": self.merchant_id,
            "created_at": self.created_at,
            "accepted_at": self.accepted_at,
            "status": order_status_column(self.status, legacy),
            "total_minor": self.total_minor,
            "idempotency_key": self.idempotency_key,
            "sent_to_pos_at": self.sent_to_pos_at,
            "deadline_at": self.deadline_at,
            "resolved_at": self.resolved_at,
            "resolution_reason": self.resolution_reason,
            "vendor_ref": self.vendor_ref,
            "collection_number": self.collection_number,
        }


@dataclass
class Payment:
    """`payment`.

    `order_ref` holds the display_id as text, with no foreign key to
    `kiosk_order.id`. That is how the original has it.
    """

    # --- original columns ---------------------------------------------
    id: str
    created_at: datetime
    state: PaymentState
    amount_minor: int
    processor: str
    processor_ref: str | None
    order_ref: str
    # --- additions for the fix ----------------------------------------
    order_id: str = ""  # the uuid the original never stored
    authorised_at: datetime | None = None
    captured_at: datetime | None = None
    voided_at: datetime | None = None

    def to_record(self, legacy: bool) -> dict[str, Any]:
        from app.status_vocabulary import payment_state_column

        return {
            "id": self.id,
            "created_at": self.created_at,
            "state": payment_state_column(self.state, legacy),
            "amount_minor": self.amount_minor,
            "processor": self.processor,
            "processor_ref": self.processor_ref,
            "order_ref": self.order_ref,
            "order_id": self.order_id,
            "authorised_at": self.authorised_at,
            "captured_at": self.captured_at,
            "voided_at": self.voided_at,
        }


@dataclass
class Refund:
    """`refund`. Refunds are rows here, not a state on the payment.

    Two rows for one payment is the duplicate-refund exposure, made visible.
    """

    id: str
    payment_id: str
    amount_minor: int
    reason: str | None
    created_at: datetime

    def to_record(self, legacy: bool = False) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PosEvent:
    """`pos_event`. Append-only, in both directions.

    `id` stands in for the original bigserial. `payload` stays a JSON blob so
    the shape is recognisable against the original rows.
    """

    id: int
    order_display_id: str
    event_type: PosEventType | str
    received_at: datetime
    payload: dict[str, Any]

    def to_record(self, legacy: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "order_display_id": self.order_display_id,
            "event_type": str(self.event_type),
            "received_at": self.received_at,
            "payload": self.payload,
        }


@dataclass
class WebhookIngress:
    """`webhook_ingress`. New table: this logging does not exist today.

    Written the moment a webhook arrives, before the signature is checked and
    before any matching is attempted, then updated as the pipeline
    progresses. A request rejected with 401 still leaves its row behind.
    """

    id: str
    received_at: datetime
    raw_external_id: str | None
    event_type: str | None
    signature_result: SignatureResult
    match_result: MatchResult
    source_ip: str | None

    def to_record(self, legacy: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "received_at": self.received_at,
            "raw_external_id": self.raw_external_id,
            "event_type": self.event_type,
            "signature_result": str(self.signature_result),
            "match_result": str(self.match_result),
            "source_ip": self.source_ip,
        }
