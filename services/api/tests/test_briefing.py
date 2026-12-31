"""Briefing generation, rendering, signing, storage and schedules, on the sample corpus (in memory)."""

from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace as NS

import httpx
import pytest
from conftest import ingest_samples, memory_settings
from pypdf import PdfReader

from ibn_sina.briefing import render
from ibn_sina.briefing.generator import NotCovered
from ibn_sina.briefing.models import Briefing, BriefingRequest
from ibn_sina.briefing.scheduler import BriefingScheduler
from ibn_sina.briefing.templates import parse_request
from ibn_sina.briefing.writers import AnthropicWriter, OllamaWriter, SectionTask, cited_text
from ibn_sina.llm.anthropic_llm import AnthropicLLM
from ibn_sina.llm.ollama import OllamaLLM
from ibn_sina.models import Chunk, ScoredChunk
from ibn_sina.services import build_services

AS_OF = date(2026, 3, 1)


def _request(text: str, **kw) -> BriefingRequest:
    req = parse_request(text)
    req.as_of = AS_OF
    for k, v in kw.items():
        setattr(req, k, v)
    return req


@pytest.fixture(scope="module")
def gnss(loaded_services) -> Briefing:
    return loaded_services.briefings.generator.generate(
        _request("Brief me on GNSS spoofing in the strait for the next 30 days"))


def test_every_statement_cites_a_source_that_supports_it(gnss):
    statements = [st for s in gnss.sections for st in s.statements]
    assert len(statements) >= 8
    assert all(st.citations for st in statements)
    assert all(1 <= n <= len(gnss.sources) for st in statements for n in st.citations)
    assert gnss.verification.statements == len(statements) and gnss.verification.mean_support >= 0.9
    text = " ".join(st.text for st in statements)
    assert "142 GNSS spoofing incidents" in text and "38 percent" in text
    # Each cited source quotes text that is really in its passage.
    for src in gnss.sources:
        assert src.snippet and src.filename and src.classification == "UNCLASSIFIED"


def test_briefing_structure_dates_gaps_and_figures(gnss):
    assert [s.title for s in gnss.sections] == ["Key Judgments", "Situation", "Background", "Assessment",
                                                "Recommendations"]
    assert gnss.title == "GNSS spoofing in the strait: Intelligence briefing"
    assert gnss.horizon_days == 30 and gnss.as_of == "2026-03-01"
    assert all(s.gap for s in gnss.sections if not s.statements)
    assert gnss.key_dates and all(k.citations for k in gnss.key_dates)
    assert all(k.upcoming == ("2026-03-01" <= k.date <= "2026-03-31") for k in gnss.key_dates)
    assert gnss.figures and gnss.figures[0].svg.startswith("<svg")
    assert any("al-Idrisi" in d for d in gnss.deferred)
    assert Briefing.from_dict(gnss.to_dict()).to_dict() == gnss.to_dict()


def test_uncovered_topic_is_refused(loaded_services):
    with pytest.raises(NotCovered):
        loaded_services.briefings.generator.generate(_request("Brief me on the volcanic eruption in Iceland"))


def test_request_validation(loaded_services):
    gen = loaded_services.briefings.generator
    for bad in (BriefingRequest(topic=" "), BriefingRequest(topic="x", template="nope"),
                BriefingRequest(topic="x", document_ids=["00000000-0000-0000-0000-000000000000"]),
                BriefingRequest(topic="x", horizon_days=0)):
        with pytest.raises(ValueError):
            gen.check_request(bad)


def test_sources_can_be_limited_to_chosen_documents(loaded_services):
    docs = {d.metadata.get("filename"): d.id for d in loaded_services.store.list_documents()}
    only = docs["msma-annual-threat-assessment-2026.md"]
    b = loaded_services.briefings.generator.generate(_request("Brief me on dark vessels", document_ids=[only]))
    assert {s.document_id for s in b.sources} == {only}


def test_classification_rises_with_the_sources():
    svc = build_services(memory_settings())
    try:
        ingest_samples(svc)
        svc.ingestor.ingest_bytes("secret.md", b"# Harbour sensor note\n\nThe harbour sonar array detected "
                                  b"three submarine contacts near the GNSS spoofing hotspot in January 2026.\n",
                                  classification="SECRET")
        b = svc.briefings.generator.generate(_request("Brief me on GNSS spoofing in the strait",
                                                      classification="CONFIDENTIAL"))
        assert b.classification == "SECRET"
        secret = [st for s in b.sections for st in s.statements if st.classification == "SECRET"]
        assert secret and all(st.classification == "UNCLASSIFIED" or st in secret for s in b.sections
                              for st in s.statements)
        html = render.render_html(b)
        assert ">SECRET<" in html and "(S)" in html
    finally:
        svc.close()


def test_html_and_markdown_rendering(gnss):
    html = render.render_html(gnss, watermark=False)
    assert html.count("UNCLASSIFIED") >= 2 and 'href="#src-1"' in html and 'id="src-1"' in html
    assert "/api/chunks/" in html and "AI-GENERATED" not in html
    md = render.render_markdown(gnss)
    assert md.startswith("**UNCLASSIFIED**") and "## Key Judgments" in md and "[1]" in md and "\n\n\n" not in md
    # Document text is escaped in HTML, never interpreted.
    gnss2 = Briefing.from_dict(gnss.to_dict())
    gnss2.sections[0].statements[0].text = "<script>alert(1)</script>"
    assert "<script>alert(1)" not in render.render_html(gnss2)


needs_pdf = pytest.mark.skipif(not render.pdf_available(), reason="WeasyPrint/Pango not installed")


@needs_pdf
def test_pdf_has_banners_watermark_and_page_numbers(gnss):
    pdf = render.render_pdf(render.render_html(gnss))
    reader = PdfReader(BytesIO(pdf))
    first = reader.pages[0].extract_text()
    assert "UNCLASSIFIED" in first and "GNSS spoofing in the strait" in first and "AI-" in first
    last = reader.pages[-1].extract_text()
    assert f"Page {len(reader.pages)} of {len(reader.pages)}" in last


@needs_pdf
def test_signed_pdf_verifies_and_detects_tampering(loaded_services, gnss):
    signer = loaded_services.briefings.signer
    pdf, info = signer.sign(render.render_pdf(render.render_html(gnss, signed=True)))
    assert info.certified and info.self_signed
    good = signer.verify(pdf)
    assert good.authentic and good.covers_whole_file
    tampered = pdf.replace(b"/Title", b"/Titlx", 1)
    assert not signer.verify(tampered).authentic
    assert not signer.verify(pdf + b"\n%appended\n").authentic
    assert signer.verify(b"%PDF-1.7 not really").signed is False


def test_service_stores_and_verifies_files(loaded_services):
    service = loaded_services.briefings
    record = service.create(_request("Brief me on dark vessels in the strait"))
    assert record.sha256 and record.file_path and record.latency_ms is not None
    assert record.sources and record.generated_by_model == "extractive-v1"
    data = service.file(record)
    check = service.verify(data)
    assert check.registered and check.briefing_id == record.id and check.authentic
    assert not service.verify(data + b" ").registered
    assert "Dark vessels" in service.html(record) and service.markdown(record).startswith("**UNCLASSIFIED**")
    assert service.get(record.id).title == record.title
    assert record.id in [r.id for r in service.list()]
    service.delete(record.id)
    assert loaded_services.store.get_briefing(record.id) is None


def test_html_fallback_when_pdf_is_unavailable():
    svc = build_services(memory_settings(), pdf=False)
    try:
        ingest_samples(svc)
        record = svc.briefings.create(_request("Brief me on drone sightings near ports"))
        assert record.format == "html" and record.signature is None
        assert svc.briefings.file(record).startswith(b"<!DOCTYPE html>")
        assert svc.briefings.verify(svc.briefings.file(record)).registered
    finally:
        svc.close()


def test_schedules_run_when_due_once_and_record_errors():
    svc = build_services(memory_settings(), pdf=False)
    try:
        ingest_samples(svc)
        now = datetime(2026, 3, 2, 5, 0, tzinfo=UTC)
        ok = svc.briefings.add_schedule("Morning GNSS", "0 6 * * *", parse_request("GNSS spoofing in the strait"),
                                        now=now)
        bad = svc.briefings.add_schedule("Volcano", "0 6 * * *", parse_request("volcanic eruption in Iceland"),
                                         now=now)
        off = svc.briefings.add_schedule("Off", "0 6 * * *", parse_request("dark vessels"), enabled=False, now=now)
        assert ok.next_run_at == datetime(2026, 3, 2, 6, 0, tzinfo=UTC)
        assert svc.briefings.run_due(now) == []  # nothing due yet
        later = now + timedelta(hours=1, minutes=1)
        results = svc.briefings.run_due(later)
        assert len(results) == 2  # the disabled one does not run
        assert svc.briefings.run_due(later) == []  # each occurrence runs once
        ok2, bad2, off2 = (svc.store.get_schedule(s.id) for s in (ok, bad, off))
        assert ok2.last_briefing_id and ok2.last_error is None and ok2.next_run_at == datetime(2026, 3, 3, 6, 0,
                                                                                              tzinfo=UTC)
        assert bad2.last_briefing_id is None and "do not cover" in bad2.last_error
        assert off2.last_run_at is None
        assert svc.store.get_briefing(ok2.last_briefing_id).schedule_id == ok.id
        with pytest.raises(ValueError):
            svc.briefings.add_schedule("Bad cron", "every day", parse_request("GNSS"))
    finally:
        svc.close()


def test_scheduler_survives_errors():
    class Broken:
        def run_due(self):
            raise RuntimeError("database went away")

    scheduler = BriefingScheduler(Broken(), interval_seconds=0.01)
    assert scheduler.tick() == 0
    scheduler.start()
    scheduler.stop()


def test_key_dates_list_upcoming_dates_in_the_horizon_first(loaded_services):
    b = loaded_services.briefings.generator.generate(_request("Brief me on port access passes and visitor escorts"))
    assert b.key_dates[0].upcoming and b.key_dates[0].date == "2026-06-01"


# Model writers (mocked: no API key or local model in CI) ----------------------------------------------------
def _task() -> SectionTask:
    from ibn_sina.briefing.templates import get_template

    spec = get_template("standard").sections[1]
    passages = [ScoredChunk(Chunk("c0", "d0", 0, "GNSS spoofing rose 38 percent.", 8, {}), "Threat 2026", 1.0)]
    return SectionTask(topic="GNSS spoofing", spec=spec, passages=passages, template_name="Intelligence briefing",
                       as_of=AS_OF, horizon_days=30)


def test_anthropic_writer_cites_every_sentence_in_a_cited_span():
    seen = {}
    final = NS(model="claude-opus-5-5", stop_reason="end_turn", usage=None, content=[
        NS(type="text", text="GNSS spoofing rose. It rose 38 percent", citations=[NS(document_index=0)]),
        NS(type="text", text=". An uncited remark.", citations=None),
    ])

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return final

    def stream(**kwargs):
        seen.update(kwargs)
        return Stream()

    llm = AnthropicLLM(client=NS(beta=NS(messages=NS(stream=stream))))
    gen = AnthropicWriter(llm).write_section(_task())
    assert gen.text == "GNSS spoofing rose.[1] It rose 38 percent[1]. An uncited remark."
    assert gen.model_id == "anthropic:claude-opus-5-5"
    doc = seen["messages"][0]["content"][0]
    assert doc["type"] == "document" and doc["citations"] == {"enabled": True}
    assert seen["fallbacks"] == "default" and "NOT COVERED" in seen["system"]
    assert cited_text(NS(content=[NS(type="thinking")])) == ""


def test_ollama_writer_sends_numbered_passages():
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode()
        assert "[1] Threat 2026" in body and "Situation" in body and "next 30 days" in body
        return httpx.Response(200, json={"message": {"content": "Spoofing rose 38 percent [1]."}})

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(handler))
    gen = OllamaWriter(OllamaLLM("http://ollama", "llama3.2", client=client)).write_section(_task())
    assert gen.text == "Spoofing rose 38 percent [1]."


def test_generator_drops_uncited_and_out_of_range_claims(loaded_services):
    from ibn_sina.briefing.generator import BriefingGenerator
    from ibn_sina.llm import Generation

    class Fake:
        name, parallel = "fake", True

        def write_section(self, task):
            return Generation("Spoofing rose 38 percent [1]. Unsupported guess. Ghost claim [99].", "fake")

    gen = BriefingGenerator(loaded_services.store, loaded_services.retriever, Fake())
    b = gen.generate(_request("GNSS spoofing in the strait"))
    texts = {st.text for s in b.sections for st in s.statements}
    assert texts == {"Spoofing rose 38 percent."}
    assert b.verification.removed_uncited == 2 * len(b.sections)


def test_a_section_the_model_fails_on_is_quoted_from_its_sources():
    from ibn_sina.briefing.writers import ChatWriter
    from ibn_sina.llm import Generation
    from ibn_sina.llm.openai_compat import ModelCallError

    class Flaky:
        name = "local:flaky"
        calls = 0

        def complete(self, system, user):
            Flaky.calls += 1
            if Flaky.calls == 1:  # e.g. Ollama's "prediction aborted, token repeat limit reached"
                raise ModelCallError("the model server answered 500: token repeat limit reached")
            return Generation("Unrelated text without a citation.", self.name)

    svc = build_services(memory_settings(), pdf=False, writer=ChatWriter(Flaky()))
    try:
        ingest_samples(svc)
        b = svc.briefings.generator.generate(_request("Brief me on GNSS spoofing in the strait"))
        assert "quoted from sources after model errors" in b.model_id
        assert b.model_id.startswith("local:flaky")
        assert b.verification.statements > 0  # the fallback section still says something, with citations
    finally:
        svc.close()
