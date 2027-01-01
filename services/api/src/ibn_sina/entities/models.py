"""Data types for Phase 3: entity mentions, relation evidence, resolved entities and analyst overrides.

The graph is built in two layers. *Mentions* and *relation evidence* are what extraction found, each tied to
the passage (chunk) or upstream feed record it came from. *Entities* are clusters of mentions made by entity
resolution. Entity-level edges are never stored on their own: they are the relation evidence grouped by the
entities its two mentions resolved to, so every edge can always show the sentences that support it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

PERSON, ORGANIZATION, VESSEL, AIRCRAFT, LOCATION, EVENT = (
    "person", "organization", "vessel", "aircraft", "location", "event",
)
ENTITY_TYPES = (PERSON, ORGANIZATION, VESSEL, AIRCRAFT, LOCATION, EVENT)

# Relation vocabulary: type -> (label reading subject -> object, label reading object -> subject).
RELATION_LABELS: dict[str, tuple[str, str]] = {
    "owned_by": ("owned by", "owns"),
    "operated_by": ("operated by", "operates"),
    "flag_state": ("flies the flag of", "flag state of"),
    "commands": ("commands", "commanded by"),
    "leads": ("leads", "led by"),
    "works_for": ("works for", "employs"),
    "located_in": ("located in", "location of"),
    "visited": ("visited", "visited by"),
    "transferred_cargo_to": ("transferred cargo to", "received cargo from"),
    "alongside": ("was alongside", "was alongside"),
    "operates_asset": ("operates", "operated by"),
    "mentioned_with": ("mentioned with", "mentioned with"),
}
CO_MENTION = "mentioned_with"
SYMMETRIC = {"alongside", CO_MENTION}


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class Mention:
    """One occurrence of a name in a passage, or one entity named in an upstream feed record."""

    id: str
    entity_type: str
    text: str  # the surface form as written ("MV Kestrel Dawn", "Ms Talvik")
    name: str  # the name with titles and vessel prefixes removed ("Kestrel Dawn", "Talvik")
    document_id: str | None = None
    chunk_id: str | None = None
    start: int | None = None  # character offsets within the chunk
    end: int | None = None
    sentence: str = ""  # the sentence (or list item / feed record line) it occurs in
    confidence: float = 0.8
    method: str = "rules"  # 'rules', 'gliner', 'spacy', 'llm', 'gazetteer', 'feed'
    identifiers: dict[str, str] = field(default_factory=dict)  # {'imo': '9481738', 'mmsi': ...}
    attributes: dict[str, Any] = field(default_factory=dict)  # {'title': 'Captain', 'status': 'listed', ...}
    source: str = "document"  # 'document' or 'feed:<name>'
    external_ref: str | None = None  # feed record id for feed mentions
    entity_id: str | None = None
    # Filled in by the store when mentions are read back for display.
    document_title: str | None = None
    page: int | None = None

    @property
    def key(self) -> str:
        from ibn_sina.entities.normalize import name_key

        return name_key(self.name, self.entity_type)


@dataclass
class RelationEvidence:
    """A sentence (or feed record) that states a relation between two mentions."""

    id: str
    subject_mention_id: str
    object_mention_id: str
    relation_type: str
    sentence: str
    document_id: str | None = None
    chunk_id: str | None = None
    confidence: float = 0.7
    method: str = "rules"
    source: str = "document"
    external_ref: str | None = None


@dataclass
class Entity:
    id: str
    canonical_name: str
    entity_type: str
    aliases: list[str] = field(default_factory=list)
    identifiers: dict[str, list[str]] = field(default_factory=dict)
    wikidata_id: str | None = None
    mention_count: int = 0
    document_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)  # resolution reasons, confidence, ambiguity notes
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.canonical_name, "type": self.entity_type, "aliases": self.aliases,
            "identifiers": self.identifiers, "wikidata_id": self.wikidata_id,
            "mention_count": self.mention_count, "document_count": self.document_count,
            "resolution": self.metadata.get("resolution", []),
            "wikidata_by_analyst": bool(self.metadata.get("wikidata_by_analyst")),
            "confidence": self.metadata.get("confidence"),
        }


@dataclass
class Override:
    """An analyst's decision that two names refer to the same entity, or to different ones.

    Keys are normalised name keys (``vessel:kestrel dawn``) so a decision survives re-extraction and rebuilds.
    """

    id: str
    key_a: str
    key_b: str
    decision: str  # 'same' | 'different'
    note: str = ""
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class LinkOverride:
    """An analyst's decision about which Wikidata item an entity is, or that it is none of them.

    Keyed by a normalised name key, like :class:`Override`, so the decision survives re-extraction and rebuilds.
    ``wikidata_id`` of ``None`` means "this name has no item", which also stops the linker looking again.
    """

    id: str
    key: str
    wikidata_id: str | None
    note: str = ""
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class FeedRecord:
    """A record from an upstream feed (vessel registry, sanctions list, AIS summary, OSINT event)."""

    id: str
    source: str
    record_id: str
    record: dict[str, Any]
    observed_at: datetime | None = None
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class Edge:
    """An entity-level relation: relation evidence grouped by the entities its mentions resolved to."""

    source_id: str
    target_id: str
    relation_type: str
    evidence_count: int
    confidence: float
    document_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        label, inverse = RELATION_LABELS.get(self.relation_type, (self.relation_type, self.relation_type))
        return {"source": self.source_id, "target": self.target_id, "type": self.relation_type, "label": label,
                "inverse_label": inverse, "evidence_count": self.evidence_count,
                "confidence": round(self.confidence, 3), "documents": len(set(self.document_ids))}
