"""Document ingestion: extract text, chunk it, embed the chunks, store everything."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from ibn_sina.briefing import classification as cls
from ibn_sina.embeddings import Embedder
from ibn_sina.ingest.chunker import chunk_pages
from ibn_sina.ingest.extract import UnsupportedFileType, extract
from ibn_sina.models import Chunk, Document, new_id
from ibn_sina.store.base import Store

__all__ = ["IngestResult", "Ingestor", "UnsupportedFileType"]


@dataclass
class IngestResult:
    document: Document
    created: bool  # False when an identical file was already ingested


class Ingestor:
    def __init__(self, store: Store, embedder: Embedder, chunk_tokens: int = 220, overlap_tokens: int = 40):
        self.store, self.embedder = store, embedder
        self.chunk_tokens, self.overlap_tokens = chunk_tokens, overlap_tokens
        # Called with each newly stored document's ID (entity extraction hooks in here).
        self.listeners: list[Callable[[str], None]] = []

    def ingest_bytes(self, filename: str, data: bytes, mime_type: str | None = None,
                     source: str = "user-upload", title: str | None = None,
                     classification: str = "UNCLASSIFIED") -> IngestResult:
        content_hash = hashlib.sha256(data).hexdigest()
        existing = self.store.find_document(source, content_hash)
        if existing is not None:
            return IngestResult(existing, created=False)

        extracted = extract(filename, data, mime_type)
        specs = chunk_pages(extracted.pages, self.chunk_tokens, self.overlap_tokens)
        if not specs:
            raise UnsupportedFileType(f"{filename!r} contains no text to index.")

        doc = Document(
            id=new_id(), source=source, external_id=content_hash, title=title or extracted.title,
            mime_type=extracted.mime_type, content_hash=content_hash, body=extracted.text,
            metadata={"filename": filename, "pages": sum(1 for p in extracted.pages if p.number)},
            classification=cls.normalize(classification),
        )
        vectors = self.embedder.embed_documents([_embed_text(doc.title, s.content) for s in specs])
        chunks = [
            Chunk(id=new_id(), document_id=doc.id, chunk_index=i, content=s.content,
                  token_count=s.token_count, metadata=s.metadata, embedding=v)
            for i, (s, v) in enumerate(zip(specs, vectors, strict=True))
        ]
        stored = self.store.add_document(doc, chunks)
        for listener in self.listeners:
            listener(stored.id)
        return IngestResult(stored, created=True)

    def reindex(self, batch: int = 64) -> int:
        """Re-embed every chunk with the current embedder (after switching embedding models)."""
        self.store.reset_embeddings(self.embedder.name, self.embedder.dimensions)
        chunks = self.store.iter_chunks()
        titles = {}
        for c in chunks:
            if c.document_id not in titles:
                d = self.store.get_document(c.document_id)
                titles[c.document_id] = d.title if d else ""
        for i in range(0, len(chunks), batch):
            part = chunks[i : i + batch]
            vecs = self.embedder.embed_documents([_embed_text(titles[c.document_id], c.content) for c in part])
            self.store.set_embeddings([(c.id, v) for c, v in zip(part, vecs, strict=True)])
        return len(chunks)


def _embed_text(title: str, content: str) -> str:
    # Prefixing the title gives each chunk's vector some document-level context.
    return f"{title}\n\n{content}" if title else content
