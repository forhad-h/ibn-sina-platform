"""Evaluate entity extraction, resolution and the graph against a hand-labelled set.

The dataset (``eval/datasets/msma-entities.jsonl``) lists, for a few documents of the sample corpus, every
entity with all the names it appears under, pairs that must stay apart, the relations the documents state,
and name lookups. Metrics:

* ``entity_recall``     - gold entities found (some entity of the right type carries the gold's first name)
* ``entity_precision``  - entities with a mention in the scoped documents that match a gold entity
* ``merge_accuracy``    - gold entities whose names all resolved to one entity
* ``distinct_accuracy`` - "must stay apart" pairs that resolved to different entities
* ``relation_recall``   - gold relations present as typed edges (either direction for symmetric ones)
* ``relation_precision``- typed edges between in-scope gold entities that are in the gold list
* ``evidence_coverage`` - typed edges whose every evidence item names a sentence and an existing source
* ``lookup_accuracy``   - searches whose first result is the expected entity
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ibn_sina.entities.models import SYMMETRIC, Entity
from ibn_sina.entities.normalize import fold
from ibn_sina.entities.service import EntityService
from ibn_sina.store.base import Store

ENTITY_METRICS = ("entity_recall", "entity_precision", "merge_accuracy", "distinct_accuracy", "relation_recall",
                  "relation_precision", "evidence_coverage", "lookup_accuracy")


@dataclass
class EntityReport:
    suite: str
    extractor: str
    metrics: dict[str, float]
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{k} {self.metrics[k]:.3f} < {v}" for k, v in thresholds.items() if self.metrics[k] < v]


def load_entity_dataset(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def run_entity_eval(entities: EntityService, store: Store, rows: list[dict[str, Any]],
                    suite: str = "entities") -> EntityReport:
    gold = {r["id"]: r for r in rows if r["kind"] == "entity"}
    distinct = [r for r in rows if r["kind"] == "distinct"]
    relations = [r for r in rows if r["kind"] == "relation"]
    lookups = [r for r in rows if r["kind"] == "lookup"]
    scope_files = next((set(r["documents"]) for r in rows if r["kind"] == "scope"), None)
    problems: list[str] = []

    all_ents, _ = entities.graph.list_entities(limit=1_000_000)
    by_name: dict[tuple[str, str], list[Entity]] = {}
    for e in all_ents:
        for n in {e.canonical_name, *e.aliases}:
            by_name.setdefault((e.entity_type, fold(n)), []).append(e)

    def match(gid: str, name: str | None = None) -> Entity | None:
        g = gold[gid]
        name = name or g["names"][0]
        found = entities.lookup(name, g["type"])
        if found is not None:
            return found
        hits = by_name.get((g["type"], fold(name)), [])
        return hits[0] if len(hits) == 1 else None

    # Entities and merges.
    matched: dict[str, Entity] = {}
    for gid, g in gold.items():
        e = match(gid)
        if e is None:
            problems.append(f"missing entity {gid} ({g['names'][0]})")
            continue
        matched[gid] = e
    merged_ok = 0
    for gid, g in gold.items():
        ids = {getattr(match(gid, n), "id", None) for n in g["names"]}
        if len(ids) == 1 and None not in ids:
            merged_ok += 1
        else:
            problems.append(f"names of {gid} not merged: {g['names']}")

    # Precision over entities that occur in the scoped documents.
    scope_doc_ids = None
    if scope_files is not None:
        scope_doc_ids = {d.id for d in store.list_documents()
                         if (d.metadata or {}).get("filename") in scope_files}
    gold_ids = {e.id for e in matched.values()}
    in_scope = []
    for e in all_ents:
        if scope_doc_ids is None or any(m.document_id in scope_doc_ids for m in entities.graph.mentions_of(e.id)):
            in_scope.append(e)
    spurious = [e for e in in_scope if e.id not in gold_ids]
    for e in spurious:
        problems.append(f"unexpected entity: {e.entity_type} {e.canonical_name}")

    distinct_ok = 0
    for d in distinct:
        a, b = matched.get(d["a"]), matched.get(d["b"])
        if a is not None and b is not None and a.id != b.id:
            distinct_ok += 1
        else:
            problems.append(f"{d['a']} and {d['b']} should be different entities")

    # Relations.
    typed = [e for e in entities.graph.edges(None, include_co_mentions=False)]
    edge_set = {(e.source_id, e.target_id, e.relation_type) for e in typed}

    def has(s: str, o: str, t: str) -> bool:
        return (s, o, t) in edge_set or (t in SYMMETRIC and (o, s, t) in edge_set)

    rel_found = 0
    gold_edges = set()
    for r in relations:
        s, o = matched.get(r["subject"]), matched.get(r["object"])
        if s and o:
            gold_edges.add((s.id, o.id, r["relation"]))
            if r["relation"] in SYMMETRIC:
                gold_edges.add((o.id, s.id, r["relation"]))
        if s and o and has(s.id, o.id, r["relation"]):
            rel_found += 1
        else:
            problems.append(f"missing relation {r['subject']} {r['relation']} {r['object']}")
    scoped_ids = {e.id for e in in_scope} & gold_ids
    predicted = [e for e in typed if e.source_id in scoped_ids and e.target_id in scoped_ids]
    correct = 0
    names = {e.id: e.canonical_name for e in all_ents}
    for e in predicted:
        if (e.source_id, e.target_id, e.relation_type) in gold_edges:
            correct += 1
        else:
            problems.append(f"unexpected relation {names.get(e.source_id)} {e.relation_type} "
                            f"{names.get(e.target_id)}")

    # Every typed edge must carry evidence that points at something real.
    covered = 0
    for e in typed:
        ev = entities.graph.evidence(e.source_id, e.target_id, e.relation_type, 50)
        ok = bool(ev) and all(item.sentence and ((item.chunk_id and store.get_chunk(item.chunk_id))
                                                 or (item.external_ref and entities.graph.get_feed_record(
                                                     item.external_ref))) for item, _, _ in ev)
        covered += ok
        if not ok:
            problems.append(f"edge without valid evidence: {names.get(e.source_id)} {e.relation_type}")

    lookup_ok = 0
    for lk in lookups:
        results, _ = entities.search(lk["query"], limit=1)
        want = matched.get(lk["expect"])
        if results and want and results[0].id == want.id:
            lookup_ok += 1
        else:
            got = results[0].canonical_name if results else None
            problems.append(f"lookup {lk['query']!r} gave {got!r}, expected {lk['expect']}")

    def ratio(a: int, b: int) -> float:
        return round(a / b, 4) if b else 1.0

    metrics = {
        "entity_recall": ratio(len(matched), len(gold)),
        "entity_precision": ratio(len(in_scope) - len(spurious), len(in_scope)),
        "merge_accuracy": ratio(merged_ok, len(gold)),
        "distinct_accuracy": ratio(distinct_ok, len(distinct)),
        "relation_recall": ratio(rel_found, len(relations)),
        "relation_precision": ratio(correct, len(predicted)),
        "evidence_coverage": ratio(covered, len(typed)),
        "lookup_accuracy": ratio(lookup_ok, len(lookups)),
    }
    return EntityReport(suite, entities.extractor.name, metrics, problems)
