"""Evaluation for briefing generation (Phase 4), judge-free so it runs in CI.

Each example is a briefing request with the documents a good briefing should draw on and short key facts
it must state. Examples marked ``"answerable": false`` ask about something the corpus doesn't cover; the
generator must refuse rather than produce a briefing. Metrics:

* ``source_precision``   - share of cited sources that come from an expected document
* ``fact_recall``        - share of key facts stated in the briefing (sections and key dates)
* ``section_coverage``   - share of template sections that have at least one statement
* ``citation_coverage``  - share of statements that cite a source (the generator guarantees 1.0)
* ``mean_support``       - mean share of each statement's words found in the passages it cites
* ``briefing_accuracy``  - share of answerable requests whose briefing states every key fact
* ``abstention_accuracy`` - share of uncovered topics where generation was refused
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from ibn_sina.briefing.generator import BriefingGenerator, NotCovered
from ibn_sina.briefing.templates import parse_request

BRIEFING_METRICS = ("source_precision", "fact_recall", "section_coverage", "citation_coverage", "mean_support",
                    "briefing_accuracy", "abstention_accuracy")


@dataclass
class BriefingExample:
    id: str
    request: str
    documents: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    answerable: bool = True
    as_of: str | None = None


@dataclass
class BriefingResult:
    id: str
    request: str
    answerable: bool
    refused: bool
    statements: int
    sections_filled: int
    sections_total: int
    sources_cited: list[str]
    sources_expected: int
    facts_found: list[str]
    facts_missing: list[str]
    mean_support: float
    uncited: int
    passed: bool
    problems: list[str]


@dataclass
class BriefingReport:
    suite: str
    model_id: str
    total: int
    metrics: dict[str, float]
    results: list[BriefingResult]

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{k}={self.metrics[k]:.3f} < {v}" for k, v in thresholds.items() if self.metrics[k] < v]

    def to_dict(self) -> dict:
        return asdict(self)


def load_briefing_dataset(path: str | Path) -> list[BriefingExample]:
    out = []
    for line in Path(path).read_text().splitlines():
        if line.strip():
            out.append(BriefingExample(**json.loads(line)))
    return out


def _norm(text: str) -> str:
    return " ".join(text.lower().replace("\u2011", "-").split())


def run_briefing_eval(generator: BriefingGenerator, examples: list[BriefingExample], suite: str) -> BriefingReport:
    results: list[BriefingResult] = []
    cited_ok = cited_all = 0
    model_id = getattr(generator.writer, "name", "")
    for ex in examples:
        request = parse_request(ex.request)
        if ex.as_of:
            request.as_of = date.fromisoformat(ex.as_of)
        try:
            b = generator.generate(request)
        except NotCovered:
            problems = [] if not ex.answerable else ["refused a covered topic"]
            results.append(BriefingResult(
                id=ex.id, request=ex.request, answerable=ex.answerable, refused=True, statements=0,
                sections_filled=0, sections_total=0, sources_cited=[], sources_expected=len(ex.documents),
                facts_found=[], facts_missing=list(ex.facts), mean_support=0.0, uncited=0,
                passed=not ex.answerable, problems=problems))
            continue
        model_id = b.model_id or model_id
        statements = [st for s in b.sections for st in s.statements]
        text = _norm(" ".join([st.text for st in statements] + [k.text for k in b.key_dates]))
        found = [f for f in ex.facts if _norm(f) in text]
        missing = [f for f in ex.facts if f not in found]
        files = [s.filename or s.document_title for s in b.sources]
        if ex.answerable and ex.documents:
            cited_all += len(files)
            cited_ok += sum(1 for f in files if f in ex.documents)
        uncited = sum(1 for st in statements if not st.citations)
        problems = []
        if not ex.answerable:
            problems.append("produced a briefing on an uncovered topic")
        if missing:
            problems.append(f"missing facts {missing}")
        if uncited:
            problems.append(f"{uncited} uncited statements")
        results.append(BriefingResult(
            id=ex.id, request=ex.request, answerable=ex.answerable, refused=False, statements=len(statements),
            sections_filled=sum(1 for s in b.sections if s.statements), sections_total=len(b.sections),
            sources_cited=files, sources_expected=len(ex.documents), facts_found=found, facts_missing=missing,
            mean_support=b.verification.mean_support, uncited=uncited, passed=not problems, problems=problems))

    answerable = [r for r in results if r.answerable]
    unanswerable = [r for r in results if not r.answerable]
    produced = [r for r in answerable if not r.refused]
    n_facts = sum(len(r.facts_found) + len(r.facts_missing) for r in answerable)
    n_statements = sum(r.statements for r in produced)

    def mean(values: list[float]) -> float:
        return round(sum(values) / len(values), 4) if values else 1.0

    metrics = {
        "source_precision": round(cited_ok / cited_all, 4) if cited_all else 1.0,
        "fact_recall": round(sum(len(r.facts_found) for r in answerable) / n_facts, 4) if n_facts else 1.0,
        "section_coverage": mean([r.sections_filled / r.sections_total for r in produced if r.sections_total]),
        "citation_coverage": round(1 - sum(r.uncited for r in produced) / n_statements, 4) if n_statements else 1.0,
        "mean_support": mean([r.mean_support for r in produced]),
        "briefing_accuracy": mean([1.0 if not r.facts_missing and not r.refused else 0.0 for r in answerable]),
        "abstention_accuracy": mean([1.0 if r.refused else 0.0 for r in unanswerable]),
    }
    return BriefingReport(suite=suite, model_id=model_id, total=len(results), metrics=metrics, results=results)
