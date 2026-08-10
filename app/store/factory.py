from __future__ import annotations

from app.config import Config
from app.store.base import Store
from app.store.bigquery_mirror import BigQueryMirror
from app.store.memory import MemoryStore


def build_store(config: Config) -> Store:
    mirror = BigQueryMirror(config)
    if config.store == "firestore":
        from app.store.firestore import FirestoreStore

        return FirestoreStore(mirror, config.gcp_project, config.legacy_flow)
    if config.store == "memory":
        return MemoryStore(mirror, config.legacy_flow)
    raise ValueError(f"unsupported STORE: {config.store!r} (expected 'memory' or 'firestore')")
