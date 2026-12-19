"""Graph-based retrieval: a third retriever for hybrid search.

When a question names entities the graph knows ("Who owns the Kestrel Dawn?", "IMO 9481738"), the passages
that mention those entities are fetched directly, whatever words they use for them ("NORTHERN GALE", "the
tanker"), and fused with the vector and full-text results by reciprocal rank fusion. Names that occur in most
documents (the corpus's own authority, say) say little about which passage answers, so they are skipped.
"""

from __future__ import annotations

import math

from ibn_sina.entities.service import EntityService
from ibn_sina.store.base import Hit, Store


class GraphRetriever:
    name = "graph"

    def __init__(self, entities: EntityService, store: Store, max_document_share: float = 0.5) -> None:
        self.entities, self.store = entities, store
        self.max_document_share = max_document_share

    def search(self, query: str, limit: int, document_ids: list[str] | None = None) -> list[Hit]:
        found = self.entities.find_in_text(query)
        if not found:
            return []
        total = max(1, self.entities.document_total())
        weights: dict[str, float] = {}
        for ent, _ in found:
            share = ent.document_count / total
            if ent.document_count and share <= self.max_document_share:
                weights[ent.id] = math.log(1 + total / ent.document_count)
        if not weights:
            return []
        scores: dict[str, float] = {}
        for chunk_id, entity_id, n in self.entities.graph.chunk_ids_for_entities(list(weights), limit * 4):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + weights[entity_id] * (1 + math.log(n))
        hits: list[Hit] = []
        allowed = set(document_ids) if document_ids else None
        for chunk_id, score in sorted(scores.items(), key=lambda kv: -kv[1]):
            found_chunk = self.store.get_chunk(chunk_id)
            if found_chunk is None:
                continue
            chunk, title = found_chunk
            if allowed is not None and chunk.document_id not in allowed:
                continue
            hits.append(Hit(chunk, title, score))
            if len(hits) >= limit:
                break
        return hits
