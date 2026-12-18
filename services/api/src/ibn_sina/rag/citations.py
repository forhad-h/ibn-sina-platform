"""Citation tracking: map [n] markers in an answer back to the passages (chunks) that support it."""

from __future__ import annotations

import re

from ibn_sina.models import Citation, ScoredChunk

_MARKER_GROUP = re.compile(r"\[(\s*\d+\s*(?:[,;]\s*\d+\s*)*)\]")


def _snippet(text: str, limit: int = 280) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def resolve(text: str, passages: list[ScoredChunk]) -> tuple[str, list[Citation]]:
    """Return the answer with out-of-range markers removed and the citations it actually uses.

    Markers keep their passage numbers so the UI can line them up with the passage list; each cited
    passage appears once in the citation list, in order of first use.
    """
    used: list[int] = []

    def fix(match: re.Match) -> str:
        nums = [int(n) for n in re.split(r"[,;]", match.group(1))]
        valid = [n for n in nums if 1 <= n <= len(passages)]
        for n in valid:
            if n not in used:
                used.append(n)
        return "".join(f"[{n}]" for n in dict.fromkeys(valid))

    cleaned = _MARKER_GROUP.sub(fix, text)
    cleaned = re.sub(r"[ \t]+([.,;:])", r"\1", cleaned).strip()
    citations = []
    for n in used:
        p = passages[n - 1]
        citations.append(
            Citation(
                marker=n,
                chunk_id=p.chunk.id,
                document_id=p.chunk.document_id,
                document_title=p.document_title,
                chunk_index=p.chunk.chunk_index,
                page=p.chunk.metadata.get("page"),
                snippet=_snippet(p.chunk.content),
                score=p.score,
            )
        )
    return cleaned, citations
