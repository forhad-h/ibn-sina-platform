"""Core data types shared across ingestion, storage, retrieval and generation."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


def new_id() -> str:
    return str(uuid.uuid4())


@dataclass
class Document:
    id: str
    source: str
    external_id: str
    title: str
    mime_type: str
    content_hash: str
    body: str
    url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    classification: str = "UNCLASS"
    ingested_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    chunk_count: int = 0


@dataclass
class Chunk:
    id: str
    document_id: str
    chunk_index: int
    content: str
    token_count: int
    metadata: dict[str, Any] = field(default_factory=dict)  # page, start/end offsets
    embedding: list[float] | None = None


@dataclass
class ScoredChunk:
    chunk: Chunk
    document_title: str
    score: float  # final score used for ordering
    scores: dict[str, float] = field(default_factory=dict)  # per-retriever ranks/scores


@dataclass
class Citation:
    marker: int  # the [n] number used in the answer text
    chunk_id: str
    document_id: str
    document_title: str
    chunk_index: int
    page: int | None
    snippet: str
    score: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "marker": self.marker,
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "document_title": self.document_title,
            "chunk_index": self.chunk_index,
            "page": self.page,
            "snippet": self.snippet,
            "score": round(self.score, 6),
        }


@dataclass
class ChatTurn:
    role: str  # "user" | "assistant"
    content: str


@dataclass
class Answer:
    text: str
    citations: list[Citation]
    passages: list[ScoredChunk]
    model_id: str
    grounded: bool
    latency_ms: int = 0
    token_usage: dict[str, Any] = field(default_factory=dict)
    conversation_id: str | None = None
    message_id: str | None = None
