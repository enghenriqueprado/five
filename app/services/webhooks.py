"""Inbound webhook processing.

The order of the steps is the point of the exercise, so the code is written
in that order and nothing is allowed to short-circuit it:

1. Log at ingress and write the webhook_ingress row, before signature
   validation and before order matching. Raw external_id, event type, source
   IP, timestamp. Never the signature and never the full body.
2. Validate the HMAC. Log POS_WEBHOOK_RECEIVED with the result either way.
   Invalid -> 401, and the ingress row survives with signature_result=invalid.
3. Deduplicate on event_id — only if WEBHOOK_EVENT_ID is on. The contract as
   it stands has no event id, so there is nothing to deduplicate on and a
   replayed order.rejected refunds twice.
4. Match to an order by external_id. As the contract stands this happens
   inside a fixed 30 minute window measured from created_at, and anything
   outside it is discarded with POS_WEBHOOK_UNMATCHED — that is how a
   legitimate acceptance at 34 minutes was thrown away. MATCH_WITHOUT_WINDOW
   drops the window and matches any order.
5. Apply the transition, or record that the order was already terminal and
   nothing changed. That is the late-acceptance case and it is handled
   explicitly.

Any request with a valid signature gets a 200, even when nothing changed, so
the sender does not retry pointlessly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import Config
from app.domain import (
    KioskOrder,
    MatchResult,
    PosEventType,
    SignatureResult,
    WebhookIngress,
)
from app.flows import Flow
from app.identifiers import new_uuid
from app.logging_setup import (
    LATE_POS_ACCEPT,
    ORDER_SERVICE,
    POS_GATEWAY,
    POS_WEBHOOK_HANDLED,
    POS_WEBHOOK_RECEIVED,
    POS_WEBHOOK_UNMATCHED,
    VENDOR,
    WEBHOOK_DEDUPED,
    WEBHOOK_INGRESS,
    log,
)
from app.services.signatures import verify
from app.state_machine import IllegalTransition
from app.store import Store

EVENT_ACCEPTED = "order.accepted"
EVENT_REJECTED = "order.rejected"

# Contract v2.4: a fixed 30 minute active window, not configurable per
# merchant. Hardcoded rather than made an env var precisely because that is
# what the contract says, and the fix is to remove it, not to tune it.
MATCH_WINDOW_SECONDS = 30 * 60


@dataclass
class WebhookResult:
    http_status: int
    outcome: str
    ingress_id: str
    order_id: str | None = None

    def body(self) -> dict[str, Any]:
        return {
            "received": True,
            "outcome": self.outcome,
            "ingress_id": self.ingress_id,
            "order_id": self.order_id,
        }


def _parse_occurred_at(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


class WebhookProcessor:
    def __init__(self, store: Store, flow: Flow, config: Config) -> None:
        self.store = store
        self.flow = flow
        self.config = config
        self.secret = config.kitchry_webhook_secret

    async def process(
        self, raw_body: bytes, signature_header: str | None, source_ip: str
    ) -> WebhookResult:
        # --- 1. ingress, before anything else --------------------------
        payload = self._safe_parse(raw_body)
        external_id = payload.get("external_id") if isinstance(payload, dict) else None
        event_name = payload.get("event") if isinstance(payload, dict) else None
        vendor_ref = payload.get("vendor_ref") if isinstance(payload, dict) else None

        ingress = WebhookIngress(
            id=new_uuid(),
            received_at=datetime.now(timezone.utc),
            raw_external_id=str(external_id) if external_id is not None else None,
            event_type=str(event_name) if event_name is not None else None,
            signature_result=SignatureResult.PENDING,
            match_result=MatchResult.PENDING,
            source_ip=source_ip,
        )
        await self.store.save_webhook_ingress(ingress)
        log(
            WEBHOOK_INGRESS,
            POS_GATEWAY,
            display_id=ingress.raw_external_id,
            event_type=ingress.event_type,
            source_ip=source_ip,
            body_bytes=len(raw_body),
            received_at=ingress.received_at,
        )

        # --- 2. signature ----------------------------------------------
        valid = verify(raw_body, self.secret, signature_header)
        ingress.signature_result = SignatureResult.VALID if valid else SignatureResult.INVALID
        log(
            POS_WEBHOOK_RECEIVED,
            POS_GATEWAY,
            severity="INFO" if valid else "WARNING",
            display_id=ingress.raw_external_id,
            vendor=VENDOR,
            event_type=ingress.event_type,
            vendor_ref=vendor_ref,
            sig=str(ingress.signature_result),
        )
        if not valid:
            return await self._finish(ingress, 401, "INVALID_SIGNATURE", MatchResult.UNMATCHED)

        if not isinstance(payload, dict) or not event_name:
            # The signature is good, so the sender is genuine and retrying
            # will not help it. Record and accept.
            return await self._finish(
                ingress, 200, "MALFORMED_PAYLOAD", MatchResult.UNMATCHED
            )

        # --- 3. deduplicate, if there is anything to deduplicate on -----
        event_id = payload.get("event_id")
        if self.config.use_webhook_event_id:
            if not event_id:
                return await self._finish(
                    ingress, 200, "MISSING_EVENT_ID", MatchResult.UNMATCHED
                )
            if not await self.store.claim_event_id(str(event_id)):
                log(
                    WEBHOOK_DEDUPED,
                    POS_GATEWAY,
                    display_id=ingress.raw_external_id,
                    event_type=event_name,
                    event_id=event_id,
                )
                return await self._finish(
                    ingress, 200, "DUPLICATE_EVENT", MatchResult.DUPLICATE
                )

        # --- 4. match ---------------------------------------------------
        order = (
            await self.store.get_order_by_display_id(str(external_id)) if external_id else None
        )
        if order is not None and not self._within_match_window(order):
            log(
                POS_WEBHOOK_UNMATCHED,
                POS_GATEWAY,
                severity="WARNING",
                display_id=ingress.raw_external_id,
                event_type=event_name,
                note=f"outside the {MATCH_WINDOW_SECONDS // 60}m active window",
                action="discarded",
            )
            await self._record_inbound(order.display_id, event_name, payload, "discarded")
            return await self._finish(
                ingress, 200, "OUTSIDE_MATCH_WINDOW", MatchResult.UNMATCHED
            )

        if order is None:
            log(
                POS_WEBHOOK_UNMATCHED,
                POS_GATEWAY,
                severity="WARNING",
                display_id=ingress.raw_external_id,
                event_type=event_name,
                note="no order with that external_id",
                action="discarded",
            )
            if external_id:
                await self._record_inbound(str(external_id), event_name, payload, "discarded")
            return await self._finish(ingress, 200, "UNMATCHED", MatchResult.UNMATCHED)

        # --- 5. apply ---------------------------------------------------
        outcome, action, match_result = await self._apply(order, event_name, payload)
        await self._record_inbound(order.display_id, event_name, payload, action)
        log(
            POS_WEBHOOK_HANDLED,
            POS_GATEWAY,
            display_id=order.display_id,
            event_type=event_name,
            action=action,
            note=outcome,
        )
        return await self._finish(ingress, 200, outcome, match_result, order_id=order.id)

    # --- steps ----------------------------------------------------------

    def _within_match_window(self, order: KioskOrder) -> bool:
        """The 30 minute window, measured from created_at.

        created_at is the only timestamp the original schema had, which is
        itself part of the problem: it is when the row was written, not when
        the POS received the order.
        """
        if self.config.match_ignoring_window:
            return True
        # TEST_DELAY_SCALE shrinks the window alongside the fake POS's delays,
        # so a demo can cross it without waiting half an hour. It is 1.0 in
        # production, where the window is exactly 30 minutes. A scale of 0
        # means "no waiting at all", which would make every webhook late, so
        # it leaves the window at its real size.
        scale = self.config.test_delay_scale or 1.0
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=MATCH_WINDOW_SECONDS * scale)
        return order.created_at >= cutoff

    async def _apply(
        self, order: KioskOrder, event_name: str, payload: dict[str, Any]
    ) -> tuple[str, str, MatchResult]:
        occurred_at = _parse_occurred_at(payload.get("occurred_at"))

        if order.is_terminal and not self.flow.legacy:
            # Nothing leaves a terminal state. An acceptance arriving here is
            # the deadline being too short, and it is worth waking someone up
            # for, so it is a WARNING rather than a shrug.
            if event_name == EVENT_ACCEPTED:
                log(
                    LATE_POS_ACCEPT,
                    ORDER_SERVICE,
                    severity="WARNING",
                    display_id=order.display_id,
                    status=self.flow.status_column(order),
                    resolution_reason=order.resolution_reason,
                    vendor_ref=order.vendor_ref,
                    elapsed_from_send_ms=self.flow.elapsed_from_send_ms(order, occurred_at),
                )
                return "LATE_ACCEPT_NO_CHANGE", "no_change", MatchResult.TERMINAL_NO_CHANGE
            return "ALREADY_TERMINAL_NO_CHANGE", "no_change", MatchResult.TERMINAL_NO_CHANGE

        try:
            if event_name == EVENT_ACCEPTED:
                action = await self.flow.on_pos_accepted(
                    order,
                    occurred_at=occurred_at,
                    vendor_ref=payload.get("vendor_ref"),
                    source="webhook",
                )
                return "ACCEPTED", action, MatchResult.MATCHED
            if event_name == EVENT_REJECTED:
                action = await self.flow.on_pos_rejected(
                    order,
                    reason=payload.get("reason"),
                    occurred_at=occurred_at,
                    source="webhook",
                )
                return "REJECTED", action, MatchResult.MATCHED
        except IllegalTransition:
            # Already logged as ILLEGAL_TRANSITION with both states.
            return "ILLEGAL_TRANSITION", "rejected", MatchResult.MATCHED

        return "IGNORED_UNKNOWN_EVENT", "ignored", MatchResult.MATCHED

    async def _record_inbound(
        self, display_id: str, event_name: str, payload: dict[str, Any], action: str
    ) -> None:
        event_type = (
            PosEventType(event_name)
            if event_name in {e.value for e in PosEventType}
            else event_name
        )
        await self.flow.record_pos_event(
            display_id,
            event_type,
            {
                "vendor_ref": payload.get("vendor_ref"),
                "reason": payload.get("reason"),
                "event_id": payload.get("event_id"),
                "action": action,
            },
        )

    async def _finish(
        self,
        ingress: WebhookIngress,
        status: int,
        outcome: str,
        match_result: MatchResult,
        order_id: str | None = None,
    ) -> WebhookResult:
        ingress.match_result = match_result
        await self.store.save_webhook_ingress(ingress)
        return WebhookResult(
            http_status=status, outcome=outcome, ingress_id=ingress.id, order_id=order_id
        )

    @staticmethod
    def _safe_parse(raw_body: bytes) -> Any:
        try:
            return json.loads(raw_body)
        except (ValueError, UnicodeDecodeError):
            return None
