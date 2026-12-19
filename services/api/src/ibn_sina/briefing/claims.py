"""Claim-level citation checking for briefings.

Writers return text with ``[n]`` markers that refer to the passages they were given. This module splits
that text into sentence-level claims, attaches each marker to the claim it follows, and measures how
well each claim's wording is supported by the passages it cites. Sentences without a valid citation are
reported so the generator can drop them: every claim in a finished briefing cites at least one source.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ibn_sina.briefing.dates import blocks
from ibn_sina.text import sentences, terms

_MARKERS = re.compile(r"\[(\s*\d+\s*(?:[,;]\s*\d+\s*)*)\]")
_LEADING_MARKERS = re.compile(r"^((?:\s*\[\s*\d+\s*(?:[,;]\s*\d+\s*)*\])+)\s*")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+")
_EMPHASIS = re.compile(r"(\*\*|__|`)")
NOT_COVERED = "NOT COVERED"


@dataclass
class DraftClaim:
    text: str
    markers: list[int]  # 1-based passage numbers, as written
    paragraph: int


def _paragraphs(text: str) -> list[str]:
    paras: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            paras.append(" ".join(current))
            current.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            flush()
            continue
        if _BULLET.match(stripped):
            flush()
            paras.append(_BULLET.sub("", stripped, count=1))
            continue
        current.append(stripped)
    flush()
    return [_EMPHASIS.sub("", p).strip() for p in paras if p.strip()]


def _marker_numbers(group: str) -> list[int]:
    return [int(n) for n in re.split(r"[,;]", group)]


def split_claims(text: str) -> list[DraftClaim]:
    """Sentence-level claims, each with the markers that follow it (markers that open a sentence belong to
    the sentence before it, as in "... in 2025. [3] The next ...")."""
    if text.strip().upper().startswith(NOT_COVERED):
        return []
    claims: list[DraftClaim] = []
    for pi, para in enumerate(_paragraphs(text)):
        pieces = [p for p in _SENTENCE_SPLIT.split(para) if p.strip()]
        para_claims: list[DraftClaim] = []
        for piece in pieces:
            lead = _LEADING_MARKERS.match(piece)
            if lead and para_claims:
                for g in _MARKERS.findall(lead.group(1)):
                    para_claims[-1].markers.extend(_marker_numbers(g))
                piece = piece[lead.end():]
            if not piece.strip():
                continue
            markers = [n for g in _MARKERS.findall(piece) for n in _marker_numbers(g)]
            body = _MARKERS.sub("", piece)
            body = re.sub(r"\s+([.,;:!?])", r"\1", " ".join(body.split())).strip()
            if body:
                para_claims.append(DraftClaim(body, markers, pi))
        claims.extend(para_claims)
    for c in claims:
        c.markers = list(dict.fromkeys(c.markers))
    return claims


def support(claim: str, passages: list[str]) -> float:
    """Share of the claim's content words that occur in the cited passages (a judge-free faithfulness proxy)."""
    claim_terms = set(terms(claim))
    if not claim_terms:
        return 1.0
    source_terms: set[str] = set()
    for p in passages:
        source_terms.update(terms(p))
    return round(len(claim_terms & source_terms) / len(claim_terms), 4)


def best_sentences(passage: str, claims: list[str], limit: int = 2, max_chars: int = 320) -> str:
    """The passage sentences that best support the claims citing it (one per claim, first claims first),
    in reading order, for a source quote."""
    sents = [s for block in blocks(passage) for s in sentences(_EMPHASIS.sub("", block).replace("*", ""))]
    sent_terms = [set(terms(s)) for s in sents]
    chosen: list[int] = []
    for claim in claims:
        wanted = set(terms(claim))
        if not wanted:
            continue
        scores = [(len(have & wanted) / len(wanted), -i) for i, have in enumerate(sent_terms)]
        score, neg_i = max(scores, default=(0.0, 0))
        if score > 0 and -neg_i not in chosen:
            chosen.append(-neg_i)
        if len(chosen) >= limit:
            break
    quote = " ".join(sents[i] for i in sorted(chosen))
    return quote if len(quote) <= max_chars else quote[: max_chars - 1].rsplit(" ", 1)[0] + "…"
