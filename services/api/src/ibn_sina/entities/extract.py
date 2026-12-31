"""Entity extractors: turn a document's chunks into mentions and relation evidence.

Every extractor returns the same records, each tied to the chunk and sentence it came from:

* ``rules`` (default): the deterministic extractor in ``rules.py``; needs nothing.
* ``gliner``: GLiNER zero-shot NER finds the names (``pip install 'ibn-sina[ner]'``); the rules still add
  vessel prefixes, identifiers, attributes and relations.
* ``spacy``: a spaCy pipeline finds people, organisations and places; the rules add the rest.
* ``anthropic``: Claude reads each chunk and returns entities and relations as structured JSON. A relation is
  kept only if the sentence Claude quotes as evidence is really in the chunk and both names occur in it, so a
  link the passage doesn't state never reaches the graph.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol

from ibn_sina.entities.models import (
    AIRCRAFT,
    CO_MENTION,
    ENTITY_TYPES,
    EVENT,
    LOCATION,
    ORGANIZATION,
    PERSON,
    RELATION_LABELS,
    VESSEL,
    Mention,
    RelationEvidence,
)
from ibn_sina.entities.normalize import fold
from ibn_sina.entities.rules import (
    LEADING_NOISE,
    Candidate,
    Unit,
    UnitRelation,
    attach_attributes,
    display_name,
    extract_candidates,
    extract_relations,
    learn_names,
    units,
)
from ibn_sina.models import Chunk, Document, new_id
from ibn_sina.security.guards import outbound

log = logging.getLogger(__name__)


@dataclass
class Extraction:
    mentions: list[Mention] = field(default_factory=list)
    relations: list[RelationEvidence] = field(default_factory=list)
    dropped_relations: int = 0  # model relations whose quoted evidence was not found in the passage


class EntityExtractor(Protocol):
    name: str

    def learn(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> dict[str, str]:
        """Names (folded) and types found in the document, to look for again across the corpus."""

    def extract(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> Extraction: ...


class Detector(Protocol):
    """Finds typed name spans in text (a NER model). Offsets are into ``text``."""

    name: str

    def detect(self, text: str) -> list[Candidate]: ...


def _sentence(content: str, unit: Unit) -> str:
    text = unit.text(content)
    text = re.sub(r"[*_`]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _unit_of(unit_list: list[Unit], pos: int) -> int:
    for i, u in enumerate(unit_list):
        if u.start <= pos < u.end:
            return i
    # Before the first unit or between units: the nearest one.
    return min(range(len(unit_list)), key=lambda i: abs(unit_list[i].start - pos)) if unit_list else -1


def to_records(document: Document, chunk: Chunk, unit_list: list[Unit], cands: list[Candidate],
               rels: list[UnitRelation], method: str) -> Extraction:
    content = chunk.content
    mentions: list[Mention] = []
    for c in cands:
        unit = unit_list[c.unit] if 0 <= c.unit < len(unit_list) else None
        mentions.append(Mention(
            id=new_id(), entity_type=c.entity_type, text=content[c.start:c.end], name=c.name,
            document_id=document.id, chunk_id=chunk.id, start=c.start, end=c.end,
            sentence=_sentence(content, unit) if unit else "", confidence=round(c.confidence, 3),
            method=c.method if c.method != "rules" else method, identifiers=dict(c.identifiers),
            attributes=dict(c.attributes), page=chunk.metadata.get("page"),
        ))
    relations: list[RelationEvidence] = []
    seen: set[tuple[str, str, str]] = set()
    for r in rels:
        s, o = mentions[r.subject], mentions[r.object]
        key = (s.id, o.id, r.relation_type)
        if key in seen or s.id == o.id:
            continue
        seen.add(key)
        unit = unit_list[r.unit if r.unit >= 0 else cands[r.object].unit]
        relations.append(RelationEvidence(
            id=new_id(), subject_mention_id=s.id, object_mention_id=o.id, relation_type=r.relation_type,
            sentence=_sentence(content, unit), document_id=document.id, chunk_id=chunk.id,
            confidence=r.confidence, method=method,
        ))
    return Extraction(mentions, relations)


class RuleExtractor:
    name = "rules"

    def __init__(self, co_mentions: bool = True) -> None:
        self.co_mentions = co_mentions

    def candidates(self, content: str, gazetteer: dict[str, str]) -> tuple[list[Unit], list[Candidate]]:
        return extract_candidates(content, gazetteer)

    def learn(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for ch in chunks:
            _, cands = self.candidates(ch.content, gazetteer)
            out.update(learn_names(cands))
        return out

    def extract(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> Extraction:
        # Names this document defines count everywhere in it ("MV Kestrel Dawn" first, "the Kestrel Dawn" later).
        gaz = {**gazetteer, **self.learn(document, chunks, gazetteer)}
        out = Extraction()
        for ch in chunks:
            unit_list, cands = self.candidates(ch.content, gaz)
            attach_attributes(ch.content, unit_list, cands)
            rels = extract_relations(ch.content, unit_list, cands, self.co_mentions)
            part = to_records(document, ch, unit_list, cands, rels, self.name)
            out.mentions += part.mentions
            out.relations += part.relations
        return out


class ModelAssistedExtractor(RuleExtractor):
    """A NER model finds names; the rules keep vessel prefixes, identifiers, attributes and relation cues."""

    def __init__(self, detector: Detector, co_mentions: bool = True) -> None:
        super().__init__(co_mentions)
        self.detector = detector
        self.name = detector.name

    def learn(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> dict[str, str]:
        # The rules' types come first ("MV Kestrel Dawn" is a vessel however a model labels "the Kestrel Dawn");
        # a model's name is only learned when neither the rules nor the corpus typed it already.
        rules: dict[str, str] = {}
        model: dict[str, str] = {}
        for ch in chunks:
            _, rule_cands = extract_candidates(ch.content, gazetteer)
            rules.update(learn_names(rule_cands))
            _, cands = self.candidates(ch.content, gazetteer)
            found = [c for c in cands if c.method not in ("rules", "gazetteer")]
            for name, etype in learn_names(found).items():
                model.setdefault(name, etype)
        return {**{k: v for k, v in model.items() if k not in gazetteer}, **rules}

    def candidates(self, content: str, gazetteer: dict[str, str]) -> tuple[list[Unit], list[Candidate]]:
        unit_list, rule_cands = extract_candidates(content, gazetteer)
        typed = [r for r in rule_cands if r.method != "gazetteer"]
        known = [r for r in rule_cands if r.method == "gazetteer"]
        found = list(typed)
        model: list[Candidate] = []
        for c in self.detector.detect(content):
            if _model_noise(c):
                continue
            if any(r.start < c.end and c.start < r.end for r in typed):
                continue  # the rules' typed span (with its prefix or identifier) wins
            if any(g.start <= c.start and c.end <= g.end and g.entity_type != c.entity_type for g in known):
                continue  # a name the corpus already typed ("MV Kestrel Dawn" earlier) keeps that type
            c.unit = _unit_of(unit_list, c.start)
            if c.unit >= 0:
                model.append(c)
        found += model
        # A gazetteer hit fills any gap the rules and the model left.
        found += [g for g in known if not any(c.start < g.end and g.start < c.end for c in found)]
        return unit_list, sorted(found, key=lambda c: c.start)


# Single words a NER model tags as names that are kinds of thing or technical terms, not names.
GENERIC_WORDS = {
    "authority", "agency", "vessel", "vessels", "ship", "ships", "tanker", "tankers", "incident", "incidents",
    "port", "harbour", "harbor", "district", "company", "navy", "coastguard", "government", "ministry",
    "ais", "gnss", "gps", "osint", "imo", "mmsi", "utc", "eez", "vhf",
}
_IDENTIFIER_SPAN = re.compile(r"^(?:IMO|MMSI)\b|^[\d\s-]+$")


def _model_noise(c: Candidate) -> bool:
    """Model spans that are not names: identifiers ("IMO 9372212"), lower-case phrases ("engine failure"), and a
    single generic word the rules also skip ("Vessels", "Coastal")."""
    text = c.text.strip()
    if not text or not text[0].isupper() or _IDENTIFIER_SPAN.search(text):
        return True
    return len(text.split()) == 1 and (fold(text) in LEADING_NOISE or fold(text) in GENERIC_WORDS)


class GlinerDetector:
    LABELS = {"person": PERSON, "organization": ORGANIZATION, "ship": VESSEL, "aircraft": AIRCRAFT,
              "location": LOCATION, "event": EVENT}

    def __init__(self, model: str = "urchade/gliner_multi-v2.1", threshold: float = 0.5, model_obj: Any = None):
        if model_obj is None:
            try:
                from gliner import GLiNER
            except ImportError as exc:  # pragma: no cover - optional extra
                raise RuntimeError("GLiNER is not installed: pip install 'ibn-sina[ner]'") from exc
            model_obj = GLiNER.from_pretrained(model)
        self._model = model_obj
        self.threshold = threshold
        self.name = f"gliner:{model}"

    def detect(self, text: str) -> list[Candidate]:
        preds = self._model.predict_entities(text, list(self.LABELS), threshold=self.threshold)
        out = []
        for p in preds:
            etype = self.LABELS.get(str(p.get("label", "")).lower())
            if etype:
                out.append(Candidate(int(p["start"]), int(p["end"]), etype, text[p["start"]:p["end"]],
                                     float(p.get("score", 0.7)), method="gliner"))
        return out


class SpacyDetector:
    LABELS = {"PERSON": PERSON, "ORG": ORGANIZATION, "GPE": LOCATION, "LOC": LOCATION, "FAC": LOCATION,
              "EVENT": EVENT}

    def __init__(self, model: str = "en_core_web_sm", nlp: Any = None) -> None:
        if nlp is None:
            try:
                import spacy
            except ImportError as exc:  # pragma: no cover - optional extra
                raise RuntimeError("spaCy is not installed: pip install 'ibn-sina[ner]'") from exc
            nlp = spacy.load(model)
        self._nlp = nlp
        self.name = f"spacy:{model}"

    def detect(self, text: str) -> list[Candidate]:
        doc = self._nlp(text)
        out = []
        for ent in doc.ents:
            etype = self.LABELS.get(ent.label_)
            if etype:
                out.append(Candidate(ent.start_char, ent.end_char, etype, ent.text, 0.7, method="spacy"))
        return out


# --------------------------------------------------------------------------------------------------------------
# Claude.

FALLBACK_BETA = "server-side-fallback-2026-07-01"
LLM_RELATIONS = [r for r in RELATION_LABELS if r != CO_MENTION]
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "type": {"type": "string", "enum": list(ENTITY_TYPES)},
                    "imo": {"type": "string"},
                    "mmsi": {"type": "string"},
                },
                "required": ["name", "type", "imo", "mmsi"],
                "additionalProperties": False,
            },
        },
        "relations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "relation": {"type": "string", "enum": LLM_RELATIONS},
                    "object": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["subject", "relation", "object", "quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["entities", "relations"],
    "additionalProperties": False,
}
EXTRACTION_SYSTEM = """You extract named entities and the relations between them from one passage of an \
intelligence document, for a knowledge graph that analysts rely on.

Entities: people, organizations, vessels, aircraft, locations and named events. Give each name exactly as it \
is written in the passage. Leave out generic references ("the vessel", "the company"). For a vessel, give the \
IMO and MMSI numbers only when the passage states them, otherwise an empty string.

Relations: only those the passage states, never ones you infer from background knowledge. Relation meanings \
(subject -> object): owned_by, operated_by, flag_state (vessel -> country), commands (person -> vessel), \
leads (person -> organization they head), works_for, located_in, visited (vessel or aircraft -> place), \
transferred_cargo_to (vessel -> vessel), alongside (vessel <-> vessel). For each relation, quote the exact \
words from the passage that state it, copied character for character, and use names exactly as they appear in \
the passage. If nothing qualifies, return empty lists."""


class AnthropicExtractor:
    """Claude reads each chunk; quotes are checked against the chunk before a relation is kept."""

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "low", max_tokens: int = 16000,
                 client: Any | None = None, workers: int = 4, co_mentions: bool = True) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client = client
        self.model, self.effort, self.max_tokens, self.workers = model, effort, max_tokens, workers
        self.co_mentions = co_mentions
        self.name = f"anthropic:{model}"
        self._rules = RuleExtractor(co_mentions)

    def _call(self, text: str) -> dict[str, Any]:
        with self._client.beta.messages.stream(
            model=self.model,
            max_tokens=self.max_tokens,
            system=EXTRACTION_SYSTEM,
            messages=[{"role": "user", "content": f"<passage>\n{outbound(text)}\n</passage>"}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA}},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        ) as stream:
            message = stream.get_final_message()
        if getattr(message, "stop_reason", None) in ("refusal", "max_tokens"):
            log.warning("entity extraction stopped: %s", message.stop_reason)
            return {"entities": [], "relations": []}
        text_out = "".join(b.text for b in message.content if getattr(b, "type", None) == "text")
        try:
            data = json.loads(text_out)
        except json.JSONDecodeError:
            log.warning("entity extraction returned invalid JSON")
            return {"entities": [], "relations": []}
        return data if isinstance(data, dict) else {"entities": [], "relations": []}

    def learn(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> dict[str, str]:
        return self._rules.learn(document, chunks, gazetteer)

    def extract(self, document: Document, chunks: list[Chunk], gazetteer: dict[str, str]) -> Extraction:
        with ThreadPoolExecutor(max_workers=max(1, self.workers)) as pool:
            results = list(pool.map(lambda ch: self._call(ch.content), chunks))
        gaz = {**gazetteer, **self.learn(document, chunks, gazetteer)}
        out = Extraction()
        for ch, data in zip(chunks, results, strict=True):
            part = self._chunk_records(document, ch, data, gaz)
            out.mentions += part.mentions
            out.relations += part.relations
            out.dropped_relations += part.dropped_relations
        return out

    def _chunk_records(self, document: Document, ch: Chunk, data: dict[str, Any],
                       gaz: dict[str, str]) -> Extraction:
        content = ch.content
        unit_list, rule_cands = extract_candidates(content, gaz)
        model_cands: list[Candidate] = []
        for ent in data.get("entities", []) or []:
            name, etype = str(ent.get("name", "")).strip(), ent.get("type")
            if len(name) < 2 or etype not in ENTITY_TYPES:
                continue
            ids = {k: str(ent.get(k, "")).strip() for k in ("imo", "mmsi") if str(ent.get(k, "")).strip()}
            for m in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", content, re.I):
                ui = _unit_of(unit_list, m.start())
                if ui < 0:
                    continue
                model_cands.append(Candidate(m.start(), m.end(), etype, m.group(), 0.85, method="llm",
                                             identifiers=dict(ids), unit=ui))
        cands = list(model_cands)
        for rc in rule_cands:  # rules add what the model left out (and the identifiers they parse)
            overlap = [c for c in model_cands if c.start < rc.end and rc.start < c.end]
            if overlap:
                for c in overlap:
                    for k, v in rc.identifiers.items():
                        c.identifiers.setdefault(k, v)
                continue
            cands.append(rc)
        cands.sort(key=lambda c: c.start)
        attach_attributes(content, unit_list, cands)
        rels = extract_relations(content, unit_list, cands, self.co_mentions)
        dropped = 0
        flat = re.sub(r"\s+", " ", content).lower()
        for r in data.get("relations", []) or []:
            quote = re.sub(r"\s+", " ", str(r.get("quote", ""))).strip().lower()
            rtype = r.get("relation")
            if not quote or rtype not in LLM_RELATIONS or quote not in flat:
                dropped += 1
                continue
            si = _find_in_quote(content, cands, str(r.get("subject", "")), quote)
            oi = _find_in_quote(content, cands, str(r.get("object", "")), quote)
            if si is None or oi is None or si == oi:
                dropped += 1
                continue
            rels.append(UnitRelation(si, oi, rtype, 0.85, cands[oi].unit))
        part = to_records(document, ch, unit_list, cands, rels, "llm")
        part.dropped_relations = dropped
        return part


def _find_in_quote(content: str, cands: list[Candidate], name: str, quote: str) -> int | None:
    """The candidate for ``name`` that lies inside the quoted evidence."""
    target = fold(display_name(name, PERSON)) or fold(name)
    flat_index = _flat_positions(content)
    flat = "".join(ch for ch, _ in flat_index).lower()
    pos = flat.find(quote)
    if pos < 0:
        return None
    q_start, q_end = flat_index[pos][1], flat_index[min(pos + len(quote), len(flat_index)) - 1][1] + 1
    for i, c in enumerate(cands):
        if c.start >= q_start - 1 and c.end <= q_end + 1 and (fold(c.name) == target or fold(c.text) == fold(name)
                                                             or target in fold(c.text)):
            return i
    return None


def _flat_positions(content: str) -> list[tuple[str, int]]:
    """Characters of ``content`` with runs of whitespace collapsed to one space, each with its original offset."""
    out: list[tuple[str, int]] = []
    prev_space = False
    for i, ch in enumerate(content):
        if ch.isspace():
            if not prev_space:
                out.append((" ", i))
            prev_space = True
        else:
            out.append((ch, i))
            prev_space = False
    return out


def build_extractor(settings: Any, client: Any | None = None) -> EntityExtractor:
    kind = settings.entity_extractor
    if kind == "rules":
        return RuleExtractor()
    if kind == "gliner":
        return ModelAssistedExtractor(GlinerDetector(settings.gliner_model, settings.gliner_threshold))
    if kind == "spacy":
        return ModelAssistedExtractor(SpacyDetector(settings.spacy_model))
    if kind == "anthropic":
        return AnthropicExtractor(settings.anthropic_model, settings.entity_extraction_effort,
                                  client=client)
    raise ValueError(f"unknown entity extractor {kind!r}")


__all__ = [
    "AnthropicExtractor", "Detector", "EntityExtractor", "Extraction", "GlinerDetector", "ModelAssistedExtractor",
    "RuleExtractor", "SpacyDetector", "build_extractor", "to_records", "units",
]
