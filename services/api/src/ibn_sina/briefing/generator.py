"""Briefing generation: retrieve evidence per section, write each section with citations, check every claim,
number the sources across the whole briefing, and add key dates and figures.

Nothing here needs a model: with the extractive writer the whole briefing is built from quoted sentences.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ibn_sina.briefing import classification as cls
from ibn_sina.briefing.claims import best_sentences, split_claims, support
from ibn_sina.briefing.dates import dated_sentences
from ibn_sina.briefing.figures import build_figures
from ibn_sina.briefing.models import (
    Briefing,
    BriefingRequest,
    KeyDate,
    Section,
    Source,
    Statement,
    Verification,
)
from ibn_sina.briefing.templates import SectionSpec, Template, get_template
from ibn_sina.briefing.writers import BriefingWriter, ExtractiveWriter, SectionTask, sentence_key
from ibn_sina.llm import Generation
from ibn_sina.models import Document, ScoredChunk, new_id
from ibn_sina.rag.citations import _snippet
from ibn_sina.retrieval import HybridRetriever
from ibn_sina.store.base import Store

log = logging.getLogger(__name__)

GAP_TEXT = "The documents provided do not cover this."
WEAK_SUPPORT = 0.5
MAX_KEY_DATES = 8


class _DocCache:
    """Per-request document lookups (titles, classification, filename)."""

    def __init__(self, store: Store) -> None:
        self.store, self._docs = store, {}

    def get(self, document_id: str) -> Document | None:
        if document_id not in self._docs:
            self._docs[document_id] = self.store.get_document(document_id)
        return self._docs[document_id]


class NotCovered(ValueError):
    """None of the briefing's sections found supporting evidence in the documents."""


@dataclass
class _Drafted:
    spec: SectionSpec
    passages: list[ScoredChunk]
    generation: Generation


class BriefingGenerator:
    def __init__(self, store: Store, retriever: HybridRetriever, writer: BriefingWriter,
                 summary_passages: int = 8) -> None:
        self.store, self.retriever, self.writer = store, retriever, writer
        self.summary_passages = summary_passages

    # Evidence ----------------------------------------------------------------
    def gather(self, spec: SectionSpec, topic: str, document_ids: list[str] | None) -> list[ScoredChunk]:
        """Run the topic itself and the section's queries, and merge the results (best score per chunk).

        The bare topic keeps the core evidence in every section; the section queries add what is specific
        to it (rules for the background, stated plans for the recommendations, ...)."""
        merged: dict[str, ScoredChunk] = {}
        queries = dict.fromkeys(["{topic}", *spec.queries])
        for q in queries:
            for p in self.retriever.retrieve(q.format(topic=topic), spec.top_k, document_ids):
                if p.chunk.id not in merged or p.score > merged[p.chunk.id].score:
                    merged[p.chunk.id] = p
        return sorted(merged.values(), key=lambda p: p.score, reverse=True)[: spec.top_k]

    # Generation --------------------------------------------------------------
    def check_request(self, request: BriefingRequest) -> None:
        """Raise ValueError for a request that can never succeed (empty topic, unknown template or
        documents, unknown classification is allowed and shown verbatim)."""
        if not request.topic.strip():
            raise ValueError("the briefing topic is empty")
        if request.horizon_days is not None and not 1 <= request.horizon_days <= 3660:
            raise ValueError("horizon_days must be between 1 and 3660")
        get_template(request.template)
        self._check_documents(request.document_ids, _DocCache(self.store))

    def _write(self, t: SectionTask) -> Generation:
        """One section from the configured writer. If its model fails (a server error, a time-out, a model that
        loops until the server stops it), that section is quoted from the passages instead, and says so, rather
        than the whole briefing failing."""
        try:
            return self.writer.write_section(t)
        except Exception as exc:  # noqa: BLE001 - any model failure falls back to quoting the sources
            if isinstance(self.writer, ExtractiveWriter):
                raise
            log.warning("briefing section %r: %s failed (%s); quoting the sources instead",
                        t.spec.title, self.writer.name, exc)
            gen = ExtractiveWriter().write_section(t)
            return Generation(gen.text, f"{gen.model_id} (fallback: {self.writer.name} failed)", gen.usage)

    def generate(self, request: BriefingRequest) -> Briefing:
        self.check_request(request)
        topic = request.topic.strip()
        template = get_template(request.template)
        docs = _DocCache(self.store)
        doc_ids = self._check_documents(request.document_ids, docs)
        as_of = request.effective_as_of()

        body = [s for s in template.sections if not s.summary]
        summary = [s for s in template.sections if s.summary]

        def task(spec: SectionSpec, passages: list[ScoredChunk], **extra) -> SectionTask:
            return SectionTask(topic=topic, spec=spec, passages=passages, template_name=template.name,
                               as_of=as_of, horizon_days=request.horizon_days, **extra)

        evidence = {s.key: self.gather(s, topic, doc_ids) for s in body}
        drafted: dict[str, _Drafted] = {}
        if self.writer.parallel:
            with ThreadPoolExecutor(max_workers=max(1, len(body))) as pool:
                futures = {s.key: pool.submit(self._write, task(s, evidence[s.key])) for s in body}
                for s in body:
                    drafted[s.key] = _Drafted(s, evidence[s.key], futures[s.key].result())
        elif hasattr(self.writer, "write_sections"):
            gens = self.writer.write_sections([task(s, evidence[s.key]) for s in body])
            for s, gen in zip(body, gens, strict=True):
                drafted[s.key] = _Drafted(s, evidence[s.key], gen)
        else:
            used: set[str] = set()
            for s in body:
                gen = self._write(task(s, evidence[s.key], exclude=set(used)))
                drafted[s.key] = _Drafted(s, evidence[s.key], gen)
                used |= {sentence_key(c.text) for c in split_claims(gen.text)}

        for s in summary:
            passages = self._summary_evidence(s, topic, doc_ids, evidence)
            drafts = {d.spec.title: d.generation.text for d in drafted.values()} if self.writer.parallel else {}
            drafted[s.key] = _Drafted(s, passages, self._write(task(s, passages, drafts=drafts)))

        briefing = self._assemble(request, template, [drafted[s.key] for s in template.sections], evidence, docs)
        if not any(s.statements for s in briefing.sections):
            raise NotCovered(f"The documents do not cover {topic!r}.")
        briefing.figures = build_figures(briefing, template.figures)
        briefing.deferred = list(template.deferred)
        return briefing

    def _check_documents(self, document_ids: list[str] | None, docs: _DocCache) -> list[str] | None:
        if document_ids is None:
            return None
        ids = list(dict.fromkeys(document_ids))
        if not ids:
            raise ValueError("document_ids is empty; omit it to use every document")
        missing = [d for d in ids if docs.get(d) is None]
        if missing:
            raise ValueError(f"unknown document(s): {', '.join(missing)}")
        return ids

    def _summary_evidence(self, spec: SectionSpec, topic: str, doc_ids: list[str] | None,
                          evidence: dict[str, list[ScoredChunk]]) -> list[ScoredChunk]:
        """The summary draws on its own queries plus the strongest passages behind every other section."""
        merged: dict[str, ScoredChunk] = {p.chunk.id: p for p in self.gather(spec, topic, doc_ids)}
        for passages in evidence.values():
            for p in passages[:2]:
                merged.setdefault(p.chunk.id, p)
        ranked = sorted(merged.values(), key=lambda p: p.score, reverse=True)
        return ranked[: self.summary_passages]

    # Assembly ----------------------------------------------------------------
    def _assemble(self, request: BriefingRequest, template: Template, drafted: list[_Drafted],
                  evidence: dict[str, list[ScoredChunk]], docs: _DocCache) -> Briefing:
        sources: list[Source] = []
        number_of: dict[str, int] = {}

        def source_number(p: ScoredChunk) -> int:
            if p.chunk.id not in number_of:
                doc = docs.get(p.chunk.document_id)
                sources.append(Source(
                    number=len(sources) + 1, chunk_id=p.chunk.id, document_id=p.chunk.document_id,
                    document_title=p.document_title, page=p.chunk.metadata.get("page"),
                    section=p.chunk.metadata.get("section"), snippet=_snippet(p.chunk.content),
                    classification=cls.normalize(doc.classification if doc else None),
                    filename=(doc.metadata.get("filename") if doc else None),
                ))
                number_of[p.chunk.id] = len(sources)
            return number_of[p.chunk.id]

        verification = Verification()
        supports: list[float] = []
        model_ids: list[str] = []
        sections: list[Section] = []
        for d in drafted:
            model_ids.append(d.generation.model_id)
            section = Section(key=d.spec.key, title=d.spec.title, style=d.spec.style)
            seen_claims: set[str] = set()
            for claim in split_claims(d.generation.text):
                valid = [n for n in claim.markers if 1 <= n <= len(d.passages)]
                if not valid or d.generation.refused:
                    verification.removed_uncited += 1
                    continue
                key = sentence_key(claim.text)
                if key in seen_claims:
                    continue
                seen_claims.add(key)
                cited = [d.passages[n - 1] for n in valid]
                numbers = [source_number(p) for p in cited]
                score = support(claim.text, [p.chunk.content for p in cited])
                supports.append(score)
                verification.weak_support += score < WEAK_SUPPORT
                section.statements.append(Statement(
                    text=claim.text, citations=numbers, support=score, paragraph=claim.paragraph,
                    classification=cls.highest(sources[n - 1].classification for n in numbers),
                ))
            if len(section.statements) > d.spec.max_statements + 2:
                section.statements = section.statements[: d.spec.max_statements + 2]
            if not section.statements:
                section.gap = GAP_TEXT
            section.classification = cls.highest(st.classification for st in section.statements)
            sections.append(section)
        verification.statements = sum(len(s.statements) for s in sections)
        verification.mean_support = round(sum(supports) / len(supports), 4) if supports else 0.0

        key_dates = self._key_dates(request, drafted, {s.chunk_id for s in sources}, source_number)
        _quote_cited_sentences(sources, sections, key_dates, evidence_text={
            p.chunk.id: p.chunk.content for d in drafted for p in d.passages})
        overall = cls.highest([request.classification or cls.DEFAULT, *(s.classification for s in sources)])
        fell_back = sum("(fallback:" in m for m in model_ids)
        model_id = next((m for m in model_ids if m and "(fallback:" not in m), getattr(self.writer, "name", ""))
        if fell_back:
            model_id += f" ({fell_back} section{'s' if fell_back > 1 else ''} quoted from sources after model errors)"
        title = request.title or f"{_headline(request.topic)}: {template.name}"
        return Briefing(
            id=new_id(), title=title, topic=request.topic.strip(), template=template.key,
            template_name=template.name, classification=overall, as_of=request.effective_as_of().isoformat(),
            horizon_days=request.horizon_days, created_at=datetime.now(UTC).isoformat(), model_id=model_id,
            sections=sections, sources=sources, key_dates=key_dates, verification=verification,
        )

    def _key_dates(self, request: BriefingRequest, drafted: list[_Drafted], cited_chunks: set[str],
                   source_number) -> list[KeyDate]:
        """Dated sentences from the passages the briefing cites, each cited. Dates inside the horizon (or
        after the as-of date when there is no horizon) are listed first as upcoming."""
        as_of = request.effective_as_of()
        end = as_of + timedelta(days=request.horizon_days) if request.horizon_days else None
        passages: dict[str, ScoredChunk] = {}
        for d in drafted:
            for p in d.passages:
                if p.chunk.id in cited_chunks:
                    passages.setdefault(p.chunk.id, p)
        found: dict[tuple, KeyDate] = {}
        pending: list[tuple[ScoredChunk, KeyDate]] = []
        for p in passages.values():
            for when, sentence in dated_sentences(p.chunk.content):
                key = (when, sentence_key(sentence))
                if key in found:
                    continue
                upcoming = as_of <= when and (end is None or when <= end)
                kd = KeyDate(date=when.isoformat(), text=sentence, citations=[], upcoming=upcoming)
                found[key] = kd
                pending.append((p, kd))
        ordered = sorted(pending, key=lambda x: (not x[1].upcoming, x[1].date if x[1].upcoming else "",
                                                 "" if x[1].upcoming else _neg(x[1].date)))
        ordered = ordered[:MAX_KEY_DATES]
        for p, kd in ordered:
            kd.citations = [source_number(p)]
        return [kd for _, kd in ordered]


def _quote_cited_sentences(sources: list[Source], sections: list[Section], key_dates: list[KeyDate],
                           evidence_text: dict[str, str]) -> None:
    """Point each source's snippet at the sentences its citing statements rely on, not the chunk's opening."""
    citing: dict[int, list[str]] = {}
    for section in sections:
        for st in section.statements:
            for n in st.citations:
                citing.setdefault(n, []).append(st.text)
    for kd in key_dates:
        for n in kd.citations:
            citing.setdefault(n, []).append(kd.text)
    for src in sources:
        content = evidence_text.get(src.chunk_id)
        claims = citing.get(src.number)
        if content and claims:
            src.snippet = best_sentences(content, claims) or src.snippet


def _neg(iso: str) -> str:
    """Sort key that orders ISO dates newest first."""
    return "".join(chr(ord("9") - ord(c) + ord("0")) if c.isdigit() else c for c in iso)


def _headline(topic: str) -> str:
    return topic[:1].upper() + topic[1:]
