"""Identifier formats, matched to the case materials.

    display_id     ORD-8842
    vendor_ref     ktc_q_ + 6 hex characters
    processor_ref  ch_ + 16 alphanumerics, e.g. ch_3RkP2mQ81xLbF9k2
    event_id       evt_ + 26 Crockford-ish characters (only exists once
                   WEBHOOK_EVENT_ID is on; the contract has no event id today)
"""

from __future__ import annotations

import secrets
import uuid

_HEX = "0123456789abcdef"
_ALNUM = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ULID = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_uuid() -> str:
    return str(uuid.uuid4())


def display_id(number: int) -> str:
    return f"ORD-{number}"


def vendor_ref() -> str:
    return "ktc_q_" + "".join(secrets.choice(_HEX) for _ in range(6))


def processor_ref() -> str:
    return "ch_" + "".join(secrets.choice(_ALNUM) for _ in range(16))


def event_id() -> str:
    return "evt_" + "".join(secrets.choice(_ULID) for _ in range(26))


def collection_number(number: int) -> str:
    """Two digits, wrapping. What the kiosk screens can show."""
    return f"{number % 100:02d}"
