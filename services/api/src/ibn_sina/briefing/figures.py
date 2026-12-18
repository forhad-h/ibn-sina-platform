"""Figures embedded in briefings.

A figure provider looks at a finished briefing and returns zero or more figures as SVG, which the HTML
and PDF renderers embed as images. ``evidence-by-source`` works from the briefing alone. Map and
activity-chart providers need the upstream data lake (al-Idrisi positions, live telemetry) and plug in
here when it exists: register a provider under a new key and name it in a template's ``figures``.
"""

from __future__ import annotations

from collections import Counter
from typing import Protocol
from xml.sax.saxutils import escape

from ibn_sina.briefing.models import Briefing, Figure


class FigureProvider(Protocol):
    key: str

    def build(self, briefing: Briefing) -> list[Figure]: ...


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def bar_chart_svg(rows: list[tuple[str, int]], unit: str) -> str:
    """A horizontal bar chart. Plain SVG, so it needs no plotting library and renders in any browser/PDF."""
    label_w, bar_w, row_h, top = 250, 330, 26, 8
    width = label_w + bar_w + 60
    height = top * 2 + row_h * len(rows)
    peak = max((v for _, v in rows), default=1) or 1
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="DejaVu Sans, Helvetica, Arial, sans-serif" font-size="12">'
    ]
    for i, (label, value) in enumerate(rows):
        y = top + i * row_h
        w = max(2, round(bar_w * value / peak))
        parts.append(f'<text x="{label_w - 8}" y="{y + 17}" text-anchor="end" fill="#2b3541">'
                     f"{escape(_truncate(label, 38))}</text>")
        parts.append(f'<rect x="{label_w}" y="{y + 5}" width="{w}" height="{row_h - 10}" rx="2" fill="#1f5fbf"/>')
        parts.append(f'<text x="{label_w + w + 6}" y="{y + 17}" fill="#2b3541">{value} {escape(unit)}</text>')
    parts.append("</svg>")
    return "".join(parts)


class EvidenceBySource:
    """How many of the briefing's claims each source document supports: shows how concentrated the evidence is."""

    key = "evidence-by-source"

    def build(self, briefing: Briefing) -> list[Figure]:
        counts: Counter[str] = Counter()
        titles: dict[str, str] = {}
        for section in briefing.sections:
            for st in section.statements:
                for doc_id in dict.fromkeys(briefing.source(n).document_id for n in st.citations):
                    counts[doc_id] += 1
        for src in briefing.sources:
            titles.setdefault(src.document_id, src.document_title or src.filename or "Untitled")
        if not counts:
            return []
        rows = [(titles[d], n) for d, n in counts.most_common(8)]
        caption = (f"Claims in this briefing supported by each source document ({sum(counts.values())} "
                   f"claim-document links across {len(counts)} documents).")
        return [Figure(self.key, "Evidence by source", caption, bar_chart_svg(rows, "claims"))]


PROVIDERS: dict[str, FigureProvider] = {p.key: p for p in (EvidenceBySource(),)}


def build_figures(briefing: Briefing, keys: tuple[str, ...]) -> list[Figure]:
    figures: list[Figure] = []
    for key in keys:
        provider = PROVIDERS.get(key)
        if provider is not None:
            figures.extend(provider.build(briefing))
    return figures
