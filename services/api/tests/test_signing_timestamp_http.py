"""The real signing path against a time-stamping authority over HTTP (RFC 3161).

The unit tests in test_signing_chain.py hand the signer a stamper object; this one runs ``scripts/test_tsa.py``,
the authority CI uses, over a socket, so ``IBN_SINA_BRIEFING_TIMESTAMP_URL`` and pyHanko's HTTP client are
exercised end to end.
"""

from __future__ import annotations

import importlib.util
import socket
from io import BytesIO
from pathlib import Path
from threading import Thread

import pytest
from test_signing_chain import PASSWORD, org  # noqa: F401 - org is a fixture

from ibn_sina.briefing.signing import BriefingSigner

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "test_tsa.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("test_tsa", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pdf() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Timestamped briefing"})
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.fixture
def http_tsa(tmp_path):
    """The CI authority on a loopback port, with its root certificate written out."""
    from http.server import ThreadingHTTPServer

    script = _load_script()
    roots = tmp_path / "tsa-roots.pem"
    stamper = script.build(str(roots))
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), script.handler_for(stamper))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}", roots
    finally:
        server.shutdown()
        server.server_close()


def test_the_authority_puts_a_trusted_time_on_a_briefing(org, tmp_path, http_tsa):  # noqa: F811
    url, roots = http_tsa
    trust = tmp_path / "trust.pem"
    trust.write_bytes(roots.read_bytes() + org.root.public_bytes(_pem()))
    signer = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer"), PASSWORD, tmp_path,
                            trust_roots=trust, timestamp_url=url)
    pdf, info = signer.sign(_pdf())
    assert info.timestamped_at, "the authority gave no trusted time"
    result = signer.verify(pdf)
    assert result.authentic, result.detail
    assert result.timestamped_at == info.timestamped_at


def test_a_briefing_is_still_signed_when_the_authority_is_down(org, tmp_path, caplog):  # noqa: F811
    """A time-stamping authority that cannot be reached must not lose the briefing."""
    signer = BriefingSigner(org.signer_p12(tmp_path / "s.p12", "Briefing signer"), PASSWORD, tmp_path,
                            timestamp_url=f"http://127.0.0.1:{_free_port()}")
    pdf, info = signer.sign(_pdf())
    assert info.timestamped_at is None
    assert signer.verify(pdf).authentic
    assert any("time" in r.message.lower() for r in caplog.records), caplog.text


def _pem():
    from cryptography.hazmat.primitives import serialization

    return serialization.Encoding.PEM
