"""Graph storage interface, and the in-memory implementation used by tests, the eval and `make dev`.

``PgGraphStore`` (``entities/pgstore.py``) keeps the same records in Postgres. Anything else that can store
mentions, relation evidence and resolved entities (a Neo4j-backed store, a shared platform graph service) can
implement this protocol and the rest of Phase 3 works unchanged.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from ibn_sina.entities.models import (
    CO_MENTION,
    SYMMETRIC,
    Edge,
    Entity,
    FeedRecord,
    LinkOverride,
    Mention,
    Override,
    RelationEvidence,
)
from ibn_sina.entities.normalize import fold


class GraphStore(Protocol):
    def lock(self) -> Any:
        """Context manager serialising resolution runs (an advisory lock in Postgres)."""

    def replace_document(self, document_id: str, mentions: list[Mention],
                         relations: list[RelationEvidence]) -> None: ...

    def delete_document(self, document_id: str) -> None: ...

    def replace_feed(self, source: str, records: list[FeedRecord], mentions: list[Mention],
                     relations: list[RelationEvidence]) -> None: ...

    def delete_feed(self, source: str) -> bool: ...

    def list_feeds(self) -> list[dict[str, Any]]: ...

    def get_feed_record(self, record_id: str) -> FeedRecord | None: ...

    def all_mentions(self) -> list[Mention]: ...

    def apply_resolution(self, entities: list[Entity], assignment: dict[str, str]) -> None:
        """Make ``entities`` the full entity set and point every mention at its entity."""

    def get_entity(self, entity_id: str) -> Entity | None: ...

    def get_entities(self, entity_ids: list[str]) -> dict[str, Entity]: ...

    def list_entities(self, entity_type: str | None = None, query: str | None = None, limit: int = 50,
                      offset: int = 0) -> tuple[list[Entity], int]: ...

    def mentions_of(self, entity_id: str, limit: int = 200) -> list[Mention]: ...

    def edges(self, entity_ids: list[str] | None = None, include_co_mentions: bool = True,
              limit: int = 2000) -> list[Edge]:
        """Entity-level edges touching any of ``entity_ids`` (all edges when None)."""

    def evidence(self, source_id: str, target_id: str, relation_type: str | None = None,
                 limit: int = 20) -> list[tuple[RelationEvidence, Mention, Mention]]: ...

    def chunk_ids_for_entities(self, entity_ids: list[str], limit: int = 50) -> list[tuple[str, str, int]]:
        """(chunk_id, entity_id, mentions in that chunk), most mentions first."""

    def list_overrides(self) -> list[Override]: ...

    def add_override(self, override: Override) -> Override: ...

    def delete_override(self, override_id: str) -> bool: ...

    def list_link_overrides(self) -> list[LinkOverride]: ...

    def set_link_override(self, link: LinkOverride) -> LinkOverride: ...

    def delete_link_override(self, link_id: str) -> bool: ...

    def stats(self) -> dict[str, Any]: ...


def aggregate_edges(rows: list[tuple[str, str, str, float, str | None]]) -> list[Edge]:
    """Group (source entity, target entity, relation, confidence, document) rows into edges. Symmetric relations
    are stored once, with the smaller ID first; confidence combines independent evidence (noisy-or)."""
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for src, dst, rtype, conf, doc in rows:
        if src == dst:
            continue
        if rtype in SYMMETRIC and dst < src:
            src, dst = dst, src
        g = groups.setdefault((src, dst, rtype), {"n": 0, "miss": 1.0, "docs": []})
        g["n"] += 1
        g["miss"] *= 1 - min(conf, 0.99)
        if doc:
            g["docs"].append(doc)
    return [Edge(s, d, t, g["n"], 1 - g["miss"], sorted(set(g["docs"]))) for (s, d, t), g in groups.items()]


class MemoryGraphStore:
    def __init__(self) -> None:
        self._mentions: dict[str, Mention] = {}
        self._relations: dict[str, RelationEvidence] = {}
        self._entities: dict[str, Entity] = {}
        self._overrides: dict[str, Override] = {}
        self._links: dict[str, LinkOverride] = {}
        self._feeds: dict[str, FeedRecord] = {}
        self._lock = threading.RLock()
        self._doc_titles: Any = None  # callable(document_id) -> (title, page lookup) set by the service

    @contextmanager
    def lock(self) -> Iterator[None]:
        with self._lock:
            yield

    def _drop(self, pred) -> None:
        gone = {mid for mid, m in self._mentions.items() if pred(m)}
        for mid in gone:
            del self._mentions[mid]
        for rid in [r.id for r in self._relations.values()
                    if r.subject_mention_id in gone or r.object_mention_id in gone]:
            del self._relations[rid]

    def replace_document(self, document_id: str, mentions: list[Mention],
                         relations: list[RelationEvidence]) -> None:
        with self._lock:
            self._drop(lambda m: m.document_id == document_id)
            for m in mentions:
                self._mentions[m.id] = m
            for r in relations:
                self._relations[r.id] = r

    def delete_document(self, document_id: str) -> None:
        with self._lock:
            self._drop(lambda m: m.document_id == document_id)

    def replace_feed(self, source: str, records: list[FeedRecord], mentions: list[Mention],
                     relations: list[RelationEvidence]) -> None:
        with self._lock:
            self._drop(lambda m: m.source == f"feed:{source}")
            for fid in [f.id for f in self._feeds.values() if f.source == source]:
                del self._feeds[fid]
            for f in records:
                self._feeds[f.id] = f
            for m in mentions:
                self._mentions[m.id] = m
            for r in relations:
                self._relations[r.id] = r

    def delete_feed(self, source: str) -> bool:
        with self._lock:
            had = any(f.source == source for f in self._feeds.values())
            self._drop(lambda m: m.source == f"feed:{source}")
            for fid in [f.id for f in self._feeds.values() if f.source == source]:
                del self._feeds[fid]
        return had

    def list_feeds(self) -> list[dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for f in self._feeds.values():
            d = out.setdefault(f.source, {"source": f.source, "records": 0, "imported_at": f.created_at})
            d["records"] += 1
            d["imported_at"] = max(d["imported_at"], f.created_at)
        return sorted(out.values(), key=lambda d: d["source"])

    def get_feed_record(self, record_id: str) -> FeedRecord | None:
        return self._feeds.get(record_id)

    def all_mentions(self) -> list[Mention]:
        with self._lock:
            return list(self._mentions.values())

    def apply_resolution(self, entities: list[Entity], assignment: dict[str, str]) -> None:
        with self._lock:
            self._entities = {e.id: e for e in entities}
            for mid, eid in assignment.items():
                if mid in self._mentions:
                    self._mentions[mid].entity_id = eid

    def get_entity(self, entity_id: str) -> Entity | None:
        return self._entities.get(entity_id)

    def get_entities(self, entity_ids: list[str]) -> dict[str, Entity]:
        return {i: self._entities[i] for i in entity_ids if i in self._entities}

    def list_entities(self, entity_type: str | None = None, query: str | None = None, limit: int = 50,
                      offset: int = 0) -> tuple[list[Entity], int]:
        ents = [e for e in self._entities.values() if entity_type is None or e.entity_type == entity_type]
        if query:
            q = fold(query)
            scored = []
            for e in ents:
                names = [fold(e.canonical_name), *(fold(a) for a in e.aliases)]
                ids = [v.lower() for vs in e.identifiers.values() for v in vs]
                if q in names or q.upper().lower() in ids:
                    rank = 0
                elif any(n.startswith(q) for n in names):
                    rank = 1
                elif any(q in n for n in names):
                    rank = 2
                else:
                    continue
                scored.append((rank, -e.mention_count, e.canonical_name, e))
            scored.sort(key=lambda t: t[:3])
            ents = [t[3] for t in scored]
        else:
            ents.sort(key=lambda e: (-e.mention_count, e.canonical_name))
        return ents[offset:offset + limit], len(ents)

    def mentions_of(self, entity_id: str, limit: int = 200) -> list[Mention]:
        ms = [m for m in self._mentions.values() if m.entity_id == entity_id]
        if self._doc_titles:
            for m in ms:
                if m.document_id:
                    m.document_title = self._doc_titles(m.document_id)
        ms.sort(key=lambda m: (m.document_title or "", m.chunk_id or "", m.start or 0))
        return ms[:limit]

    def edges(self, entity_ids: list[str] | None = None, include_co_mentions: bool = True,
              limit: int = 2000) -> list[Edge]:
        wanted = set(entity_ids) if entity_ids is not None else None
        rows = []
        for r in self._relations.values():
            if not include_co_mentions and r.relation_type == CO_MENTION:
                continue
            s, o = self._mentions.get(r.subject_mention_id), self._mentions.get(r.object_mention_id)
            if not s or not o or not s.entity_id or not o.entity_id:
                continue
            if wanted is not None and s.entity_id not in wanted and o.entity_id not in wanted:
                continue
            rows.append((s.entity_id, o.entity_id, r.relation_type, r.confidence, r.document_id))
        edges = aggregate_edges(rows)
        edges.sort(key=lambda e: (e.relation_type == CO_MENTION, -e.evidence_count, -e.confidence))
        return edges[:limit]

    def evidence(self, source_id: str, target_id: str, relation_type: str | None = None,
                 limit: int = 20) -> list[tuple[RelationEvidence, Mention, Mention]]:
        out = []
        for r in self._relations.values():
            if relation_type and r.relation_type != relation_type:
                continue
            s, o = self._mentions.get(r.subject_mention_id), self._mentions.get(r.object_mention_id)
            if not s or not o:
                continue
            if {s.entity_id, o.entity_id} != {source_id, target_id}:
                continue
            for m in (s, o):
                if m.document_id and self._doc_titles:
                    m.document_title = self._doc_titles(m.document_id)
            out.append((r, s, o))
        out.sort(key=lambda t: (-t[0].confidence, t[1].document_title or "", t[0].sentence))
        return out[:limit]

    def chunk_ids_for_entities(self, entity_ids: list[str], limit: int = 50) -> list[tuple[str, str, int]]:
        wanted = set(entity_ids)
        counts: dict[tuple[str, str], int] = defaultdict(int)
        for m in self._mentions.values():
            if m.entity_id in wanted and m.chunk_id:
                counts[(m.chunk_id, m.entity_id)] += 1
        rows = [(c, e, n) for (c, e), n in counts.items()]
        rows.sort(key=lambda t: (-t[2], t[0]))
        return rows[:limit]

    def list_overrides(self) -> list[Override]:
        return sorted(self._overrides.values(), key=lambda o: o.created_at)

    def add_override(self, override: Override) -> Override:
        with self._lock:
            for o in list(self._overrides.values()):
                if {o.key_a, o.key_b} == {override.key_a, override.key_b}:
                    del self._overrides[o.id]
            self._overrides[override.id] = override
        return override

    def delete_override(self, override_id: str) -> bool:
        with self._lock:
            return self._overrides.pop(override_id, None) is not None

    def list_link_overrides(self) -> list[LinkOverride]:
        return sorted(self._links.values(), key=lambda link: link.created_at)

    def set_link_override(self, link: LinkOverride) -> LinkOverride:
        with self._lock:
            for old in [link_id for link_id, x in self._links.items() if x.key == link.key]:
                del self._links[old]  # one decision per name
            self._links[link.id] = link
        return link

    def delete_link_override(self, link_id: str) -> bool:
        with self._lock:
            return self._links.pop(link_id, None) is not None

    def stats(self) -> dict[str, Any]:
        by_type: dict[str, int] = defaultdict(int)
        for e in self._entities.values():
            by_type[e.entity_type] += 1
        typed = sum(1 for r in self._relations.values() if r.relation_type != CO_MENTION)
        return {"entities": len(self._entities), "by_type": dict(by_type), "mentions": len(self._mentions),
                "relation_evidence": typed, "co_mentions": len(self._relations) - typed,
                "feeds": len({f.source for f in self._feeds.values()}), "overrides": len(self._overrides),
                "link_overrides": len(self._links)}
