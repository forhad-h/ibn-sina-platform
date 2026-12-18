import pytest
from conftest import SAMPLES
from pdfgen import make_pdf

from ibn_sina.ingest.chunker import approx_tokens, chunk_pages
from ibn_sina.ingest.extract import Page, UnsupportedFileType, extract


def test_markdown_title_and_text():
    ex = extract("note.md", b"# Harbour Rules\n\nShips must report.\n")
    assert ex.title == "Harbour Rules"
    assert "Ships must report." in ex.text


def test_html_skips_scripts_and_uses_title():
    html = b"<html><head><title>Rules</title><script>var x=1</script></head><body><p>Hello there.</p></body></html>"
    ex = extract("r.html", html)
    assert ex.title == "Rules"
    assert "Hello there." in ex.text and "var x" not in ex.text


def test_pdf_pages_are_numbered_and_unwrapped():
    data = make_pdf(["First page talks about " + "harbour " * 30, "Second page."], title="Doc")
    ex = extract("d.pdf", data)
    assert [p.number for p in ex.pages] == [1, 2]
    assert "\n" not in ex.pages[0].text.strip()


def test_sample_pdf_extracts():
    ex = extract("p.pdf", (SAMPLES / "msma-port-access-procedures.pdf").read_bytes())
    assert ex.title == "MSMA Port Access Procedures"
    assert "at most 4 visitors" in ex.text


def test_unsupported_type_is_rejected():
    with pytest.raises(UnsupportedFileType):
        extract("image.png", b"\x89PNG\r\n\x1a\n")


def test_chunks_respect_budget_and_keep_pages():
    text = " ".join(f"Sentence number {i} says something about the port." for i in range(200))
    specs = chunk_pages([Page(1, text), Page(2, "A short final page.")], chunk_tokens=100, overlap_tokens=20)
    assert len(specs) > 5
    assert all(s.token_count <= 120 for s in specs)
    assert specs[-1].metadata["page"] == 2
    # Consecutive chunks on the same page overlap.
    assert specs[0].content.split(". ")[-1][:20] in specs[1].content
    assert approx_tokens("abcd" * 10) == 10


def test_duplicate_upload_is_not_reindexed(services):
    data = (SAMPLES / "msma-vessel-reporting-policy.md").read_bytes()
    first = services.ingestor.ingest_bytes("v.md", data)
    second = services.ingestor.ingest_bytes("v-copy.md", data)
    assert first.created and not second.created
    assert second.document.id == first.document.id
    assert len(services.store.list_documents()) == 1
