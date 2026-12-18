"""A dependency-free generator for small text PDFs, used by tests and to build the sample PDF.

Run ``python tests/pdfgen.py`` from services/api to regenerate samples/msma-port-access-procedures.pdf.
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(pages: list[str], title: str | None = None, width: int = 92) -> bytes:
    """Build a PDF with one page per string; paragraphs are wrapped to ``width`` characters."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_id = len(objects) + 1 + 2 * len(pages) + 1  # computed below; placeholder fixed after
    page_ids = []
    content_ids = []
    for text in pages:
        lines: list[str] = []
        for para in text.strip().split("\n\n"):
            lines.extend(textwrap.wrap(" ".join(para.split()), width) or [""])
            lines.append("")
        ops = ["BT", "/F1 10 Tf", "14 TL", "50 790 Td"]
        ops += [f"({_esc(line)}) Tj T*" for line in lines]
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        content_ids.append(add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"))
        page_ids.append(add(b""))  # filled once the Pages id is known
    pages_id = add(b"")
    for pid, cid in zip(page_ids, content_ids, strict=True):
        objects[pid - 1] = (
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
            b"/Resources << /Font << /F1 %d 0 R >> >> >>" % (pages_id, cid, font)
        )
    kids = " ".join(f"{p} 0 R" for p in page_ids).encode()
    objects[pages_id - 1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    info = add(b"<< /Title (%s) >>" % _esc(title).encode("latin-1")) if title else None

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    trailer = b"<< /Size %d /Root %d 0 R" % (len(objects) + 1, catalog)
    if info:
        trailer += b" /Info %d 0 R" % info
    out += b"trailer\n" + trailer + b" >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


SAMPLE_PAGES = [
    """MSMA Port Access Procedures

Fictional document for testing. Meridian Strait Maritime Security Authority, Procedure MSMA-PORT-033, issue 4, effective 1 June 2026.

Access passes. Everyone entering the restricted zones of Port Selwyn must hold a valid access pass. Permanent passes are issued to Authority staff and port-operator employees after a background check and are valid for 3 years. Temporary passes are issued to contractors and visitors for a maximum of 14 days.

Applying for a pass. Applications for a permanent pass must be submitted to the Pass Office at least 15 working days before access is needed. Applicants must provide a sponsor letter from their employer and photographic identification.""",
    """Escort rules. Visitors holding a temporary pass must be escorted at all times inside the restricted zones. One escort may accompany at most 4 visitors. Escorts must hold a permanent pass and must have completed the escort briefing within the last 12 months.

Vehicles. Vehicles entering the restricted zones are searched at the North Gate. Delivery vehicles must be booked through the Port Logistics Desk at least 24 hours in advance.

Lost passes. A lost or stolen pass must be reported to the Pass Office within 2 hours of discovery so that it can be cancelled. A replacement permanent pass costs 150 Meridian credits.""",
]


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else (
        Path(__file__).resolve().parents[3] / "samples" / "msma-port-access-procedures.pdf"
    )
    target.write_bytes(make_pdf(SAMPLE_PAGES, title="MSMA Port Access Procedures"))
    print(f"wrote {target}")
