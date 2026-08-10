"""BigQuery analytics mirror.

Firestore holds current state and is overwritten in place. BigQuery is
append-only and holds history: every state change writes a new row with the
same id plus a `recorded_at`, and current state is the latest row per id.

That difference is deliberate. The incident behind this case could not be
reconstructed precisely, because nothing anywhere recorded *when* things
changed — only what they had ended up as.

Rules for the mirror itself:

* it happens after the Firestore write;
* it never blocks the request path (the insert runs on a background task);
* on Cloud Run that background task only gets to run if the service is
  deployed with CPU always allocated (`--no-cpu-throttling`); with the
  default, CPU is cut the moment the response is sent and the insert is
  silently descheduled;
* any error is caught and logged, and the request carries on;
* if BIGQUERY_ENABLED is false nothing is imported and nothing is called.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import is_dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from app.config import Config
from app.logging_setup import ORDER_SERVICE, log


def flatten_row(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten a record into BigQuery-friendly scalars.

    Timestamps become RFC 3339 strings (loaded as TIMESTAMP), enums become
    their string value, and anything structured becomes a JSON string — which
    in practice is only `pos_event.payload`, the one JSON column the original
    schema has. Money is already INT64 minor units everywhere.
    """
    out: dict[str, Any] = {}
    for key, value in row.items():
        if value is None:
            out[key] = None
        elif isinstance(value, datetime):
            out[key] = value.isoformat().replace("+00:00", "Z")
        elif isinstance(value, Enum):
            out[key] = str(value)
        elif isinstance(value, (list, dict)) or is_dataclass(value):
            out[key] = json.dumps(value, default=str)
        else:
            out[key] = value
    return out


class BigQueryMirror:
    """No-op unless BIGQUERY_ENABLED is true."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.enabled = config.bigquery_enabled
        self._client: Any | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def _lazy_client(self) -> Any:
        if self._client is None:
            from google.cloud import bigquery  # imported only when enabled

            self._client = bigquery.Client(project=self.config.gcp_project or None)
        return self._client

    def write(self, table: str, row: dict[str, Any]) -> None:
        """Append one row. Returns immediately; failures only reach the log."""
        if not self.enabled:
            return
        payload = flatten_row(row)
        payload["recorded_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._insert(table, payload)
            return
        task = loop.create_task(asyncio.to_thread(self._insert, table, payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _insert(self, table: str, payload: dict[str, Any]) -> None:
        try:
            client = self._lazy_client()
            table_id = f"{self.config.gcp_project}.{self.config.bigquery_dataset}.{table}"
            errors = client.insert_rows_json(table_id, [payload])
            if errors:
                log(
                    "BIGQUERY_MIRROR_FAILED",
                    ORDER_SERVICE,
                    severity="ERROR",
                    table=table,
                    errors=str(errors),
                )
        except Exception as exc:  # never propagate into the request path
            log(
                "BIGQUERY_MIRROR_FAILED",
                ORDER_SERVICE,
                severity="ERROR",
                table=table,
                error=str(exc),
            )
