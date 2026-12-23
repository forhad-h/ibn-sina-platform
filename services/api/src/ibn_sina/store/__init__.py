from __future__ import annotations

from ibn_sina.config import Settings
from ibn_sina.store.base import EmbeddingMismatch, Hit, Store, StoredMessage
from ibn_sina.store.memory import MemoryStore


def build_store(settings: Settings) -> Store:
    if settings.store == "memory":
        return MemoryStore()
    from ibn_sina.store.postgres import PgStore

    return PgStore(settings.database_url, max_size=settings.db_pool_size)


__all__ = ["EmbeddingMismatch", "Hit", "MemoryStore", "Store", "StoredMessage", "build_store"]
