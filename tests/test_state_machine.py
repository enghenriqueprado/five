"""Every legal and illegal transition, exhaustively, plus the two status
vocabularies the column has to carry."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.domain import TERMINAL_STATUSES, KioskOrder, OrderStatus, PaymentState
from app.state_machine import ALLOWED_TRANSITIONS, IllegalTransition, is_allowed, transition
from app.status_vocabulary import order_status_column, payment_state_column

LEGAL: set[tuple[OrderStatus, OrderStatus]] = {
    (OrderStatus.CREATED, OrderStatus.AUTHORISED),
    (OrderStatus.AUTHORISED, OrderStatus.SENT_TO_POS),
    (OrderStatus.SENT_TO_POS, OrderStatus.ACCEPTED),
    (OrderStatus.SENT_TO_POS, OrderStatus.REJECTED),
    (OrderStatus.SENT_TO_POS, OrderStatus.EXPIRED_NO_RESPONSE),
}

ALL_PAIRS = [(a, b) for a in OrderStatus for b in OrderStatus]
ILLEGAL = [pair for pair in ALL_PAIRS if pair not in LEGAL]


def make_order(status: OrderStatus) -> KioskOrder:
    return KioskOrder(
        id="7c1f-order",
        display_id="ORD-8852",
        channel_id="kiosk-cmdn-01",
        merchant_id="4f2a-camden",
        created_at=datetime.now(timezone.utc),
        accepted_at=None,
        status=status,
        total_minor=2460,
        idempotency_key="6f1c9a02-1",
    )


@pytest.mark.parametrize(("current", "target"), sorted(LEGAL))
def test_legal_transitions_are_applied(current: OrderStatus, target: OrderStatus) -> None:
    order = make_order(current)
    transition(order, target)
    assert order.status is target


@pytest.mark.parametrize(("current", "target"), ILLEGAL)
def test_illegal_transitions_raise_and_do_not_mutate(
    current: OrderStatus, target: OrderStatus
) -> None:
    order = make_order(current)
    with pytest.raises(IllegalTransition):
        transition(order, target)
    assert order.status is current


def test_illegal_transition_is_logged_with_both_states(capsys: pytest.CaptureFixture[str]) -> None:
    order = make_order(OrderStatus.ACCEPTED)
    with pytest.raises(IllegalTransition):
        transition(order, OrderStatus.REJECTED)
    line = capsys.readouterr().out
    assert '"ILLEGAL_TRANSITION"' in line
    assert '"service": "order-service"' in line
    assert '"from_status": "ACCEPTED"' in line
    assert '"to_status": "REJECTED"' in line
    assert '"severity": "ERROR"' in line


@pytest.mark.parametrize("status", sorted(TERMINAL_STATUSES))
def test_nothing_leaves_a_terminal_state(status: OrderStatus) -> None:
    assert ALLOWED_TRANSITIONS[status] == frozenset()
    for target in OrderStatus:
        assert not is_allowed(status, target)


def test_no_transition_skips_the_pos() -> None:
    """An order cannot reach a terminal state without going via the POS."""
    for terminal in TERMINAL_STATUSES:
        assert not is_allowed(OrderStatus.CREATED, terminal)
        assert not is_allowed(OrderStatus.AUTHORISED, terminal)


# --- the two vocabularies ----------------------------------------------


@pytest.mark.parametrize(
    ("status", "legacy_value"),
    [
        (OrderStatus.CREATED, "NEW"),
        (OrderStatus.AUTHORISED, "NEW"),
        (OrderStatus.SENT_TO_POS, "NEW"),
        (OrderStatus.ACCEPTED, "ACCEPTED"),
        (OrderStatus.REJECTED, "CANCELLED"),
        (OrderStatus.EXPIRED_NO_RESPONSE, "CANCELLED"),
    ],
)
def test_legacy_status_column_takes_only_three_values(
    status: OrderStatus, legacy_value: str
) -> None:
    assert order_status_column(status, legacy=True) == legacy_value
    assert order_status_column(status, legacy=False) == str(status)


def test_legacy_status_collapses_three_distinct_situations_into_new() -> None:
    """Nothing sent, card authorised, and waiting on the POS are all NEW.

    That collapse is the whole argument for the change.
    """
    collapsed = {
        order_status_column(s, legacy=True)
        for s in (OrderStatus.CREATED, OrderStatus.AUTHORISED, OrderStatus.SENT_TO_POS)
    }
    assert collapsed == {"NEW"}


@pytest.mark.parametrize(
    ("state", "legacy_value"),
    [
        (PaymentState.AUTHORISED, "CREATED"),
        (PaymentState.CAPTURED, "SUCCEEDED"),
        (PaymentState.REFUNDED, "SUCCEEDED"),
        (PaymentState.VOIDED, "FAILED"),
    ],
)
def test_legacy_payment_state_column(state: PaymentState, legacy_value: str) -> None:
    assert payment_state_column(state, legacy=True) == legacy_value
    assert payment_state_column(state, legacy=False) == str(state)
