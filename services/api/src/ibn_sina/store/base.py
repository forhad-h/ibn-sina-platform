"""Storage interface. Two implementations: PgStore (production) and MemoryStore (tests, eval, demos)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ibn_sina.models import Chunk, Document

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

    def vector_search(self, embedding: list[float], limit: int) -> list[Hit]: ...

    def lexical_search(self, query: str, limit: int) -> list[Hit]: ...

    def create_conversation(self, title: str, user_id: str = ANONYMOUS_USER) -> str: ...

    def conversation_exists(self, conversation_id: str) -> bool: ...

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        citations: list[dict[str, Any]] | None = None,
        model_id: str | None = None,
        latency_ms: int | None = None,
        token_usage: dict[str, Any] | None = None,
    ) -> str: ...

    def get_messages(self, conversation_id: str) -> list[StoredMessage]: ...

    def record_eval_run(
        self, suite_name: str, model_id: str, config: dict, total: int, metrics: dict
    ) -> str: ...

    def iter_chunks(self) -> list[Chunk]: ...

    def reset_embeddings(self, embedder_name: str, dimensions: int) -> None:
        """Change the vector column to a new embedder (all embeddings become NULL)."""

    def set_embeddings(self, pairs: list[tuple[str, list[float]]]) -> None: ...

    def close(self) -> None: ...
