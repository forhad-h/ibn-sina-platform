"""Entity service: keeps the graph in step with the corpus and answers questions about entities.

* ``index_document`` runs when a document is uploaded: extract, store, find the document's new names in other
  documents too, then re-resolve.
* ``rebuild`` re-extracts the whole corpus (after changing extractor, or upgrading the rules).
* ``dossier`` is the unified view of one entity: names, identifiers, attributes, relations, timeline and the
  documents behind them, every statement tied to the passage or feed record it came from.
* ``subgraph``, ``path`` and ``find_in_text`` serve graph exploration and graph-based retrieval.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import Counter, defaultdict, deque
from dataclasses import replace
from typing import Any

from ibn_sina.briefing import classification as cls
from ibn_sina.briefing.dates import find_dates
from ibn_sina.entities.extract import EntityExtractor, Extraction
from ibn_sina.entities.feeds import load_jsonl, parse_records, records_to_graph
from ibn_sina.entities.models import (
    CO_MENTION,
    ENTITY_TYPES,
    PERSON,
    RELATION_LABELS,
    Edge,
    Entity,
    LinkOverride,
    Mention,
    Override,
)
from ibn_sina.entities.normalize import fold, name_key
from ibn_sina.entities.resolve import Resolver
from ibn_sina.entities.store import GraphStore
from ibn_sina.llm import LLM
from ibn_sina.models import ScoredChunk, new_id
from ibn_sina.rag.citations import resolve as resolve_citations
from ibn_sina.security import current as current_principal
from ibn_sina.security import guards
from ibn_sina.store.base import Store

log = logging.getLogger(__name__)


class EntityNotFound(KeyError):
    pass


class EntityService:
    def __init__(self, store: Store, graph: GraphStore, extractor: EntityExtractor, llm: LLM | None = None,
                 resolver: Resolver | None = None, linker: Any = None, backfill_limit: int = 50) -> None:
        self.store, self.graph, self.extractor, self.llm = store, graph, extractor, llm
        self.resolver = resolver or Resolver()
        self.linker = linker
        self._dropped_links: set[str] = set()
        self.backfill_limit = backfill_limit
        self._names: dict[str, list[tuple[str, str]]] | None = None  # folded name -> [(entity id, type)]
        self._keys: dict[str, str] = {}  # normalised name key -> entity id
        self._doc_count: int | None = None
        self._cache_lock = threading.Lock()
        if hasattr(graph, "_doc_titles"):
            graph._doc_titles = self._title

    def _title(self, document_id: str) -> str | None:
        d = self.store.get_document(document_id)
        return d.title if d else None

    # Keeping the graph current ---------------------------------------------------------------------------------
    def gazetteer(self) -> dict[str, str]:
        """Known names (canonical and aliases) and their types, for the extractor to look for."""
        out: dict[str, str] = {}
        for name, hits in self._name_index().items():
            types = {t for _, t in hits}
            if len(types) == 1 and len(name) >= 3:
                t = types.pop()
                if t == PERSON and len(name.split()) < 2:
                    continue
                out[name] = t
        return out

    def index_document(self, document_id: str, resolve: bool = True) -> Extraction:
        doc = self.store.get_document(document_id)
        if doc is None:
            raise KeyError(document_id)
        chunks = self.store.get_chunks(document_id)
        before = self.gazetteer()
        extraction = self.extractor.extract(doc, chunks, before)
        self.graph.replace_document(document_id, extraction.mentions, extraction.relations)
        # Names this document introduced may already appear in other documents ("the Kestrel Dawn" in a news
        # story ingested earlier): re-extract the documents whose passages contain them.
        learned = self.extractor.learn(doc, chunks, before)
        new_names = [n for n in learned if n not in before]
        others = self._documents_containing(new_names, exclude=document_id)
        if others:
            gaz = {**before, **learned}
            for other in others:
                d = self.store.get_document(other)
                if d is not None:
                    ex = self.extractor.extract(d, self.store.get_chunks(other), gaz)
                    self.graph.replace_document(other, ex.mentions, ex.relations)
        self._doc_count = None
        if resolve:
            self.resolve()
        return extraction

    def _documents_containing(self, names: list[str], exclude: str) -> list[str]:
        found: list[str] = []
        for name in names:
            pattern = re.compile(r"[\s\W]+".join(re.escape(w) for w in name.split()), re.I)
            for hit in self.store.lexical_search(name, 20):
                did = hit.chunk.document_id
                if did != exclude and did not in found and pattern.search(hit.chunk.content):
                    found.append(did)
            if len(found) >= self.backfill_limit:
                break
        return found[: self.backfill_limit]

    def on_document_deleted(self, document_id: str) -> None:
        self.graph.delete_document(document_id)
        self._doc_count = None
        self.resolve()

    def rebuild(self) -> dict[str, Any]:
        """Re-extract every document with names learned from the whole corpus, then re-resolve."""
        docs = self.store.list_documents()
        gaz: dict[str, str] = {}
        chunks = {d.id: self.store.get_chunks(d.id) for d in docs}
        for d in docs:
            gaz.update(self.extractor.learn(d, chunks[d.id], gaz))
        mentions = relations = 0
        for d in docs:
            ex = self.extractor.extract(d, chunks[d.id], gaz)
            self.graph.replace_document(d.id, ex.mentions, ex.relations)
            mentions += len(ex.mentions)
            relations += len(ex.relations)
        self._doc_count = None
        self.resolve()
        return {"documents": len(docs), "mentions": mentions, "relation_evidence": relations,
                **self.graph.stats()}

    def resolve(self) -> list[Entity]:
        with self.graph.lock():
            mentions = self.graph.all_mentions()
            existing = {e.id: e for e in self.graph.list_entities(limit=10_000_000)[0]}
            entities, assignment = self.resolver.resolve(mentions, self.graph.list_overrides(), existing)
            for e in entities:
                old = existing.get(e.id)
                if old is not None and old.metadata.get("wikidata_checked"):
                    e.metadata["wikidata_checked"] = True
            self._apply_link_corrections(entities)
            if self.linker is not None:
                self._link(entities)
            self.graph.apply_resolution(entities, assignment)
        with self._cache_lock:
            self._names = None
        return entities

    def _apply_link_corrections(self, entities: list[Entity]) -> None:
        """An analyst's decision about an entity's Wikidata item, applied before and instead of the linker."""
        corrections = {c.key: c for c in self.graph.list_link_overrides()}
        dropped, self._dropped_links = self._dropped_links, set()
        if not corrections and not dropped:
            return
        for e in entities:
            keys = set(e.metadata.get("keys") or []) | {_main_key(e)}
            found = [corrections[k] for k in sorted(keys) if k in corrections]
            if not found:
                if keys & dropped:  # the correction is gone, so the entity goes back to having no link
                    e.wikidata_id = None
                    e.identifiers.pop("wikidata", None)
                    e.metadata.pop("wikidata_checked", None)
                    e.metadata.pop("wikidata_by_analyst", None)
                continue
            qid = found[0].wikidata_id
            e.wikidata_id = qid
            e.metadata["wikidata_checked"] = True  # the analyst has decided; the linker does not look again
            e.metadata["wikidata_by_analyst"] = True
            ids = [q for q in e.identifiers.get("wikidata", []) if q == qid]
            if qid and not ids:
                ids = [qid]
            if ids:
                e.identifiers["wikidata"] = ids
            else:
                e.identifiers.pop("wikidata", None)

    def set_link(self, entity_id: str, wikidata_id: str | None, note: str = "") -> Entity:
        """Correct which Wikidata item an entity is, or record that it is none of them (``None``)."""
        ent = self._entity(entity_id)
        if wikidata_id is not None:
            wikidata_id = wikidata_id.strip()
            if not re.fullmatch(r"Q[1-9][0-9]*", wikidata_id):
                raise ValueError("a Wikidata item id looks like Q842")
        self.graph.set_link_override(LinkOverride(new_id(), _main_key(ent), wikidata_id, note))
        self.resolve()
        return self._entity_of_key(_main_key(ent)) or self._entity(entity_id)

    def clear_link(self, entity_id: str) -> Entity | None:
        """Drop the correction on this entity, if it has one, and return it as it stands without it."""
        ent = self._entity(entity_id)
        keys = set(ent.metadata.get("keys") or []) | {_main_key(ent)}
        mine = next((c for c in self.graph.list_link_overrides() if c.key in keys), None)
        if mine is None:
            return None
        self.delete_link_override(mine.id)
        return self._entity_of_key(_main_key(ent)) or self._entity(entity_id)

    def link_overrides(self) -> list[LinkOverride]:
        return self.graph.list_link_overrides()

    def delete_link_override(self, link_id: str) -> bool:
        """Drop a correction: the entity loses that link, and the linker may look the name up again."""
        key = next((c.key for c in self.graph.list_link_overrides() if c.id == link_id), None)
        gone = self.graph.delete_link_override(link_id)
        if gone:
            self._dropped_links.add(key)
            self.resolve()
        return gone

    def _link(self, entities: list[Entity]) -> None:
        for e in entities:
            if e.wikidata_id or e.metadata.get("wikidata_checked"):
                continue
            try:
                qid = self.linker.link(e)
            except Exception as exc:  # the linker is best effort; never block resolution on it
                log.warning("entity linking failed for %s: %s", e.canonical_name, exc)
                continue
            e.metadata["wikidata_checked"] = True
            if qid:
                e.wikidata_id = qid
                e.identifiers.setdefault("wikidata", [qid])

    # Upstream feeds -------------------------------------------------------------------------------------------
    def import_feed(self, source: str, records: list[dict[str, Any]] | str) -> dict[str, Any]:
        source = source.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", source):
            raise ValueError("feed source must be 1-64 letters, digits, '.', '_' or '-'")
        raw = load_jsonl(records) if isinstance(records, str) else records
        parsed = parse_records(source, raw)
        mentions, relations = records_to_graph(source, parsed)
        self.graph.replace_feed(source, parsed, mentions, relations)
        self.resolve()
        return {"source": source, "records": len(parsed), "mentions": len(mentions),
                "relation_evidence": len(relations)}

    def delete_feed(self, source: str) -> bool:
        gone = self.graph.delete_feed(source)
        if gone:
            self.resolve()
        return gone

    # Analyst feedback -----------------------------------------------------------------------------------------
    def merge(self, entity_id: str, other_id: str, note: str = "") -> Entity:
        a, b = self._entity(entity_id), self._entity(other_id)
        if a.entity_type != b.entity_type:
            raise ValueError("only entities of the same type can be merged")
        self.graph.add_override(Override(new_id(), _main_key(a), _main_key(b), "same", note))
        self.resolve()
        return self._entity_of_key(_main_key(a)) or self._entity(entity_id)

    def split(self, entity_id: str, names: list[str], note: str = "") -> list[Entity]:
        """Separate the given names (as listed on the entity) from the rest of it."""
        ent = self._entity(entity_id)
        keys = set(ent.metadata.get("keys") or [])
        chosen = {name_key(n, ent.entity_type) for n in names}
        if not chosen or not chosen < keys:
            raise ValueError("name the entity's own names to split off, and leave at least one behind")
        for a in chosen:
            for b in keys - chosen:
                self.graph.add_override(Override(new_id(), a, b, "different", note))
        self.resolve()
        out = [self._entity_of_key(k) for k in sorted(keys)]
        return list({e.id: e for e in out if e}.values())

    def overrides(self) -> list[Override]:
        return self.graph.list_overrides()

    def delete_override(self, override_id: str) -> bool:
        gone = self.graph.delete_override(override_id)
        if gone:
            self.resolve()
        return gone

    # Clearance (Phase 7) ----------------------------------------------------------------------------------------
    # A principal without clearance for a document sees nothing that came only from it: not its sentences, not
    # the facts and relations it alone states, not the names it alone gives, and not entities it alone names.
    def _hidden(self) -> set[str]:
        p = current_principal()
        if p.clearance is None:
            return set()
        return {d.id for d in self.store.list_documents() if not p.sees(d.classification)}

    @staticmethod
    def _mention_visible(m: Mention, hidden: set[str]) -> bool:
        return not m.document_id or m.document_id not in hidden

    def _visible(self, ent: Entity, hidden: set[str]) -> Entity | None:
        """The entity as this principal may see it (names and identifiers from visible sources), or None."""
        if not hidden:
            return ent
        seen = [m for m in self.graph.mentions_of(ent.id, 2000) if self._mention_visible(m, hidden)]
        if not seen:
            return None
        names = {m.name for m in seen} | {m.text for m in seen}
        ids = {(k, str(v)) for m in seen for k, v in m.identifiers.items()}
        aliases = [a for a in ent.aliases if a in names]
        identifiers = {k: [v for v in vals if (k, str(v)) in ids] for k, vals in ent.identifiers.items()}
        canonical = ent.canonical_name if ent.canonical_name in names else (aliases[0] if aliases else
                                                                            seen[0].name)
        return replace(ent, canonical_name=canonical, aliases=[a for a in aliases if a != canonical],
                       identifiers={k: v for k, v in identifiers.items() if v}, mention_count=len(seen),
                       document_count=len({m.document_id for m in seen if m.document_id}))

    def _edge_visible(self, e: Edge, hidden: set[str]) -> bool:
        if not hidden:
            return True
        return any(not ev_doc or ev_doc not in hidden for ev_doc in
                   (getattr(s if s.chunk_id == ev.chunk_id else o, "document_id", None)
                    for ev, s, o in self.graph.evidence(e.source_id, e.target_id, e.relation_type, 50)))

    # Reading --------------------------------------------------------------------------------------------------
    def _entity(self, entity_id: str) -> Entity:
        e = self.graph.get_entity(entity_id)
        if e is None:
            raise EntityNotFound(entity_id)
        hidden = self._hidden()
        if hidden:
            e = self._visible(e, hidden)
            if e is None:
                raise EntityNotFound(entity_id)
        return e

    def get(self, entity_id: str) -> Entity:
        return self._entity(entity_id)

    def _entity_of_key(self, key: str) -> Entity | None:
        self._name_index()
        eid = self._keys.get(key)
        return self.graph.get_entity(eid) if eid else None

    def search(self, query: str | None = None, entity_type: str | None = None, limit: int = 50,
               offset: int = 0) -> tuple[list[Entity], int]:
        """Entities by name, alias or identifier. A name written with a title or prefix ("MV Kestrel Dawn",
        "Ms Talvik", "Varrow Shipping Limited") finds its entity first."""
        hidden = self._hidden()
        if hidden:
            # Filter after fetching generously; totals then count only what this principal can see.
            raw, _ = self.graph.list_entities(entity_type, query, 1_000_000, 0)
            visible = [v for v in (self._visible(e, hidden) for e in raw) if v is not None]
            exact = self.lookup(query, entity_type) if query else None
            if exact is not None:
                visible = [exact, *[e for e in visible if e.id != exact.id]]
            return visible[offset:offset + limit], len(visible)
        items, total = self.graph.list_entities(entity_type, query, limit, offset)
        if not query or offset:
            return items, total
        exact = self.lookup(query, entity_type)
        if exact is None:
            return items, total
        rest = [e for e in items if e.id != exact.id]
        return [exact, *rest][:limit], total + (0 if len(rest) < len(items) else 1)

    def lookup(self, name: str, entity_type: str | None = None) -> Entity | None:
        """The one entity whose normalised name or alias is ``name`` (None when none or several)."""
        self._name_index()
        types = [entity_type] if entity_type else list(ENTITY_TYPES)
        hits = {self._keys[k] for k in (name_key(name, t) for t in types) if k in self._keys}
        if len(hits) != 1:
            return None
        ent = self.graph.get_entity(hits.pop())
        hidden = self._hidden()
        if ent is not None and hidden:
            ent = self._visible(ent, hidden)
            # The name itself must come from a visible source, or looking it up would confirm a hidden alias.
            if ent is not None and name_key(name, ent.entity_type) not in {
                    name_key(n, ent.entity_type) for n in [ent.canonical_name, *ent.aliases]} | {
                    name_key(v, ent.entity_type) for vals in ent.identifiers.values() for v in vals}:
                return None
        return ent

    def _name_index(self) -> dict[str, list[tuple[str, str]]]:
        with self._cache_lock:
            if self._names is None:
                index: dict[str, list[tuple[str, str]]] = defaultdict(list)
                ents, _ = self.graph.list_entities(limit=1_000_000)
                self._keys = {k: e.id for e in ents for k in e.metadata.get("keys", [])}
                for e in ents:
                    for n in {e.canonical_name, *e.aliases}:
                        index[fold(n)].append((e.id, e.entity_type))
                    for vals in e.identifiers.values():
                        for v in vals:
                            index[fold(v)].append((e.id, e.entity_type))
                self._names = dict(index)
            return self._names

    def find_in_text(self, text: str, max_words: int = 6) -> list[tuple[Entity, str]]:
        """Entities named in ``text`` (longest names first; an ambiguous name matches nothing)."""
        index = self._name_index()
        if not index:
            return []
        words = fold(text).split()
        found: dict[str, str] = {}
        covered: set[int] = set()
        for n in range(min(max_words, len(words)), 0, -1):
            for i in range(len(words) - n + 1):
                if covered & set(range(i, i + n)):
                    continue
                phrase = " ".join(words[i:i + n])
                hits = index.get(phrase)
                if not hits or len(phrase) < 3 or (n == 1 and phrase in _COMMON):
                    continue
                ids = {h[0] for h in hits}
                if len(ids) != 1:
                    continue
                found.setdefault(ids.pop(), phrase)
                covered |= set(range(i, i + n))
        ents = self.graph.get_entities(list(found))
        hidden = self._hidden()
        out = []
        for i, p in found.items():
            e = ents.get(i)
            if e is not None and hidden:
                e = self._visible(e, hidden)
                if e is not None and p not in {fold(n) for n in [e.canonical_name, *e.aliases]} | {
                        fold(v) for vals in e.identifiers.values() for v in vals}:
                    e = None
            if e is not None:
                out.append((e, p))
        return out

    def document_total(self) -> int:
        if self._doc_count is None:
            self._doc_count = len(self.store.list_documents())
        return self._doc_count

    def subgraph(self, entity_id: str | None = None, depth: int = 1, limit: int = 60,
                 include_co_mentions: bool = True, min_evidence: int = 1) -> dict[str, Any]:
        """Nodes and edges around an entity (or the most connected part of the whole graph)."""
        hidden = self._hidden()
        if entity_id is None:
            edges = [e for e in self.graph.edges(None, include_co_mentions, limit * 4)
                     if e.evidence_count >= min_evidence and self._edge_visible(e, hidden)]
            degree: Counter[str] = Counter()
            for e in edges:
                degree[e.source_id] += 1 + (e.relation_type != CO_MENTION)
                degree[e.target_id] += 1 + (e.relation_type != CO_MENTION)
            keep = {n for n, _ in degree.most_common(limit)}
            edges = [e for e in edges if e.source_id in keep and e.target_id in keep]
            return self._graph_payload(keep, edges, None)
        self._entity(entity_id)
        nodes = {entity_id}
        frontier = {entity_id}
        edges: dict[tuple[str, str, str], Edge] = {}
        for _ in range(max(1, min(depth, 3))):
            if not frontier:
                break
            found = [e for e in self.graph.edges(sorted(frontier), include_co_mentions)
                     if self._edge_visible(e, hidden)]
            nxt: set[str] = set()
            for e in found:
                if e.evidence_count < min_evidence:
                    continue
                edges[(e.source_id, e.target_id, e.relation_type)] = e
                for n in (e.source_id, e.target_id):
                    if n not in nodes:
                        nxt.add(n)
            # Typed relations first, then the strongest co-mentions, until the node budget is spent.
            ranked = sorted(nxt, key=lambda n: -max(
                (2 if e.relation_type != CO_MENTION else 1) * e.confidence + e.evidence_count * 0.01
                for e in found if n in (e.source_id, e.target_id)))
            room = max(0, limit - len(nodes))
            nxt = set(ranked[:room])
            nodes |= nxt
            frontier = nxt
        kept = [e for e in edges.values() if e.source_id in nodes and e.target_id in nodes]
        return self._graph_payload(nodes, kept, entity_id)

    def _graph_payload(self, node_ids: set[str], edges: list[Edge], center: str | None) -> dict[str, Any]:
        ents = self.graph.get_entities(sorted(node_ids))
        hidden = self._hidden()
        if hidden:
            ents = {k: v for k, v in ((k, self._visible(e, hidden)) for k, e in ents.items()) if v is not None}
        return {
            "center": center,
            "nodes": [{"id": e.id, "name": e.canonical_name, "type": e.entity_type, "mentions": e.mention_count,
                       "documents": e.document_count} for e in ents.values()],
            "edges": [e.to_dict() for e in edges if e.source_id in ents and e.target_id in ents],
        }

    def path(self, source_id: str, target_id: str, max_hops: int = 4,
             include_co_mentions: bool = True) -> list[dict[str, Any]]:
        """Shortest chain of relations from one entity to another (typed relations preferred)."""
        self._entity(source_id)
        self._entity(target_id)
        hidden = self._hidden()
        for co in ([False, True] if include_co_mentions else [False]):
            prev: dict[str, tuple[str, Edge] | None] = {source_id: None}
            queue = deque([(source_id, 0)])
            while queue:
                node, d = queue.popleft()
                if node == target_id:
                    break
                if d >= max_hops:
                    continue
                for e in self.graph.edges([node], co):
                    if not self._edge_visible(e, hidden):
                        continue
                    other = e.target_id if e.source_id == node else e.source_id
                    if other not in prev:
                        prev[other] = (node, e)
                        queue.append((other, d + 1))
            if target_id in prev:
                steps = []
                node = target_id
                while prev[node] is not None:
                    parent, e = prev[node]
                    steps.append(e)
                    node = parent
                steps.reverse()
                names = {i: self._entity(i).canonical_name for i in
                         {source_id, target_id, *(x for s in steps for x in (s.source_id, s.target_id))}}
                return [{**s.to_dict(), "source_name": names[s.source_id], "target_name": names[s.target_id],
                         "evidence": self.relation_evidence(s.source_id, s.target_id, s.relation_type, 2)}
                        for s in steps]
        return []

    def relation_evidence(self, entity_id: str, other_id: str, relation_type: str | None = None,
                          limit: int = 20) -> list[dict[str, Any]]:
        hidden = self._hidden()
        out = []
        for ev, s, o in self.graph.evidence(entity_id, other_id, relation_type, limit if not hidden else 200):
            d = self._evidence_dict(ev, s, o)
            if not hidden or d.get("document_id") not in hidden:
                out.append(d)
        return out[:limit]

    def _evidence_dict(self, ev, s: Mention, o: Mention) -> dict[str, Any]:
        cite = self._cite(s if s.chunk_id == ev.chunk_id else o, ev.sentence)
        cite.update({"relation": ev.relation_type, "subject": s.text, "object": o.text,
                     "confidence": round(ev.confidence, 3), "method": ev.method})
        return cite

    def _cite(self, m: Mention, sentence: str | None = None) -> dict[str, Any]:
        text = sentence if sentence is not None else m.sentence
        if guards.injection_guard() and text:
            text = guards.screen(text).text  # evidence is quoted to models too: no instructions in it
        out: dict[str, Any] = {"sentence": text, "source": m.source}
        if m.document_id:
            title = m.document_title or self._title(m.document_id)
            out.update({"document_id": m.document_id, "document_title": title, "chunk_id": m.chunk_id,
                        "page": m.page})
        if m.external_ref:
            out["feed_record_id"] = m.external_ref
        return out

    def dossier(self, entity_id: str, summary: bool = True) -> dict[str, Any]:
        ent = self._entity(entity_id)
        hidden = self._hidden()
        mentions = [m for m in self.graph.mentions_of(entity_id, 500 if not hidden else 5000)
                    if self._mention_visible(m, hidden)][:500]
        docs: dict[str, dict[str, Any]] = {}
        for m in mentions:
            if m.document_id:
                d = docs.setdefault(m.document_id, {"id": m.document_id, "title": m.document_title or
                                                    self._title(m.document_id), "mentions": 0})
                d["mentions"] += 1
        classifications = []
        for did in docs:
            doc = self.store.get_document(did)
            if doc:
                docs[did]["classification"] = doc.classification
                classifications.append(doc.classification)

        # Attributes and identifiers, each with the passages that state it.
        facts: dict[tuple[str, str], dict[str, Any]] = {}
        for m in mentions:
            items = [(k, str(v)) for k, v in m.attributes.items() if k not in _INTERNAL_ATTRS]
            if "former_name_of" in m.attributes:
                items = [(k, v) for k, v in items if k != "former_name_of"] + [("former_name", m.name)]
            items += [(k, str(v)) for k, v in m.identifiers.items() if k not in ("feed_entity", "same_as")]
            for k, v in items:
                f = facts.setdefault((k, v), {"key": k, "label": _ATTR_LABELS.get(k, k.replace("_", " ")),
                                              "value": v, "evidence": []})
                cite = self._cite(m)
                if len(f["evidence"]) < 3 and all((c.get("chunk_id"), c["sentence"]) != (cite.get("chunk_id"),
                                                  cite["sentence"]) for c in f["evidence"]):
                    f["evidence"].append(cite)
        # "tanker" adds nothing next to "crude oil tanker".
        classes = [v for (k, v) in facts if k == "vessel_class"]
        for k, v in list(facts):
            if k == "vessel_class" and any(o != v and o.endswith(" " + v) for o in classes):
                del facts[(k, v)]

        # Relations, typed first, with up to three supporting statements each.
        edges = [e for e in self.graph.edges([entity_id], include_co_mentions=True) if self._edge_visible(e, hidden)]
        others = self.graph.get_entities(list({x for e in edges for x in (e.source_id, e.target_id)}))
        if hidden:
            others = {k: v for k, v in ((k, self._visible(o, hidden)) for k, o in others.items()) if v is not None}
        relations, co = [], []
        for e in edges:
            other_id = e.target_id if e.source_id == entity_id else e.source_id
            other = others.get(other_id)
            if other is None:
                continue
            label, inverse = RELATION_LABELS.get(e.relation_type, (e.relation_type, e.relation_type))
            item = {"type": e.relation_type, "label": label if e.source_id == entity_id else inverse,
                    "direction": "out" if e.source_id == entity_id else "in",
                    "entity": {"id": other.id, "name": other.canonical_name, "type": other.entity_type},
                    "evidence_count": e.evidence_count, "confidence": round(e.confidence, 3)}
            if e.relation_type == CO_MENTION:
                co.append(item)
            else:
                item["evidence"] = self.relation_evidence(entity_id, other_id, e.relation_type, 3)
                if item["evidence"] or not hidden:
                    relations.append(item)
        co.sort(key=lambda r: -r["evidence_count"])

        # Timeline: dated statements that mention the entity.
        timeline, seen = [], set()
        for m in mentions:
            for d in find_dates(m.sentence):
                key = (d, m.sentence)
                if key in seen:
                    continue
                seen.add(key)
                timeline.append({"date": d.isoformat(), **self._cite(m)})
        timeline.sort(key=lambda t: t["date"])

        out: dict[str, Any] = {
            "entity": ent.to_dict(),
            "classification": cls.highest(classifications),
            "facts": sorted(facts.values(), key=lambda f: (f["key"] not in _ID_KEYS, f["label"])),
            "relations": relations,
            "co_mentioned": co[:20],
            "timeline": timeline[:50],
            "documents": sorted(docs.values(), key=lambda d: -d["mentions"]),
            "mentions": [{"text": m.text, **self._cite(m), "method": m.method,
                          "confidence": round(m.confidence, 3)} for m in mentions[:30]],
            "sources": {"documents": len(docs), "feeds": sorted({m.source for m in mentions
                                                                  if m.source != "document"})},
        }
        if summary:
            out["summary"] = self._summary(ent, mentions)
        return out

    def _summary(self, ent: Entity, mentions: list[Mention]) -> dict[str, Any]:
        """A cited profile written by the configured answer model from the passages that mention the entity."""
        if self.llm is None:
            return {"text": "", "citations": [], "model_id": None}
        counts = Counter(m.chunk_id for m in mentions if m.chunk_id)
        passages: list[ScoredChunk] = []
        for chunk_id, n in counts.most_common(6):
            found = self.store.get_chunk(chunk_id)
            if found:
                passages.append(ScoredChunk(found[0], found[1], float(n)))
        if not passages:
            return {"text": "", "citations": [], "model_id": None}
        question = f"Who or what is {ent.canonical_name}, and what do the documents say about {ent.canonical_name}?"
        gen = self.llm.answer(question, passages, [])
        text, citations = resolve_citations(gen.text, passages)
        return {"text": text, "citations": [c.as_dict() for c in citations], "model_id": gen.model_id,
                "grounded": bool(citations) and not gen.refused}

    def stats(self) -> dict[str, Any]:
        return self.graph.stats()


def _main_key(e: Entity) -> str:
    return name_key(e.canonical_name, e.entity_type)


_INTERNAL_ATTRS = {"acronym_of", "imo_check_failed"}
_ID_KEYS = {"imo", "mmsi", "call_sign", "registration", "wikidata"}
_ATTR_LABELS = {
    "imo": "IMO number", "mmsi": "MMSI", "call_sign": "Call sign", "registration": "Registration",
    "wikidata": "Wikidata", "vessel_class": "Vessel type", "former_name_of": "Former name of",
    "watchlist_status": "Watchlist status", "status_date": "Status since", "title": "Title", "role": "Role",
    "flag": "Flag", "former_name": "Former name",
}
# One-word names too common to mean an entity on their own in a question.
_COMMON = {"port", "authority", "board", "the", "strait", "office", "service", "group", "marine"}
