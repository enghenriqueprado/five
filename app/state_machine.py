"""The order state machine, with an explicit guard.

    CREATED     -> AUTHORISED
    AUTHORISED  -> SENT_TO_POS
    SENT_TO_POS -> ACCEPTED | REJECTED | EXPIRED_NO_RESPONSE

Nothing leaves a terminal state. An illegal transition raises and is logged;
it is never silently ignored, because in the original defect the interesting
information was exactly the thing nobody recorded.

The guard runs in both flows. Legacy writes NEW | ACCEPTED | CANCELLED to the
status column, but it moves through the same states underneath — that is what
makes the two runs comparable.
"""

from __future__ import annotations

from app.domain import TERMINAL_STATUSES, KioskOrder, OrderStatus
from app.logging_setup import ILLEGAL_TRANSITION, ORDER_SERVICE, log

ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.CREATED: frozenset({OrderStatus.AUTHORISED}),
    OrderStatus.AUTHORISED: frozenset({OrderStatus.SENT_TO_POS}),
    OrderStatus.SENT_TO_POS: frozenset(
        {
            OrderStatus.ACCEPTED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED_NO_RESPONSE,
        }
    ),
    OrderStatus.ACCEPTED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
    OrderStatus.EXPIRED_NO_RESPONSE: frozenset(),
}


class IllegalTransition(Exception):
    def __init__(self, order_id: str, current: OrderStatus, target: OrderStatus) -> None:
        super().__init__(f"illegal transition {current} -> {target} for order {order_id}")
        self.order_id = order_id
        self.current = current
        self.target = target


def is_allowed(current: OrderStatus, target: OrderStatus) -> bool:
    return target in ALLOWED_TRANSITIONS[current]


def transition(order: KioskOrder, target: OrderStatus, *, reason: str | None = None) -> None:
    """Move `order` to `target` in place, or raise IllegalTransition.

    The caller is responsible for persisting the order afterwards.
    """
    if not is_allowed(order.status, target):
        log(
            ILLEGAL_TRANSITION,
            ORDER_SERVICE,
            severity="ERROR",
            order_id=order.id,
            display_id=order.display_id,
            from_status=str(order.status),
            to_status=str(target),
            already_terminal=order.status in TERMINAL_STATUSES,
            reason=reason,
        )
        raise IllegalTransition(order.id, order.status, target)
    order.status = target
