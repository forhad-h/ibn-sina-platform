"""Hybrid retrieval: dense vectors + lexical (BM25-style) search, fused with Reciprocal Rank Fusion,
then optionally re-ranked by a cross-encoder."""

from __future__ import annotations

from typing import Protocol

from ibn_sina.config import Settings
from ibn_sina.embeddings import Embedder
from ibn_sina.models import ScoredChunk
from ibn_sina.store.base import Hit, Store


class Reranker(Protocol):
    name: str

    def rerank(self, query: str, passages: list[ScoredChunk]) -> list[ScoredChunk]: ...


class CrossEncoderReranker:
    def __init__(self, model: str) -> None:
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder
        except ImportError as exc:  # pragma: no cover - optional extra
            raise RuntimeError("fastembed is not installed: pip install 'ibn-sina[local]'") from exc
        self._model = TextCrossEncoder(model_name=model)
        self.name = f"cross-encoder:{model}"

    def rerank(self, query: str, passages: list[ScoredChunk]) -> list[ScoredChunk]:
        if not passages:
            return passages
        scores = list(self._model.rerank(query, [p.chunk.content for p in passages]))
        for p, s in zip(passages, scores, strict=True):
            p.scores["rerank"] = float(s)
            p.score = float(s)
        return sorted(passages, key=lambda p: p.score, reverse=True)


def rrf_fuse(result_lists: dict[str, list[Hit]], k: int = 60) -> list[ScoredChunk]:
    """Reciprocal Rank Fusion: score = sum over retrievers of 1 / (k + rank)."""
    fused: dict[str, ScoredChunk] = {}
    for name, hits in result_lists.items():
        for rank, hit in enumerate(hits, start=1):
            sc = fused.get(hit.chunk.id)
            if sc is None:
                sc = fused[hit.chunk.id] = ScoredChunk(hit.chunk, hit.document_title, 0.0)
            sc.score += 1.0 / (k + rank)
            sc.scores[f"{name}_rank"] = rank
            sc.scores[f"{name}_score"] = round(hit.score, 6)
    return sorted(fused.values(), key=lambda s: s.score, reverse=True)


class Retriever(Protocol):
    """An extra ranked list for fusion, e.g. graph-based retrieval (``ibn_sina.entities.retrieval``)."""

    name: str

    def search(self, query: str, limit: int, document_ids: list[str] | None = None) -> list[Hit]: ...


class HybridRetriever:
    def __init__(self, store: Store, embedder: Embedder, reranker: Reranker | None = None,
                 candidates: int = 30, rrf_k: int = 60, extra: list[Retriever] | None = None) -> None:
        self.store, self.embedder, self.reranker = store, embedder, reranker
        self.candidates, self.rrf_k = candidates, rrf_k
        self.extra: list[Retriever] = list(extra or [])

    def retrieve(self, query: str, top_k: int, document_ids: list[str] | None = None) -> list[ScoredChunk]:
        """Top passages for ``query``; with ``document_ids``, only from those documents. Documents above the
        current principal's clearance are never searched."""
        from ibn_sina.security import visible_document_ids

        document_ids = visible_document_ids(self.store, document_ids)
        if document_ids is not None and not document_ids:
            return []
        dense = self.store.vector_search(self.embedder.embed_query(query), self.candidates, document_ids)
        lexical = self.store.lexical_search(query, self.candidates, document_ids)
        lists = {"vector": dense, "lexical": lexical}
        for r in self.extra:
            hits = r.search(query, self.candidates, document_ids)
            if hits:
                lists[r.name] = hits
        fused = rrf_fuse(lists, k=self.rrf_k)
        if self.reranker is not None:
            fused = self.reranker.rerank(query, fused[: max(top_k * 3, 15)])
        return [_guard(p) for p in fused[:top_k]]


def _guard(p: ScoredChunk) -> ScoredChunk:
    """Passages leave retrieval screened for instructions (and redacted when PII redaction is "all")."""
    from dataclasses import replace

    from ibn_sina.security import guards

    content = p.chunk.content
    removed: list[str] = []
    if guards.injection_guard():
        result = guards.screen(content)
        content, removed = result.text, result.removed
    if guards.pii_mode() == "all":
        content = guards.redact(content)[0]
    if content == p.chunk.content:
        return p
    scores = dict(p.scores)
    if removed:
        scores["injection_removed"] = float(len(removed))
    return replace(p, chunk=replace(p.chunk, content=content), scores=scores)


def build_reranker(settings: Settings) -> Reranker | None:
    if settings.reranker == "cross-encoder":
        return CrossEncoderReranker(settings.reranker_model)
    return None
