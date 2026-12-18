"""Turn uploaded files into text, keeping page boundaries where the format has them.

Phase 1 handles PDF (via pypdf), plain text, Markdown and HTML. The roadmap's Unstructured.io /
Docling extractors can be added behind the same ``extract`` function later.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePath


class UnsupportedFileType(ValueError):
    pass


@dataclass
class Page:
    number: int | None  # 1-based page number, None for formats without pages
    text: str


@dataclass
class Extracted:
    title: str
    mime_type: str
    pages: list[Page]

    @property
    def text(self) -> str:
        return "\n\n".join(p.text for p in self.pages)


_EXT_MIME = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".text": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".html": "text/html",
    ".htm": "text/html",
}


def guess_mime(filename: str, declared: str | None = None) -> str:
    ext = PurePath(filename).suffix.lower()
    if ext in _EXT_MIME:
        return _EXT_MIME[ext]
    if declared and declared in set(_EXT_MIME.values()):
        return declared
    raise UnsupportedFileType(
        f"Unsupported file type for {filename!r}. Supported: PDF, TXT, Markdown, HTML."
    )


def extract(filename: str, data: bytes, mime_type: str | None = None) -> Extracted:
    mime = guess_mime(filename, mime_type)
    stem = PurePath(filename).stem
    if mime == "application/pdf":
        return _extract_pdf(stem, data)
    text = _decode(data)
    if mime == "text/html":
        title, body = _html_to_text(text)
        return Extracted(title=title or stem, mime_type=mime, pages=[Page(None, body)])
    title = _markdown_title(text) if mime == "text/markdown" else None
    return Extracted(title=title or stem, mime_type=mime, pages=[Page(None, normalize(text))])


def normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _unwrap(text: str) -> str:
    """Join PDF layout line breaks inside paragraphs (and words hyphenated across lines)."""
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
    return re.sub(r"(?<!\n)\n(?!\n)", " ", text)


def _markdown_title(text: str) -> str | None:
    m = re.search(r"^#\s+(.+)$", text, flags=re.MULTILINE)
    return m.group(1).strip() if m else None


def _extract_pdf(stem: str, data: bytes) -> Extracted:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [Page(i + 1, _unwrap(normalize(p.extract_text() or ""))) for i, p in enumerate(reader.pages)]
        meta_title = (reader.metadata.title if reader.metadata else None) or ""
    except (PdfReadError, ValueError) as exc:
        raise UnsupportedFileType(f"Could not read PDF: {exc}") from exc
    pages = [p for p in pages if p.text]
    if not pages:
        raise UnsupportedFileType(
            "The PDF has no extractable text (it may be scanned; OCR arrives in a later phase)."
        )
    return Extracted(title=meta_title.strip() or stem, mime_type="application/pdf", pages=pages)


class _TextHTMLParser(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}
    _SKIP = {"script", "style", "noscript", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):  # noqa: D401
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.parts.append(data)


def _html_to_text(html: str) -> tuple[str, str]:
    parser = _TextHTMLParser()
    parser.feed(html)
    return parser.title.strip(), normalize("".join(parser.parts))
