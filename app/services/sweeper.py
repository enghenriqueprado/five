"""The sweeper: what makes a missing webhook a resolved order.

Every SENT_TO_POS order past its deadline is resolved. With POS_STATUS_LOOKUP
on, Kitchry's status endpoint is called once before expiring one — that
single call is what separates "Kitchry never accepted" from "Kitchry accepted
and the webhook was lost". A lost webhook must not cost the customer their
food; a POS that never accepted must not cost them their money.

With the flag off, which is the contract as it stands, there is no status
endpoint to call and every unanswered order is simply expired and voided.

Idempotent by construction: once an order is terminal it is no longer
SENT_TO_POS, so a second sweep finds nothing to do.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.config import Config
from app.flows import Flow
from app.logging_setup import ORDER_SERVICE, SWEEP_RUN, log
from app.services.kitchry_client import KitchryClient, PosUnavailable
from app.state_machine import IllegalTransition
from app.store import Store


class Sweeper:
    def __init__(
        self, store: Store, flow: Flow, kitchry: KitchryClient, config: Config
    ) -> None:
        self.store = store
        self.flow = flow
        self.kitchry = kitchry
        self.config = config

    async def run(self) -> dict[str, Any]:
        swept_at = datetime.now(timezone.utc)
        candidates = await self.store.orders_past_deadline(swept_at)

        expired = 0
        accepted = 0
        rejected = 0
        details: list[dict[str, Any]] = []

        for order in candidates:
            pos_status, lookup_error = await self._lookup(order.display_id)
            try:
                if pos_status == "accepted":
                    await self.flow.on_pos_accepted(
                        order, occurred_at=None, vendor_ref=None, source="status_fallback"
                    )
                    accepted += 1
                    resolution = "ACCEPTED_VIA_STATUS_FALLBACK"
                elif pos_status == "rejected":
                    await self.flow.on_pos_rejected(
                        order,
                        reason="ITEM_UNAVAILABLE",
                        occurred_at=None,
                        source="status_fallback",
                    )
                    rejected += 1
                    resolution = "REJECTED_VIA_STATUS_FALLBACK"
                else:
                    await self.flow.on_deadline_expired(order)
                    expired += 1
                    resolution = "EXPIRED_NO_RESPONSE"
            except IllegalTransition:
                # Something resolved the order between the query and now.
                resolution = "SKIPPED_ALREADY_RESOLVED"

            details.append(
                {
                    "order_id": order.id,
                    "display_id": order.display_id,
                    "deadline_at": order.deadline_at,
                    "pos_status": pos_status,
                    "pos_status_error": lookup_error,
                    "resolution": resolution,
                }
            )

        log(
            SWEEP_RUN,
            ORDER_SERVICE,
            severity="WARNING" if expired else "INFO",
            candidates=len(candidates),
            expired=expired,
            accepted_via_status_fallback=accepted,
            rejected_via_status_fallback=rejected,
            status_lookup_enabled=self.config.use_pos_status_lookup,
        )
        return {
            "swept_at": swept_at,
            "candidates": len(candidates),
            "expired": expired,
            "accepted_via_status_fallback": accepted,
            "rejected_via_status_fallback": rejected,
            "status_lookup_enabled": self.config.use_pos_status_lookup,
            "details": details,
        }

    async def _lookup(self, display_id: str) -> tuple[str | None, str | None]:
        """Returns (status, error).

        Without POS_STATUS_LOOKUP there is nothing to ask, so every order is
        expired blind. An unreachable POS resolves the order the safe way —
        expire and void — rather than leaving money held.
        """
        if not self.config.use_pos_status_lookup:
            return None, "POS_STATUS_LOOKUP disabled"
        try:
            status = await self.kitchry.get_status(display_id)
        except PosUnavailable as exc:
            return None, str(exc)
        if status is None:
            return "unknown", None
        return str(status.get("status")), None
