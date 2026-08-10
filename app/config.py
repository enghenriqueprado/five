"""Configuration. Environment variables only, with sane defaults.

Every variable here is documented in the README. Nothing is read from env
outside this module, so the full surface of configuration is one file.

The four proposal flags default to false. The service therefore starts in the
world as it is today — contract v2.4, with all four of its weaknesses intact —
and each fix can be switched on one at a time and shown to change one specific
behaviour.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# Sentinel for KITCHRY_BASE_URL meaning "call the bundled fake in-process".
IN_PROCESS_KITCHRY = "self"


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw


@dataclass(frozen=True)
class Config:
    """Immutable runtime configuration."""

    store: str = "memory"
    bigquery_enabled: bool = False
    bigquery_dataset: str = "five"
    gcp_project: str = ""
    legacy_flow: bool = False
    accept_deadline_seconds: int = 120
    kitchry_webhook_secret: str = "dev-webhook-secret"
    kitchry_base_url: str = IN_PROCESS_KITCHRY
    internal_secret: str = "dev-internal-secret"
    test_delay_scale: float = 1.0
    log_level: str = "INFO"
    port: int = 8080

    # --- the four proposed changes, each behind its own flag -----------
    # All default false: that is contract v2.4 as it stands today.
    pos_idempotency_key: bool = False
    webhook_event_id: bool = False
    match_without_window: bool = False
    pos_status_lookup: bool = False

    @property
    def kitchry_is_in_process(self) -> bool:
        return self.kitchry_base_url == IN_PROCESS_KITCHRY

    # LEGACY_FLOW means "the contract exactly as it is", so it forces every
    # proposed change off no matter what the environment says. Without this a
    # half-fixed legacy run would demonstrate nothing.

    @property
    def send_pos_idempotency_key(self) -> bool:
        return self.pos_idempotency_key and not self.legacy_flow

    @property
    def use_webhook_event_id(self) -> bool:
        return self.webhook_event_id and not self.legacy_flow

    @property
    def match_ignoring_window(self) -> bool:
        return self.match_without_window and not self.legacy_flow

    @property
    def use_pos_status_lookup(self) -> bool:
        return self.pos_status_lookup and not self.legacy_flow

    def flags(self) -> dict[str, bool]:
        """What /healthz reports, and what the Postman guards check."""
        return {
            "LEGACY_FLOW": self.legacy_flow,
            "POS_IDEMPOTENCY_KEY": self.send_pos_idempotency_key,
            "WEBHOOK_EVENT_ID": self.use_webhook_event_id,
            "MATCH_WITHOUT_WINDOW": self.match_ignoring_window,
            "POS_STATUS_LOOKUP": self.use_pos_status_lookup,
        }

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            store=_str("STORE", "memory").lower(),
            bigquery_enabled=_bool("BIGQUERY_ENABLED", False),
            bigquery_dataset=_str("BIGQUERY_DATASET", "five"),
            gcp_project=_str("GCP_PROJECT", ""),
            legacy_flow=_bool("LEGACY_FLOW", False),
            accept_deadline_seconds=_int("ACCEPT_DEADLINE_SECONDS", 120),
            kitchry_webhook_secret=_str("KITCHRY_WEBHOOK_SECRET", "dev-webhook-secret"),
            kitchry_base_url=_str("KITCHRY_BASE_URL", IN_PROCESS_KITCHRY).rstrip("/"),
            internal_secret=_str("INTERNAL_SECRET", "dev-internal-secret"),
            test_delay_scale=_float("TEST_DELAY_SCALE", 1.0),
            log_level=_str("LOG_LEVEL", "INFO").upper(),
            port=_int("PORT", 8080),
            pos_idempotency_key=_bool("POS_IDEMPOTENCY_KEY", False),
            webhook_event_id=_bool("WEBHOOK_EVENT_ID", False),
            match_without_window=_bool("MATCH_WITHOUT_WINDOW", False),
            pos_status_lookup=_bool("POS_STATUS_LOOKUP", False),
        )
