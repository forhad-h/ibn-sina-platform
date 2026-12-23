from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from ibn_sina.models import Answer, Chunk, Document


class DocumentOut(BaseModel):
    id: str
    title: str
    source: str
    mime_type: str
    classification: str
    chunk_count: int
    ingested_at: datetime
    metadata: dict[str, Any] = {}

    @classmethod
    def of(cls, d: Document) -> DocumentOut:
        return cls(id=d.id, title=d.title, source=d.source, mime_type=d.mime_type,
                   classification=d.classification, chunk_count=d.chunk_count, ingested_at=d.ingested_at,
                   metadata=d.metadata)


class UploadResult(BaseModel):
    filename: str
    created: bool
    document: DocumentOut | None = None
    error: str | None = None


class ChunkOut(BaseModel):
    id: str
    document_id: str
    document_title: str
    chunk_index: int
    content: str
    token_count: int
    page: int | None = None
    section: str | None = None
    start: int | None = None
    end: int | None = None

    @classmethod
    def of(cls, c: Chunk, title: str) -> ChunkOut:
        m = c.metadata
        return cls(id=c.id, document_id=c.document_id, document_title=title, chunk_index=c.chunk_index,
                   content=c.content, token_count=c.token_count, page=m.get("page"), section=m.get("section"),
                   start=m.get("start"), end=m.get("end"))


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)


class CitationOut(BaseModel):
    marker: int
    chunk_id: str
    document_id: str
    document_title: str
    chunk_index: int
    page: int | None
    snippet: str
    score: float


class PassageOut(BaseModel):
    marker: int
    chunk_id: str
    document_id: str
    document_title: str
    page: int | None
    score: float
    scores: dict[str, float]
    content: str


class ChatResponse(BaseModel):
    conversation_id: str | None
    message_id: str | None
    answer: str
    grounded: bool
    citations: list[CitationOut]
    passages: list[PassageOut]
    model_id: str
    latency_ms: int
    token_usage: dict[str, Any] = {}
    safety: dict[str, Any] | None = None

    @classmethod
    def of(cls, a: Answer) -> ChatResponse:
        return cls(
            conversation_id=a.conversation_id, message_id=a.message_id, answer=a.text, grounded=a.grounded,
            citations=[CitationOut(**c.as_dict()) for c in a.citations],
            passages=[
                PassageOut(marker=i, chunk_id=p.chunk.id, document_id=p.chunk.document_id,
                           document_title=p.document_title, page=p.chunk.metadata.get("page"),
                           score=round(p.score, 6), scores=p.scores, content=p.chunk.content)
                for i, p in enumerate(a.passages, start=1)
            ],
            model_id=a.model_id, latency_ms=a.latency_ms, token_usage=a.token_usage or {}, safety=a.safety,
        )


class MessageOut(BaseModel):
    id: str
    role: str
    content: str
    citations: list[dict[str, Any]] | None
    model_id: str | None
    latency_ms: int | None
    created_at: str
    tool_calls: list[dict[str, Any]] | None = None
