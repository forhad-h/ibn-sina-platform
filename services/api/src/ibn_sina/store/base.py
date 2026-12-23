"""Storage interface. Two implementations: PgStore (production) and MemoryStore (tests, eval, demos)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from ibn_sina.models import BriefingRecord, Chunk, Document, ScheduleRecord

ANONYMOUS_USER = "00000000-0000-0000-0000-000000000000"


class EmbeddingMismatch(RuntimeError):
    """The configured embedder differs from the one the stored vectors were made with."""


@dataclass
class Hit:
    chunk: Chunk
    document_title: str
    score: float


@dataclass
class StoredMessage:
    id: str
    conversation_id: str
    role: str
    content: str
    citations: list[dict[str, Any]] | None
    model_id: str | None
    latency_ms: int | None
    created_at: str
    tool_calls: list[dict[str, Any]] | None = None


class Store(Protocol):
    def init(self, embedder_name: str, dimensions: int) -> None:
        """Create tables if needed; raise EmbeddingMismatch if vectors were made by another embedder."""

    def find_document(self, source: str, external_id: str) -> Document | None: ...

    def add_document(self, doc: Document, chunks: list[Chunk]) -> Document: ...

    def get_document(self, document_id: str) -> Document | None: ...

    def list_documents(self) -> list[Document]: ...

    def delete_document(self, document_id: str) -> bool: ...

    def get_chunk(self, chunk_id: str) -> tuple[Chunk, str] | None: ...

    def get_chunks(self, document_id: str) -> list[Chunk]: ...

    def vector_search(self, embedding: list[float], limit: int,
                      document_ids: list[str] | None = None) -> list[Hit]:
        """Nearest chunks by cosine similarity, optionally only from the given documents."""

    def lexical_search(self, query: str, limit: int, document_ids: list[str] | None = None) -> list[Hit]: ...

    def create_conversation(self, title: str, user_id: str = ANONYMOUS_USER) -> str: ...

    def conversation_exists(self, conversation_id: str) -> bool: ...

    def conversation_owner(self, conversation_id: str) -> str | None:
        """The owner's user id, or None when there is no such conversation."""
        ...

    def list_conversations(self, user_id: str | None, limit: int = 50) -> list[dict]:
        """Newest first: id, title, created_at, updated_at, messages. ``user_id`` None lists everyone's."""
        ...

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        citations: list[dict[str, Any]] | None = None,
        model_id: str | None = None,
        latency_ms: int | None = None,
        token_usage: dict[str, Any] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> str: ...

    def get_messages(self, conversation_id: str) -> list[StoredMessage]: ...

    def record_eval_run(
        self, suite_name: str, model_id: str, config: dict, total: int, metrics: dict
    ) -> str: ...

    def iter_chunks(self) -> list[Chunk]: ...

    def reset_embeddings(self, embedder_name: str, dimensions: int) -> None:
        """Change the vector column to a new embedder (all embeddings become NULL)."""

    def set_embeddings(self, pairs: list[tuple[str, list[float]]]) -> None: ...

    # Briefings (Phase 4) ---------------------------------------------------
    def add_briefing(self, record: BriefingRecord) -> BriefingRecord: ...

    def get_briefing(self, briefing_id: str) -> BriefingRecord | None: ...

    def list_briefings(self, limit: int = 100) -> list[BriefingRecord]: ...

    def find_briefing_by_sha256(self, sha256: str) -> BriefingRecord | None: ...

    def delete_briefing(self, briefing_id: str) -> bool: ...

    def add_schedule(self, record: ScheduleRecord) -> ScheduleRecord: ...

    def get_schedule(self, schedule_id: str) -> ScheduleRecord | None: ...

    def list_schedules(self) -> list[ScheduleRecord]: ...

    def update_schedule(self, schedule_id: str, *, enabled: bool | None = None,
                        next_run_at: datetime | None = None) -> ScheduleRecord | None: ...

    def delete_schedule(self, schedule_id: str) -> bool: ...

    def claim_due_schedules(self, now: datetime, next_run: Any) -> list[ScheduleRecord]:
        """Atomically take the enabled schedules due at ``now`` and move each one's ``next_run_at`` on to
        ``next_run(schedule, now)``, so that concurrent schedulers never run the same occurrence twice."""

    def record_schedule_run(self, schedule_id: str, ran_at: datetime, briefing_id: str | None,
                            error: str | None) -> None: ...

    def close(self) -> None: ...
