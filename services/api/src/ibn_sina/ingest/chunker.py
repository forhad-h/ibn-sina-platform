"""Recursive, structure-aware chunking.

Text is split into sentence-sized units that never cross a paragraph or page boundary, then packed
greedily into chunks of about ``chunk_tokens`` with ``overlap_tokens`` of trailing context carried
into the next chunk. Each chunk remembers its page, its character span in the document body and
the nearest Markdown heading, which the citations surface to the user.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ibn_sina.ingest.extract import Page

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[\"'(\[]?[A-Z0-9])")
_HEADING = re.compile(r"^#{1,6}\s+(.+)$")


def approx_tokens(text: str) -> int:
    """Cheap, model-agnostic token estimate (~4 characters per token for English)."""
    return max(1, round(len(text) / 4))


@dataclass
class _Unit:
    text: str
    start: int
    end: int
    page: int | None
    section: str | None
    paragraph_break: bool  # unit starts a new paragraph


@dataclass
class ChunkSpec:
    content: str
    token_count: int
    metadata: dict = field(default_factory=dict)


def chunk_pages(pages: list[Page], chunk_tokens: int = 220, overlap_tokens: int = 40) -> list[ChunkSpec]:
    if overlap_tokens >= chunk_tokens:
        raise ValueError("overlap must be smaller than the chunk size")
    units = list(_units(pages, chunk_tokens))
    chunks: list[ChunkSpec] = []
    current: list[_Unit] = []
    size = 0

    def flush() -> None:
        if current:
            chunks.append(_build(current))

    for unit in units:
        t = approx_tokens(unit.text)
        page_changed = bool(current) and unit.page != current[-1].page
        if current and (size + t > chunk_tokens or page_changed):
            flush()
            carry: list[_Unit] = []
            if not page_changed and overlap_tokens:
                carried = 0
                for prev in reversed(current):
                    pt = approx_tokens(prev.text)
                    if carried + pt > overlap_tokens:
                        break
                    carry.insert(0, prev)
                    carried += pt
            current = carry
            size = sum(approx_tokens(u.text) for u in current)
        current.append(unit)
        size += t
    flush()
    return chunks


def _build(units: list[_Unit]) -> ChunkSpec:
    parts: list[str] = []
    for i, u in enumerate(units):
        if i:
            parts.append("\n\n" if u.paragraph_break else " ")
        parts.append(u.text)
    content = "".join(parts)
    meta: dict = {"start": units[0].start, "end": units[-1].end}
    if units[0].page is not None:
        meta["page"] = units[0].page
    section = units[-1].section or units[0].section
    if section:
        meta["section"] = section
    return ChunkSpec(content=content, token_count=approx_tokens(content), metadata=meta)


def _units(pages: list[Page], chunk_tokens: int):
    offset = 0
    section: str | None = None
    for page in pages:
        text = page.text
        pos = 0
        for para in re.split(r"\n\s*\n", text):
            para_start = text.find(para, pos)
            pos = para_start + len(para)
            stripped = para.strip()
            if not stripped:
                continue
            first_line = stripped.splitlines()[0]
            m = _HEADING.match(first_line)
            if m:
                section = m.group(1).strip()
            first = True
            local = 0
            for sent in _sentences(para, chunk_tokens):
                s_start = para.find(sent, local)
                local = s_start + len(sent)
                abs_start = offset + para_start + s_start
                yield _Unit(
                    text=sent,
                    start=abs_start,
                    end=abs_start + len(sent),
                    page=page.number,
                    section=section,
                    paragraph_break=first,
                )
                first = False
        offset += len(text) + 2  # pages are joined with a blank line in Document.body


def _sentences(paragraph: str, chunk_tokens: int):
    for line_block in _SENTENCE_END.split(paragraph.strip()):
        sent = line_block.strip()
        if not sent:
            continue
        if approx_tokens(sent) <= chunk_tokens:
            yield sent
            continue
        # A single run-on sentence/table row longer than a chunk: split on words.
        words = sent.split(" ")
        buf: list[str] = []
        for w in words:
            if buf and approx_tokens(" ".join([*buf, w])) > chunk_tokens:
                yield " ".join(buf)
                buf = []
            buf.append(w)
        if buf:
            yield " ".join(buf)
