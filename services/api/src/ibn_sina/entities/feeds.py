"""Upstream feed records as graph evidence: the plug-in point for the sister platforms.

Phase 3 runs on uploaded documents alone. When al-Idrisi (OSINT, AIS), Ibn Majid (tracks) or a sanctions list
can supply structured records, each record becomes mentions and relation evidence exactly like a sentence in a
document does, and the record itself is the citation. Resolution then joins a registry's "KESTREL DAWN
(IMO 9481738)" to the tanker in an incident report by its IMO number.

The record shape is deliberately small; an adapter for a real feed maps its own schema onto it:

    {"id": "R-1", "type": "vessel", "name": "KESTREL DAWN", "aliases": ["NORTHERN GALE"],
     "identifiers": {"imo": "9481738"}, "attributes": {"flag": "Kelmara"},
     "relations": [{"type": "owned_by", "target": {"type": "organization", "name": "Varrow Shipping Ltd"}}],
     "observed_at": "2026-03-15T00:00:00Z"}
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ibn_sina.entities.models import ENTITY_TYPES, RELATION_LABELS, FeedRecord, Mention, RelationEvidence
from ibn_sina.models import new_id


class FeedError(ValueError):
    pass


def parse_records(source: str, raw: list[dict[str, Any]]) -> list[FeedRecord]:
    out, seen = [], set()
    for i, r in enumerate(raw):
        if not isinstance(r, dict):
            raise FeedError(f"record {i} is not an object")
        rid = str(r.get("id") or "").strip()
        if not rid or rid in seen:
            raise FeedError(f"record {i} needs a unique 'id'")
        if r.get("type") not in ENTITY_TYPES or not str(r.get("name") or "").strip():
            raise FeedError(f"record {rid}: 'type' must be one of {', '.join(ENTITY_TYPES)} and 'name' is required")
        for rel in r.get("relations") or []:
            target = rel.get("target") or {}
            if rel.get("type") not in RELATION_LABELS or target.get("type") not in ENTITY_TYPES \
                    or not str(target.get("name") or "").strip():
                raise FeedError(f"record {rid}: each relation needs a known 'type' and a 'target' with type and name")
        seen.add(rid)
        observed = r.get("observed_at")
        try:
            observed_at = datetime.fromisoformat(str(observed).replace("Z", "+00:00")) if observed else None
        except ValueError as exc:
            raise FeedError(f"record {rid}: observed_at is not an ISO date") from exc
        out.append(FeedRecord(new_id(), source, rid, r, observed_at))
    return out


def load_jsonl(text: str) -> list[dict[str, Any]]:
    rows = []
    for n, line in enumerate(text.splitlines(), start=1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise FeedError(f"line {n} is not valid JSON") from exc
    return rows


def record_sentence(source: str, rec: FeedRecord) -> str:
    r = rec.record
    parts = [f"{source} record {rec.record_id}: {r['name']} ({r['type']})"]
    ids = ", ".join(f"{k.upper()} {v}" for k, v in (r.get("identifiers") or {}).items())
    if ids:
        parts.append(ids)
    if r.get("aliases"):
        parts.append("also known as " + ", ".join(r["aliases"]))
    for k, v in (r.get("attributes") or {}).items():
        parts.append(f"{k.replace('_', ' ')}: {v}")
    for rel in r.get("relations") or []:
        parts.append(f"{RELATION_LABELS[rel['type']][0]} {rel['target']['name']}")
    return "; ".join(parts) + "."


def records_to_graph(source: str, records: list[FeedRecord]) -> tuple[list[Mention], list[RelationEvidence]]:
    mentions: list[Mention] = []
    relations: list[RelationEvidence] = []
    src = f"feed:{source}"
    for rec in records:
        r = rec.record
        sentence = record_sentence(source, rec)
        ids = {k.lower(): str(v) for k, v in (r.get("identifiers") or {}).items() if v}
        # The record's own identity joins its name and aliases even when no public identifier is given.
        ids["feed_entity"] = f"{source}:{rec.record_id}"
        attrs = {k: v for k, v in (r.get("attributes") or {}).items()}
        head = Mention(new_id(), r["type"], r["name"], r["name"], sentence=sentence, confidence=0.95, method="feed",
                       identifiers=ids, attributes=attrs, source=src, external_ref=rec.id)
        mentions.append(head)
        for alias in r.get("aliases") or []:
            mentions.append(Mention(new_id(), r["type"], alias, alias, sentence=sentence, confidence=0.9,
                                    method="feed", identifiers=dict(ids), source=src, external_ref=rec.id))
        for rel in r.get("relations") or []:
            t = rel["target"]
            t_ids = {k.lower(): str(v) for k, v in (t.get("identifiers") or {}).items() if v}
            target = Mention(new_id(), t["type"], t["name"], t["name"], sentence=sentence, confidence=0.9,
                             method="feed", identifiers=t_ids, source=src, external_ref=rec.id)
            mentions.append(target)
            relations.append(RelationEvidence(new_id(), head.id, target.id, rel["type"], sentence,
                                              confidence=float(rel.get("confidence", 0.9)), method="feed",
                                              source=src, external_ref=rec.id))
    return mentions, relations
