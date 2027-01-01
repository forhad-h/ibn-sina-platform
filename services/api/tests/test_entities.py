"""Phase 3: entity extraction, resolution, the graph, dossiers and graph retrieval (in-memory store)."""

import json
from types import SimpleNamespace as NS

import httpx
import pytest
from conftest import REPO, SAMPLES, ingest_samples, memory_settings

from ibn_sina.entities.export import to_cypher, to_graphml, to_json
from ibn_sina.entities.extract import AnthropicExtractor, GlinerDetector, ModelAssistedExtractor, SpacyDetector
from ibn_sina.entities.linker import WikidataLinker
from ibn_sina.entities.models import Entity, Mention, Override
from ibn_sina.entities.normalize import acronym_matches, imo_valid, jaro_winkler, normalize_name
from ibn_sina.entities.resolve import Resolver
from ibn_sina.entities.rules import attach_attributes, extract_candidates, extract_relations
from ibn_sina.eval.entities import load_entity_dataset, run_entity_eval
from ibn_sina.models import Chunk, Document, new_id
from ibn_sina.services import build_services

ENTITY_DATASET = REPO / "eval" / "datasets" / "msma-entities.jsonl"


@pytest.fixture(scope="module")
def graph():
    svc = build_services(memory_settings())
    ingest_samples(svc)
    yield svc
    svc.close()


def _one(svc, query, etype=None):
    items, _ = svc.entities.search(query, etype, 1)
    assert items, query
    return items[0]


# Normalisation -----------------------------------------------------------------------------------------------
def test_normalisation_and_identifiers():
    assert normalize_name("MV KESTREL DAWN", "vessel") == "kestrel dawn"
    assert normalize_name("Varrow Shipping Ltd.", "organization") == "varrow shipping"
    assert normalize_name("Greyfen Marine S.A.", "organization") == "greyfen marine"
    assert normalize_name("Lieutenant Commander Ilse Marrow", "person") == "ilse marrow"
    assert imo_valid("9481738") and not imo_valid("9481736")
    assert acronym_matches("MSMA", "meridian strait maritime security authority")
    assert not acronym_matches("AIS", "meridian strait maritime security authority")
    assert jaro_winkler("martha", "marhta") > 0.95


# Rules -------------------------------------------------------------------------------------------------------
def test_rules_find_typed_names_identifiers_and_relations():
    text = ("On 1 March the crude oil tanker MV Kestrel Dawn (IMO 9481738, MMSI 538009112) went dark. "
            "MV Kestrel Dawn is owned by Varrow Shipping Ltd and flies the flag of Kelmara. "
            "Her master is Captain Anton Brask. The Meridian Strait Maritime Security Authority (MSMA) said "
            "nothing. Mira Talvik, chief executive of Varrow Shipping, spoke at Port Selwyn.")
    units, cands = extract_candidates(text)
    attach_attributes(text, units, cands)
    got = {(c.entity_type, c.name) for c in cands}
    assert {("vessel", "Kestrel Dawn"), ("organization", "Varrow Shipping Ltd"), ("location", "Kelmara"),
            ("person", "Anton Brask"), ("organization", "MSMA"), ("person", "Mira Talvik"),
            ("location", "Port Selwyn")} <= got
    kd = next(c for c in cands if c.name == "Kestrel Dawn" and c.identifiers)
    assert kd.identifiers == {"imo": "9481738", "mmsi": "538009112"}
    assert kd.attributes["vessel_class"] == "crude oil tanker"
    msma = next(c for c in cands if c.name == "MSMA")
    assert msma.attributes["acronym_of"] == "Meridian Strait Maritime Security Authority"
    rels = {(cands[r.subject].name, r.relation_type, cands[r.object].name)
            for r in extract_relations(text, units, cands, co_mentions=False)}
    assert ("Kestrel Dawn", "owned_by", "Varrow Shipping Ltd") in rels
    assert ("Kestrel Dawn", "flag_state", "Kelmara") in rels
    assert ("Anton Brask", "commands", "Kestrel Dawn") in rels  # "Her master is ..." refers back to the vessel
    assert ("Mira Talvik", "leads", "Varrow Shipping") in rels


def test_rules_reject_a_bad_imo_check_digit_and_sentence_starts():
    units, cands = extract_candidates("The tanker Blue Fin (IMO 1234568) left. Coastal radar saw it.")
    blue = next(c for c in cands if c.name == "Blue Fin")
    assert "imo" not in blue.identifiers and blue.attributes["imo_check_failed"] == "1234568"
    assert not any(c.text.startswith(("The", "Coastal")) for c in cands)


# Resolution --------------------------------------------------------------------------------------------------
def _m(text, etype, doc="d1", **kw):
    from ibn_sina.entities.rules import display_name

    return Mention(new_id(), etype, text, display_name(text, etype), document_id=doc, **kw)


def test_resolver_merges_by_identifier_name_acronym_and_surname_but_keeps_namesakes_apart():
    ms = [
        _m("MV Kestrel Dawn", "vessel", identifiers={"imo": "9481738"}),
        _m("NORTHERN GALE", "vessel", "d2", identifiers={"imo": "9481738"},
           attributes={"former_name_of": "Kestrel Dawn"}),
        _m("FV Kestrel", "vessel", "d3"),
        _m("Other Ship", "vessel", "d3", identifiers={"imo": "9372212"}),
        _m("Other Ship", "vessel", "d4", identifiers={"imo": "1234567"}),  # same name, different IMO
        _m("Meridian Strait Maritime Security Authority", "organization"),
        _m("MSMA", "organization", "d2"),
        _m("Captain Anton Brask", "person", attributes={"title": "Captain"}),
        _m("Anna Brask", "person"),
        _m("Captain Brask", "person", attributes={"title": "Captain"}),
        _m("Mira Talvik", "person", "d2"),
        _m("Ms Talvik", "person", "d2", attributes={"title": "Ms"}),
    ]
    ents, assign = Resolver().resolve(ms)
    eid = {m.text: assign[m.id] for m in ms}
    assert eid["MV Kestrel Dawn"] == eid["NORTHERN GALE"] != eid["FV Kestrel"]
    others = [assign[m.id] for m in ms if m.text == "Other Ship"]
    assert others[0] != others[1]  # an IMO conflict blocks a name match
    assert eid["MSMA"] == eid["Meridian Strait Maritime Security Authority"]
    assert eid["Captain Brask"] == eid["Captain Anton Brask"] != eid["Anna Brask"]
    assert eid["Ms Talvik"] == eid["Mira Talvik"]
    kd = next(e for e in ents if e.id == eid["MV Kestrel Dawn"])
    assert kd.canonical_name == "Kestrel Dawn" and kd.aliases == ["NORTHERN GALE"]
    assert any(r["rule"] == "identifier" for r in kd.metadata["resolution"])


def test_resolver_ids_are_stable_and_overrides_win():
    ms = [_m("Varrow Shipping Ltd", "organization"), _m("Varrow Shipping Limited", "organization", "d2"),
          _m("Varow Shiping", "organization", "d3")]
    ents, assign = Resolver().resolve(ms)
    assert len(set(assign.values())) == 1  # the typo is a fuzzy match
    for m in ms:
        m.entity_id = assign[m.id]
    first = assign[ms[0].id]
    split = [Override(new_id(), "organization:varow shiping", "organization:varrow shipping", "different")]
    ents2, assign2 = Resolver().resolve(ms, split, {e.id: e for e in ents})
    assert assign2[ms[0].id] == first and assign2[ms[2].id] != first
    same = [Override(new_id(), "organization:varrow shipping", "organization:acme", "same")]
    ms.append(_m("Acme", "organization", "d5"))
    _, assign3 = Resolver().resolve(ms, same)
    assert assign3[ms[-1].id] == assign3[ms[0].id]


# Service on the sample corpus ---------------------------------------------------------------------------------
def test_sample_corpus_dossier_links_the_tanker_across_four_documents(graph):
    kd = _one(graph, "MV Kestrel Dawn")
    assert kd.canonical_name == "Kestrel Dawn" and kd.document_count == 4
    assert _one(graph, "9481738").id == kd.id and _one(graph, "Northern Gale").id == kd.id
    d = graph.entities.dossier(kd.id)
    facts = {(f["key"], f["value"]) for f in d["facts"]}
    assert ("imo", "9481738") in facts and ("watchlist_status", "listed") in facts
    assert ("former_name", "NORTHERN GALE") in facts
    rels = {(r["label"], r["entity"]["name"]) for r in d["relations"]}
    assert {("owned by", "Varrow Shipping Ltd"), ("commanded by", "Anton Brask"), ("flies the flag of", "Kelmara"),
            ("transferred cargo to", "Sable Horizon")} <= rels
    owner = next(r for r in d["relations"] if r["type"] == "owned_by")
    assert owner["evidence_count"] == 4
    for ev in owner["evidence"]:
        assert ev["document_title"] and ev["chunk_id"] and "Varrow" in ev["sentence"]
    assert [t["date"] for t in d["timeline"]][:1] == ["2026-02-14"]
    assert d["summary"]["grounded"] and "[1]" in d["summary"]["text"]
    assert d["classification"] == "UNCLASSIFIED"


def test_subgraph_path_and_retrieval(graph):
    kd, talvik = _one(graph, "Kestrel Dawn"), _one(graph, "Mira Talvik")
    sub = graph.entities.subgraph(kd.id, depth=2)
    names = {n["name"] for n in sub["nodes"]}
    assert {"Kestrel Dawn", "Varrow Shipping Ltd", "Sable Horizon", "Mira Talvik"} <= names
    path = graph.entities.path(kd.id, talvik.id, include_co_mentions=False)
    assert [(s["source_name"], s["type"], s["target_name"]) for s in path] == [
        ("Kestrel Dawn", "owned_by", "Varrow Shipping Ltd"), ("Mira Talvik", "leads", "Varrow Shipping Ltd")]
    found = [e.canonical_name for e, _ in graph.entities.find_in_text("Who owns the Northern Gale (IMO 9481738)?")]
    assert found == ["Kestrel Dawn"]
    graph_hits = graph.retriever.extra[0].search("Who is the master of the Northern Gale?", 5)
    assert graph_hits and all(graph.store.get_document(h.chunk.document_id).title != "MSMA Vessel Reporting Policy"
                              for h in graph_hits)
    # The authority appears in most documents, so naming it doesn't steer retrieval.
    assert graph.retriever.extra[0].search("What does the MSMA do?", 5) == []


def test_entity_eval_scores_the_sample_set(graph):
    report = run_entity_eval(graph.entities, graph.store, load_entity_dataset(ENTITY_DATASET))
    assert report.metrics["merge_accuracy"] >= 0.9 and report.metrics["evidence_coverage"] == 1.0
    assert report.metrics["relation_recall"] >= 0.85 and report.metrics["entity_precision"] >= 0.85, report.problems


def test_merge_split_feed_and_delete():
    svc = build_services(memory_settings())
    try:
        for name in ("msma-incident-report-ir-2026-017.md", "selwyn-harbour-gazette-2026-03-12.md"):
            svc.ingestor.ingest_bytes(name, (SAMPLES / name).read_bytes())
        ent = svc.entities
        brask, anna = _one(svc, "Anton Brask"), _one(svc, "Anna Brask")
        merged = ent.merge(brask.id, anna.id, "test")
        assert _one(svc, "Anna Brask").id == merged.id == _one(svc, "Anton Brask").id
        parts = ent.split(merged.id, ["Anna Brask"])
        assert len(parts) == 2 and _one(svc, "Anna Brask").id != _one(svc, "Anton Brask").id
        assert [o.decision for o in ent.overrides()] == ["different"]  # the split replaced the merge

        # A registry record joins the tanker by IMO; its evidence is the record.
        records = [{"id": "R-1", "type": "vessel", "name": "KESTREL DAWN", "identifiers": {"imo": "9481738"},
                    "attributes": {"flag": "Kelmara"},
                    "relations": [{"type": "operated_by", "target": {"type": "organization",
                                                                     "name": "Brightwater Ship Management"}}]}]
        out = ent.import_feed("vessel-registry", records)
        assert out["records"] == 1
        kd = _one(svc, "Kestrel Dawn")
        d = ent.dossier(kd.id, summary=False)
        op = next(r for r in d["relations"] if r["type"] == "operated_by")
        assert op["entity"]["name"] == "Brightwater Ship Management"
        rec = svc.entities.graph.get_feed_record(op["evidence"][0]["feed_record_id"])
        assert rec.record_id == "R-1" and d["sources"]["feeds"] == ["feed:vessel-registry"]
        with pytest.raises(ValueError):
            ent.import_feed("bad source!", records)

        gazette = next(x for x in svc.store.list_documents() if "Gazette" in (x.body or "")[:200] or
                       x.title.startswith("Tanker owner"))
        svc.store.delete_document(gazette.id)
        ent.on_document_deleted(gazette.id)
        assert not ent.search("Mira Talvik")[0]
        assert ent.delete_feed("vessel-registry")
        assert not ent.search("Brightwater")[0]
    finally:
        svc.close()


def test_backfill_finds_names_in_documents_ingested_earlier():
    svc = build_services(memory_settings())
    try:
        # The gazette never says "MV" or "IMO" for the Sable Horizon, but the incident report (ingested later) does.
        for name in ("selwyn-harbour-gazette-2026-03-12.md", "msma-incident-report-ir-2026-017.md"):
            svc.ingestor.ingest_bytes(name, (SAMPLES / name).read_bytes())
        sable = _one(svc, "Sable Horizon")
        assert sable.document_count == 2
    finally:
        svc.close()


def test_exports(graph):
    cypher = to_cypher(graph.entities.graph)
    assert "MERGE (e:Entity" in cypher and "SET e:Vessel" in cypher and ":OWNED_BY]" in cypher
    assert "MENTIONED_WITH" not in cypher
    xml = to_graphml(graph.entities.graph)
    assert xml.startswith("<?xml") and "<edge" in xml
    data = json.loads(to_json(graph.entities.graph))
    owned = [e for e in data["edges"] if e["type"] == "owned_by"]
    assert owned and owned[0]["evidence"]


# Optional extractors and the linker, with stand-ins for the models and services ------------------------------
def _doc_and_chunk(text):
    doc = Document(new_id(), "test", "x", "Test", "text/plain", "h", text)
    return doc, Chunk(new_id(), doc.id, 0, text, 50)


def test_claude_extractor_keeps_only_relations_whose_quote_is_in_the_passage():
    text = "The tanker Blue Fin is owned by Harbor Lines Ltd. Captain Ada Moss was seen at Port Kell."
    payload = {"entities": [{"name": "Blue Fin", "type": "vessel", "imo": "", "mmsi": ""},
                            {"name": "Harbor Lines Ltd", "type": "organization", "imo": "", "mmsi": ""},
                            {"name": "Ada Moss", "type": "person", "imo": "", "mmsi": ""}],
               "relations": [{"subject": "Blue Fin", "relation": "owned_by", "object": "Harbor Lines Ltd",
                              "quote": "Blue Fin is owned by Harbor Lines Ltd"},
                             {"subject": "Ada Moss", "relation": "commands", "object": "Blue Fin",
                              "quote": "Captain Ada Moss commands the Blue Fin"}]}
    calls = []

    class Stream:
        def __init__(self, **kw):
            calls.append(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(payload))])

    client = NS(beta=NS(messages=NS(stream=lambda **kw: Stream(**kw))))
    ex = AnthropicExtractor(client=client, co_mentions=False)
    doc, chunk = _doc_and_chunk(text)
    out = ex.extract(doc, [chunk], {})
    req = calls[0]
    assert req["output_config"]["format"]["type"] == "json_schema" and req["fallbacks"] == "default"
    by_id = {m.id: m for m in out.mentions}
    typed = {(by_id[r.subject_mention_id].name, r.relation_type, by_id[r.object_mention_id].name)
             for r in out.relations if r.method == "llm"}
    assert typed == {("Blue Fin", "owned_by", "Harbor Lines Ltd")}
    assert out.dropped_relations == 1  # the invented "commands" quote is not in the passage


def test_model_detectors_add_names_the_rules_miss():
    text = "Analysts met Jonas Albrecht in Vardo before the tanker MV Sea Lark sailed."

    class FakeGliner:
        def predict_entities(self, t, labels, threshold):
            s = t.index("Jonas Albrecht")
            v = t.index("Vardo")
            return [{"start": s, "end": s + 14, "text": "Jonas Albrecht", "label": "person", "score": 0.9},
                    {"start": v, "end": v + 5, "text": "Vardo", "label": "location", "score": 0.8},
                    {"start": t.index("Sea Lark"), "end": t.index("Sea Lark") + 8, "label": "ship", "score": 0.7}]

    doc, chunk = _doc_and_chunk(text)
    out = ModelAssistedExtractor(GlinerDetector(model_obj=FakeGliner())).extract(doc, [chunk], {})
    got = {(m.entity_type, m.name, m.method) for m in out.mentions}
    assert ("person", "Jonas Albrecht", "gliner") in got and ("location", "Vardo", "gliner") in got
    assert ("vessel", "Sea Lark", "gliner:urchade/gliner_multi-v2.1") in got  # the rules' prefixed span wins

    fake_doc = NS(ents=[NS(start_char=text.index("Jonas"), end_char=text.index("Jonas") + 14, label_="PERSON",
                           text="Jonas Albrecht")])
    spans = SpacyDetector(nlp=lambda t: fake_doc).detect(text)
    assert [(c.entity_type, c.text) for c in spans] == [("person", "Jonas Albrecht")]


def test_wikidata_linker_takes_the_best_ranked_candidate_of_the_right_kind():
    def handler(request):
        q = request.url.params["search"]
        results = {"Norway": [{"id": "Q20", "label": "Norway", "description": "country in northern Europe"}],
                   "Mercury": [{"id": "Q308", "label": "Mercury", "description": "planet"},
                               {"id": "Q925", "label": "Mercury", "description": "chemical element"}]}
        return httpx.Response(200, json={"search": results.get(q, [])})

    linker = WikidataLinker(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert linker.link(Entity("1", "Norway", "location")) == "Q20"
    assert linker.link(Entity("2", "Mercury", "organization")) is None
    assert linker.link(Entity("3", "IR-2026-017", "event")) is None  # events are not looked up


def test_wikidata_linker_leaves_a_name_many_people_share_unlinked():
    """Wikidata's ranking says which Springfield people mean; for a person's name it says nothing."""
    def handler(request):
        q = request.url.params["search"]
        results = {
            "Springfield": [{"id": "Q28515", "label": "Springfield", "description": "city in Illinois"},
                            {"id": "Q54089", "label": "Springfield", "description": "city in Missouri"}],
            "Anton Brask": [{"id": "Q1", "label": "Anton Brask", "description": "Danish politician"},
                            {"id": "Q2", "label": "Anton Brask", "description": "Norwegian footballer"}],
            "Ingrid Solheim": [{"id": "Q3", "label": "Ingrid Solheim", "description": "Norwegian diplomat"}],
        }
        return httpx.Response(200, json={"search": results.get(q, [])})

    linker = WikidataLinker(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert linker.link(Entity("1", "Springfield", "location")) == "Q28515"  # the better-known one
    assert linker.link(Entity("2", "Anton Brask", "person")) is None  # two people of that name
    assert linker.link(Entity("3", "Ingrid Solheim", "person")) == "Q3"  # only one


def test_model_spans_keep_corpus_types_and_skip_identifiers_and_generic_words():
    text = ("MV Kestrel Dawn (IMO 9372212) left port. Later the Kestrel Dawn met Vessels near Coastal waters. "
            "AIS showed an engine failure. Jonas Albrecht reported it.")

    class Noisy:
        def predict_entities(self, t, labels, threshold):
            def at(name, label):
                s = t.index(name, t.index("Later") if name == "Kestrel Dawn" else 0)
                return {"start": s, "end": s + len(name), "text": name, "label": label, "score": 0.9}
            return [at("Kestrel Dawn", "person"), at("IMO 9372212", "ship"), at("Vessels", "ship"),
                    at("Coastal", "organization"), at("AIS", "organization"), at("engine failure", "event"),
                    at("Jonas Albrecht", "person")]

    doc, chunk = _doc_and_chunk(text)
    out = ModelAssistedExtractor(GlinerDetector(model_obj=Noisy())).extract(doc, [chunk], {})
    got = {(m.entity_type, m.name) for m in out.mentions}
    assert ("person", "Jonas Albrecht") in got  # a real name the model adds
    assert ("person", "Kestrel Dawn") not in got and ("vessel", "Kestrel Dawn") in got
    names = {m.name for m in out.mentions}
    assert not names & {"IMO 9372212", "Vessels", "Coastal", "AIS", "engine failure"}


def test_wikidata_linker_waits_and_tries_again_when_asked_to(monkeypatch):
    """Wikidata answers 429 while it wants us to slow down; a name lookup should not be lost."""
    import ibn_sina.entities.linker as linker_module

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("user-agent"))
        if len(seen) < 3:
            return httpx.Response(429, headers={"retry-after": "0"}, json={})
        return httpx.Response(200, json={"search": [
            {"id": "Q842", "label": "Oman", "description": "country in Western Asia"}]})

    waits: list[float] = []
    # time.sleep is the real module's, so monkeypatch puts it back: the suite has slept for real since
    monkeypatch.setattr(linker_module.time, "sleep", waits.append)
    linker = WikidataLinker(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert linker.link(Entity("1", "Oman", "location")) == "Q842"
    assert len(seen) == 3 and waits == [0.0, 0.0]
    assert "ibn-sina" in seen[0] and "github.com" in seen[0], "wikidata.org is told who is asking"


def test_wikidata_linker_gives_up_after_the_last_try():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, json={})

    linker = WikidataLinker(client=httpx.Client(transport=httpx.MockTransport(handler)), attempts=2, backoff=0)
    with pytest.raises(httpx.HTTPStatusError):
        linker.link(Entity("1", "Oman", "location"))
    assert len(calls) == 2


def test_an_analyst_corrects_a_wikidata_link_and_the_linker_leaves_it_alone():
    """A wrong link is the analyst's to put right, and the correction outlives a rebuild."""
    looked_up: list[str] = []

    class Linker:
        def link(self, entity):
            looked_up.append(entity.canonical_name)
            return "Q999999"  # the wrong item, every time

    svc = build_services(memory_settings())
    try:
        name = "msma-incident-report-ir-2026-017.md"
        svc.ingestor.ingest_bytes(name, (SAMPLES / name).read_bytes())
        ent = svc.entities
        ent.linker = Linker()
        ent.resolve()
        kd = _one(svc, "Kestrel Dawn")
        assert kd.wikidata_id == "Q999999" and looked_up

        fixed = ent.set_link(kd.id, "Q842", "that item is a different ship")
        assert fixed.wikidata_id == "Q842" and fixed.identifiers["wikidata"] == ["Q842"]
        assert [(c.wikidata_id, c.note) for c in ent.link_overrides()] == [("Q842", "that item is a different ship")]

        looked_up.clear()
        ent.rebuild()
        assert _one(svc, "Kestrel Dawn").wikidata_id == "Q842"  # survives a rebuild
        assert "Kestrel Dawn" not in looked_up, "the linker should not look up a name the analyst has decided"

        # "none of them" is a decision too, and dropping it lets the linker look again
        ent.set_link(kd.id, None, "fictional vessel")
        after = _one(svc, "Kestrel Dawn")
        assert after.wikidata_id is None and "wikidata" not in after.identifiers
        ent.delete_link_override(ent.link_overrides()[0].id)
        assert _one(svc, "Kestrel Dawn").wikidata_id == "Q999999"
        assert ent.link_overrides() == []

        with pytest.raises(ValueError):
            ent.set_link(kd.id, "not-an-item")
    finally:
        svc.close()
