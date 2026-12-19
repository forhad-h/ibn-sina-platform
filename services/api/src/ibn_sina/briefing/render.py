"""Render a briefing to HTML (screen and print), Markdown, or PDF (HTML + CSS paged media via WeasyPrint)."""

from __future__ import annotations

import base64
import re
from functools import lru_cache
from importlib import resources

from jinja2 import Environment, StrictUndefined
from markupsafe import Markup, escape

from ibn_sina import __version__
from ibn_sina.briefing import classification as cls
from ibn_sina.briefing.models import Briefing


class PdfUnavailable(RuntimeError):
    """WeasyPrint or its system libraries (Pango) are not installed."""


@lru_cache
def _env(autoescape: bool) -> Environment:
    env = Environment(autoescape=autoescape, undefined=StrictUndefined, trim_blocks=False, lstrip_blocks=False,
                      keep_trailing_newline=True)
    env.globals.update(
        portion=cls.portion_mark,
        highest=lambda statements: cls.highest(s.classification for s in statements),
        svg64=lambda svg: base64.b64encode(svg.encode()).decode(),
    )
    return env


def _layout(name: str) -> str:
    return resources.files("ibn_sina.briefing").joinpath("layouts", name).read_text(encoding="utf-8")


def _html_cites(item) -> Markup:
    return Markup("").join(Markup('<a class="cite" href="#src-{0}">[{0}]</a>').format(n) for n in item.citations)


def _md_cites(item) -> str:
    return " " + "".join(f"[{n}]" for n in item.citations) if item.citations else ""


def watermark_text(b: Briefing) -> str:
    return f"{cls.banner(b.classification)} · AI-GENERATED · {b.id[:8]}"


def render_html(b: Briefing, *, requested_classification: str | None = None, signed: bool = False,
                watermark: bool = True) -> str:
    template = _env(True).from_string(_layout("briefing.html.j2"))
    level = cls.level(b.classification)
    return template.render(
        b=b, banner=level.banner, color=level.color, version=__version__,
        watermark=watermark_text(b) if watermark else "", signed=signed,
        requested=bool(requested_classification)
        and cls.level(requested_classification).rank >= max((cls.level(s.classification).rank for s in b.sources),
                                                             default=0),
        cites=_html_cites, chunk_url=lambda src: f"/api/chunks/{escape(src.chunk_id)}",
    )


def render_markdown(b: Briefing) -> str:
    template = _env(False).from_string(_layout("briefing.md.j2"))
    text = template.render(b=b, banner=cls.banner(b.classification), md_cites=_md_cites)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def pdf_available() -> bool:
    try:
        import weasyprint  # noqa: F401
    except (ImportError, OSError):
        return False
    return True


def render_pdf(html: str) -> bytes:
    try:
        from weasyprint import HTML
    except (ImportError, OSError) as exc:
        raise PdfUnavailable(
            "PDF rendering needs WeasyPrint and the Pango libraries (apt install libpango-1.0-0 libpangoft2-1.0-0)."
        ) from exc
    return HTML(string=html, base_url=".").write_pdf()
