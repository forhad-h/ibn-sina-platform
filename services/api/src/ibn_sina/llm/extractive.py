"""A model-free answerer: picks the passage sentences that best match the question and cites them.

It never invents text, so it is a useful baseline, the default when no model is configured, and a
deterministic generator for tests and CI evals.
"""

from __future__ import annotations

import math

from ibn_sina.llm import Generation
from ibn_sina.models import ChatTurn, ScoredChunk
from ibn_sina.text import sentences, terms

NOT_FOUND = "The documents do not appear to cover this question."

# Words that shape a question but rarely appear in the sentence that answers it.
QUESTION_FILLER = set(terms(
    "how long many much often soon far early late get go goes going count counts counted "
    "need needs required require allowed allow happen happens tell know take takes"
))


class ExtractiveLLM:
    name = "extractive-v1"

    def __init__(self, max_sentences: int = 3, min_overlap: float = 0.34) -> None:
        self.max_sentences = max_sentences
        self.min_overlap = min_overlap

    def answer(self, question: str, passages: list[ScoredChunk], history: list[ChatTurn]) -> Generation:
        q_terms = set(terms(question)) - QUESTION_FILLER or set(terms(question))
        if not q_terms or not passages:
            return Generation(NOT_FOUND, self.name)

        # Rarer question terms (across the retrieved passages) count for more.
        df = {t: sum(1 for p in passages if t in set(terms(p.chunk.content))) for t in q_terms}
        weight = {t: math.log(1 + len(passages) / (1 + df[t])) + 0.1 for t in q_terms}
        total = sum(weight.values())

        candidates: list[tuple[float, int, int, str]] = []
        for pi, p in enumerate(passages):
            for si, sent in enumerate(_body_sentences(p.chunk.content)):
                s_terms = set(terms(sent))
                hit = sum(weight[t] for t in q_terms & s_terms)
                coverage = hit / total
                if coverage < self.min_overlap or len(s_terms) < 4:
                    continue
                # Favour coverage, then passage rank, then shorter sentences.
                score = coverage + 0.05 / (1 + pi) - 0.001 * len(s_terms)
                candidates.append((score, pi, si, sent))

        if not candidates:
            return Generation(NOT_FOUND, self.name)

        candidates.sort(reverse=True)
        # Supporting sentences must be nearly as relevant as the best one.
        floor = candidates[0][0] * 0.75
        candidates = [c for c in candidates if c[0] >= floor]
        chosen: list[tuple[int, int, str]] = []
        seen: set[str] = set()
        for _, pi, si, sent in candidates:
            key = " ".join(terms(sent))
            if key in seen:
                continue
            seen.add(key)
            chosen.append((pi, si, sent))
            if len(chosen) == self.max_sentences:
                break
        # Keep the best sentence first, then present the rest in reading order.
        head, rest = chosen[0], sorted(chosen[1:], key=lambda c: (c[0], c[1]))
        parts = [f"{_strip_heading(sent)} [{pi + 1}]" for pi, _, sent in [head, *rest]]
        return Generation(" ".join(parts), self.name)


def _body_sentences(content: str) -> list[str]:
    """Sentences of a chunk: Markdown headings dropped, list items kept apart, wrapped lines joined."""
    segments: list[str] = []
    current: list[str] = []
    for line in content.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line[:1] in "-*•":
            if current:
                segments.append(" ".join(current))
                current = []
            if line[:1] in "-*•":
                segments.append(line.lstrip("-*• ").strip())
            continue
        current.append(line)
    if current:
        segments.append(" ".join(current))
    return [s for seg in segments for s in sentences(seg)]


def _strip_heading(sentence: str) -> str:
    s = sentence.lstrip("#").strip()
    return s if s.endswith((".", "!", "?")) else s + "."
