"""Data types for Phase 4 briefings. Everything here round-trips through JSON (``to_dict``/``from_dict``),
which is how a briefing's content is stored and re-rendered."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime
from typing import Any


@dataclass
class BriefingRequest:
    topic: str
    template: str = "standard"
    horizon_days: int | None = None  # "for the next 30 days": the period the reader cares about
    document_ids: list[str] | None = None  # restrict sources to these documents
    classification: str | None = None  # minimum classification; the sources can raise it
    title: str | None = None
    as_of: date | None = None  # reference date for the horizon; today (UTC) when empty

    def effective_as_of(self) -> date:
        return self.as_of or datetime.now(UTC).date()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["as_of"] = self.as_of.isoformat() if self.as_of else None
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BriefingRequest:
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in d.items() if k in known}
        if isinstance(data.get("as_of"), str):
            data["as_of"] = date.fromisoformat(data["as_of"])
        return cls(**data)


@dataclass
class Statement:
    """One sentence-level claim and the sources (global numbers) that support it."""

    text: str
    citations: list[int]
    support: float = 0.0  # share of the claim's content words found in the passages it cites
    classification: str = "UNCLASSIFIED"
    paragraph: int = 0


@dataclass
class Section:
    key: str
    title: str
    style: str  # 'bullets' or 'prose'
    statements: list[Statement] = field(default_factory=list)
    gap: str | None = None  # set when the documents had nothing for this section
    classification: str = "UNCLASSIFIED"

    def paragraphs(self) -> list[list[Statement]]:
        groups: dict[int, list[Statement]] = {}
        for s in self.statements:
            groups.setdefault(s.paragraph, []).append(s)
        return [groups[k] for k in sorted(groups)]


@dataclass
class Source:
    number: int
    chunk_id: str
    document_id: str
    document_title: str
    page: int | None
    section: str | None
    snippet: str
    classification: str = "UNCLASSIFIED"
    filename: str | None = None


@dataclass
class KeyDate:
    date: str  # ISO date
    text: str  # the sentence that mentions it
    citations: list[int]
    upcoming: bool = False  # inside the request's horizon


@dataclass
class Figure:
    key: str
    title: str
    caption: str
    svg: str
    kind: str = "chart"


@dataclass
class Verification:
    statements: int = 0  # claims kept in the briefing; every one cites at least one source
    removed_uncited: int = 0  # sentences the writer produced without a valid citation, dropped
    weak_support: int = 0  # kept claims whose wording is only loosely found in their sources
    mean_support: float = 0.0


@dataclass
class Briefing:
    id: str
    title: str
    topic: str
    template: str
    template_name: str
    classification: str
    as_of: str
    horizon_days: int | None
    created_at: str
    model_id: str
    sections: list[Section]
    sources: list[Source]
    key_dates: list[KeyDate] = field(default_factory=list)
    figures: list[Figure] = field(default_factory=list)
    verification: Verification = field(default_factory=Verification)
    deferred: list[str] = field(default_factory=list)  # parts of the template that need upstream data
    reviewed_by: str | None = None  # set when an analyst approved the content (Phase 6 workflows)

    @property
    def gaps(self) -> list[Section]:
        return [s for s in self.sections if s.gap]

    def source(self, number: int) -> Source:
        return self.sources[number - 1]

    def cited_document_ids(self) -> list[str]:
        return list(dict.fromkeys(s.document_id for s in self.sources))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Briefing:
        data = dict(d)
        data["sections"] = [
            Section(**{**s, "statements": [Statement(**st) for st in s.get("statements", [])]})
            for s in d.get("sections", [])
        ]
        data["sources"] = [Source(**s) for s in d.get("sources", [])]
        data["key_dates"] = [KeyDate(**k) for k in d.get("key_dates", [])]
        data["figures"] = [Figure(**f) for f in d.get("figures", [])]
        data["verification"] = Verification(**d.get("verification", {}))
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})
