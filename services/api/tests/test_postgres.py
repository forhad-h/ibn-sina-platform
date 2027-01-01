"""Integration tests against a real Postgres with pgvector. Set IBN_SINA_TEST_DATABASE_URL to run them."""

import os
from pathlib import Path

import pytest
from conftest import SAMPLES, memory_settings

from ibn_sina.embeddings import HashEmbedder
from ibn_sina.services import build_services
from ibn_sina.store.base import EmbeddingMismatch

URL = os.environ.get("IBN_SINA_TEST_DATABASE_URL")
pytestmark = [pytest.mark.postgres, pytest.mark.skipif(not URL, reason="IBN_SINA_TEST_DATABASE_URL not set")]


@pytest.fixture
def pg():
    import psycopg

    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS messages, conversations, document_chunks, documents, eval_runs, "
                     "briefings, briefing_schedules, schema_meta, entity_relation_evidence, entity_mentions, "
                     "entity_feed_records, entity_overrides, entities, position_events, anomaly_feedback, "
                     "workflow_events, workflow_runs, audit_log, revoked_tokens, briefing_artifacts CASCADE")
    svc = build_services(memory_settings(store="postgres", database_url=URL))
    yield svc
    svc.close()


def test_ingest_search_chat_and_delete(pg):
    doc = pg.ingestor.ingest_bytes("p.pdf", (SAMPLES / "msma-port-access-procedures.pdf").read_bytes()).document
    pg.ingestor.ingest_bytes("v.md", (SAMPLES / "msma-vessel-reporting-policy.md").read_bytes())
    assert len(pg.store.list_documents()) == 2
    assert pg.store.lexical_search("escort visitors", 3)[0].chunk.document_id == doc.id
    assert pg.store.vector_search(HashEmbedder(512).embed_query("escort visitors"), 3)

    answer = pg.pipeline.ask("How many visitors can one escort accompany?")
    assert answer.grounded and "4 visitors" in answer.text
    messages = pg.store.get_messages(answer.conversation_id)
    assert messages[-1].citations[0]["page"] == 2

    assert pg.store.delete_document(doc.id)
    assert pg.store.get_document(doc.id) is None


def test_embedder_change_is_detected_and_reindex_fixes_it(pg):
    pg.ingestor.ingest_bytes("v.md", (SAMPLES / "msma-vessel-reporting-policy.md").read_bytes())
    other = HashEmbedder(256)
    with pytest.raises(EmbeddingMismatch):
        pg.store.init(other.name, other.dimensions)
    svc = build_services(memory_settings(store="postgres", database_url=URL, hash_dimensions=256),
                         check_schema=False)
    try:
        assert svc.ingestor.reindex() > 0
        svc.store.init(other.name, other.dimensions)
        assert svc.store.lexical_search("dark vessel", 1)
        assert svc.retriever.retrieve("dark vessel", 2)
    finally:
        svc.close()


def test_eval_run_is_recorded(pg):
    rid = pg.store.record_eval_run("suite", "extractive-v1", {"k": 1}, 3, {"answer_accuracy": 1.0})
    assert rid


def test_briefings_and_schedules_in_postgres(pg):
    from datetime import UTC, date, datetime, timedelta

    from ibn_sina.briefing.templates import parse_request

    for f in ("msma-annual-threat-assessment-2026.md", "msma-vessel-reporting-policy.md"):
        pg.ingestor.ingest_bytes(f, (SAMPLES / f).read_bytes())
    threat = next(d.id for d in pg.store.list_documents() if "Threat" in d.title)

    request = parse_request("Brief me on GNSS spoofing in the strait for the next 30 days")
    request.as_of = date(2026, 3, 1)
    record = pg.briefings.create(request)
    stored = pg.store.get_briefing(record.id)
    assert stored.sha256 == record.sha256 and stored.content["verification"]["statements"] >= 4
    assert stored.request["horizon_days"] == 30 and stored.created_at.tzinfo is not None
    assert pg.store.find_briefing_by_sha256(record.sha256).id == record.id
    assert pg.briefings.verify(pg.briefings.file(record)).registered
    assert pg.store.get_briefing("not-a-uuid") is None

    # Scoped retrieval only returns the chosen documents' passages.
    hits = pg.retriever.retrieve("GNSS spoofing", 10, document_ids=[threat])
    assert hits and {h.chunk.document_id for h in hits} == {threat}

    now = datetime(2026, 3, 2, 5, 0, tzinfo=UTC)
    schedule = pg.briefings.add_schedule("GNSS", "0 6 * * *", parse_request("GNSS spoofing in the strait"), now=now)
    later = now + timedelta(hours=2)
    first = pg.store.claim_due_schedules(later, lambda s, t: t + timedelta(days=1))
    assert [s.id for s in first] == [schedule.id]
    assert pg.store.claim_due_schedules(later, lambda s, t: t + timedelta(days=1)) == []
    pg.store.record_schedule_run(schedule.id, later, record.id, None)
    got = pg.store.get_schedule(schedule.id)
    assert got.last_briefing_id == record.id and got.next_run_at == later + timedelta(days=1)
    assert pg.store.update_schedule(schedule.id, enabled=False).enabled is False
    assert pg.store.delete_schedule(schedule.id) and pg.store.list_schedules() == []

    pg.briefings.delete(record.id)
    assert pg.store.list_briefings() == []


def test_entity_graph_in_postgres(pg):
    for name in ("msma-incident-report-ir-2026-017.md", "selwyn-harbour-gazette-2026-03-12.md",
                 "msma-maritime-watchlist-2026-q1.md", "port-selwyn-arrivals-february-2026.html"):
        pg.ingestor.ingest_bytes(name, (SAMPLES / name).read_bytes())
    ent = pg.entities
    kd = ent.search("9481738")[0][0]
    assert kd.canonical_name == "Kestrel Dawn" and kd.document_count == 4 and "Northern Gale" in kd.aliases
    assert ent.search("MV Kestrel Dawn")[0][0].id == kd.id
    d = ent.dossier(kd.id, summary=False)
    owner = next(r for r in d["relations"] if r["type"] == "owned_by")
    assert owner["entity"]["name"].startswith("Varrow") and owner["evidence"][0]["chunk_id"]
    first_id = kd.id

    # Entity IDs survive re-resolution and rebuilds.
    ent.rebuild()
    assert ent.search("Kestrel Dawn")[0][0].id == first_id

    # Analyst decisions and feeds persist in Postgres.
    anton, anna = ent.search("Anton Brask")[0][0], ent.search("Anna Brask")[0][0]
    ent.merge(anton.id, anna.id)
    assert ent.search("Anna Brask")[0][0].id == ent.search("Anton Brask")[0][0].id
    assert len(ent.overrides()) == 1
    ent.delete_override(ent.overrides()[0].id)
    assert ent.search("Anna Brask")[0][0].id != ent.search("Anton Brask")[0][0].id
    ent.set_link(first_id, "Q842", "checked against the registry")
    ent.rebuild()
    assert ent.search("Kestrel Dawn")[0][0].wikidata_id == "Q842"  # the correction is in Postgres
    assert len(ent.link_overrides()) == 1
    ent.delete_link_override(ent.link_overrides()[0].id)
    assert ent.search("Kestrel Dawn")[0][0].wikidata_id is None
    ent.import_feed("registry", [{"id": "R-1", "type": "vessel", "name": "KESTREL DAWN",
                                  "identifiers": {"imo": "9481738"}, "attributes": {"flag": "Kelmara"}}])
    d = ent.dossier(first_id, summary=False)
    assert d["sources"]["feeds"] == ["feed:registry"]
    assert any(f["key"] == "flag" for f in d["facts"])

    # Deleting a document removes what came from it (cascade) and its now-empty entities.
    gazette = next(doc for doc in pg.store.list_documents() if doc.title.startswith("Tanker owner"))
    assert pg.store.delete_document(gazette.id)
    ent.on_document_deleted(gazette.id)
    assert ent.search("Mira Talvik")[0] == []
    assert ent.stats()["entities"] > 10
    assert ent.subgraph(first_id)["nodes"]


def test_positions_and_agent_in_postgres(pg):
    from conftest import REPO

    from ibn_sina.positions import ingest, load_jsonl

    events = load_jsonl((REPO / "samples" / "tracks" / "msma-ais-2026-03.jsonl").read_text())
    report = ingest(pg.positions, events)
    assert report.accepted == 181 and not report.rejected
    assert ingest(pg.positions, events[:5]).duplicates == 5
    assert pg.positions.stats() == {"fixes": 181, "assets": 6}
    fixes = pg.positions.query([("vessel", "538009112")], limit=500)
    assert len(fixes) == 42 and fixes[0].ts > fixes[-1].ts
    assert len(pg.positions.query([], imos=["9372212"])) == 31
    assert pg.positions.query([(None, "538009112")], bbox=(170, -10, -170, 10)) == []
    from datetime import timedelta

    from ibn_sina.agent.tools import _parse_time

    gaps = pg.positions.gaps(timedelta(hours=1))
    assert [(g.before.external_id, g.after.ts.strftime("%H:%M")) for g in gaps] == [
        ("538009112", "04:20"), ("636019874", "02:50")]
    assert all(g.after for g in pg.positions.gaps(timedelta(hours=1), until=_parse_time("2026-03-02T23:00:00Z", "u")))
    late = pg.positions.gaps(timedelta(hours=3), until=_parse_time("2026-03-10T00:00:00Z", "u"))
    silent = {g.before.external_id: g for g in late if g.after is None}
    assert {"538009112", "636019874", "538077421"} <= set(silent)
    assert silent["538009112"].as_of == _parse_time("2026-03-04T08:00:00Z", "a")
    assert pg.positions.count(_parse_time("2026-12-01T00:00:00Z", "s"), None) == 0
    assert len(pg.positions.window(_parse_time("2026-03-03T00:00:00Z", "s"))) == 77

    found = pg.anomalies.detect()
    assert sorted(a.type for a in found) == ["coordinated_dark", "dark", "dark", "encounter", "position_jump"]
    pg.anomalies.feedback(found[0].id, "true", "confirmed by patrol")
    pg.anomalies.feedback(found[0].id, "false")
    assert pg.anomalies.detect()[0].verdict == "false"

    pg.ingestor.ingest_bytes("msma-incident-report-ir-2026-017.md",
                             (SAMPLES / "msma-incident-report-ir-2026-017.md").read_bytes())
    result = pg.agent.run("When did the Kestrel Dawn go dark?")
    assert "2026-03-01 22:40 UTC" in result.text and result.verification["verified"]
    stored = pg.store.get_messages(result.conversation_id)[-1]
    assert stored.tool_calls[0]["name"] == "track_positions" and stored.citations


def test_workflow_store_in_postgres(pg):
    from ibn_sina.workflows.store import WorkflowNotFound

    runs = pg.workflows.runs
    run = runs.create("coa", "What now?", {"step": "plan"})
    assert runs.get(run["id"])["status"] == "running"
    assert [runs.add_event(run["id"], {"role": "Planner", "message": m}) for m in ("a", "b", "c")] == [1, 2, 3]
    assert [e["message"] for e in runs.events(run["id"], after=1)] == ["b", "c"]
    runs.save(run["id"], "awaiting_review", {"step": "review", "coas": []})
    assert runs.get(run["id"])["state"]["step"] == "review" and runs.list()[0]["status"] == "awaiting_review"
    with pytest.raises(WorkflowNotFound):
        runs.get("00000000-0000-0000-0000-000000000000")
    with pytest.raises(WorkflowNotFound):
        runs.get("not-a-uuid")


def test_audit_chain_and_clearance_in_postgres(pg):
    import psycopg

    from ibn_sina.security import Principal, acting_as

    for i in range(3):
        pg.audit.record("test", str(i), details={"n": i})
    assert pg.audit.verify()["ok"] and pg.audit.verify()["records"] == 3
    with psycopg.connect(URL, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE audit_log SET actor = 'mallory' WHERE seq = 2")
        conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_change")
        conn.execute("UPDATE audit_log SET record = jsonb_set(record, '{details,n}', '7') WHERE seq = 2")
        conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_no_change")
    assert pg.audit.verify()["broken_at"] == 2

    pg.ingestor.ingest_bytes("policy.md", (SAMPLES / "msma-vessel-reporting-policy.md").read_bytes())
    secret = pg.ingestor.ingest_bytes("s.md", b"# Restricted\n\nThe dark vessel fine was secretly raised to "
                                      b"90,000 credits by the Watchlist Board.", classification="SECRET").document
    viewer = Principal("vic", ("viewer",), "UNCLASSIFIED", "token", frozenset({"chat"}))
    with acting_as(viewer):
        hits = pg.retriever.retrieve("dark vessel fine credits", 10)
        assert hits and all(h.chunk.document_id != secret.id for h in hits)
    assert any(h.chunk.document_id == secret.id for h in pg.retriever.retrieve("dark vessel fine credits", 10))


def test_conversation_owners_in_postgres(pg):
    import uuid

    from ibn_sina.store.base import ANONYMOUS_USER

    ana, bob = str(uuid.uuid4()), str(uuid.uuid4())
    c1 = pg.store.create_conversation("first", user_id=ana)
    c2 = pg.store.create_conversation("second", user_id=bob)
    pg.store.add_message(c1, "user", "hello")
    assert pg.store.conversation_owner(c1) == ana and pg.store.conversation_owner(c2) == bob
    assert pg.store.conversation_owner(str(uuid.uuid4())) is None and pg.store.conversation_owner("nope") is None
    mine = pg.store.list_conversations(ana)
    assert [c["id"] for c in mine] == [c1] and mine[0]["messages"] == 1
    assert {c["id"] for c in pg.store.list_conversations(None)} == {c1, c2}
    assert pg.store.list_conversations(ANONYMOUS_USER) == []
    run = pg.workflows.runs.create("coa", "q", {"owner": ana, "clearance": "SECRET"})
    assert pg.workflows.runs.list()[0]["owner"] == ana and run["state"]["owner"] == ana


def test_revocations_in_postgres(pg):
    from datetime import UTC, datetime, timedelta

    from ibn_sina.security.revocation import PgRevocationStore, RevocationList

    rl = RevocationList(PgRevocationStore(pg.store.pool), cache_seconds=0)
    rl.add("user:ana", "admin", reason="left")
    rl.add("jti:abc", "admin", expires_at=datetime.now(UTC) + timedelta(minutes=5))
    rl.add("jti:gone", "admin", expires_at=datetime.now(UTC) - timedelta(minutes=5))
    rl.add("sha256:" + "a" * 64, "admin")
    keys = [r.key for r in rl.list()]
    assert "jti:gone" not in keys and {"user:ana", "jti:abc", "sha256:" + "a" * 64} <= set(keys)
    before = datetime.now(UTC) - timedelta(hours=1)
    assert rl.revoked(token_id=None, users=("ana",), issued_at=before).reason == "left"
    assert rl.revoked(token_id=None, users=("ana",), issued_at=datetime.now(UTC) + timedelta(seconds=5)) is None
    assert rl.revoked(token_id="jti:abc", users=(), issued_at=None) is not None
    assert rl.remove("user:ana") and not rl.remove("user:ana")
    rl.add("user:ana", "admin", reason="again")  # re-revoking updates the entry
    assert rl.revoked(token_id=None, users=("ana",), issued_at=before).reason == "again"


def test_group_committed_audit_in_postgres(pg):
    from concurrent.futures import ThreadPoolExecutor

    from ibn_sina.security.audit import AuditLog, PgAuditStore

    log = AuditLog(PgAuditStore(pg.store.pool))
    other = AuditLog(PgAuditStore(pg.store.pool))  # another process's log on the same table
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(lambda i: (log if i % 2 else other).record("ai.chat", f"c{i}"), range(120)))
    v = log.verify()
    assert v["ok"] and v["records"] >= 120


def test_several_processes_can_create_the_schema_at_once():
    """API worker processes start together on an empty database: schema creation must not race."""
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit, urlunsplit

    import psycopg

    from ibn_sina.store.postgres import PgStore

    parts = urlsplit(URL)
    fresh = urlunsplit(parts._replace(path="/ibnsina_concurrent_start"))
    for _ in range(3):
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute("DROP DATABASE IF EXISTS ibnsina_concurrent_start WITH (FORCE)")
            conn.execute("CREATE DATABASE ibnsina_concurrent_start")

        def start(_):
            store = PgStore(fresh, max_size=2)
            try:
                store.init("hash-512", 512)
            finally:
                store.close()

        with ThreadPoolExecutor(6) as pool:
            list(pool.map(start, range(6)))  # raises if any start failed
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS ibnsina_concurrent_start WITH (FORCE)")


def test_briefing_files_in_postgres_are_shared_by_replicas(pg):
    """Two API processes on one database (two Kubernetes replicas): a briefing one renders, the other serves."""
    from ibn_sina.services import build_services

    settings = memory_settings(store="postgres", database_url=URL, artifact_store="postgres",
                               briefing_signing_key="", data_dir=str(Path(pg.settings.data_dir)))
    first, second = build_services(settings, pdf=False), build_services(settings, pdf=False)
    try:
        first.ingestor.ingest_bytes("v.md", (SAMPLES / "msma-vessel-reporting-policy.md").read_bytes())
        from ibn_sina.briefing.models import BriefingRequest

        record = first.briefings.create(BriefingRequest(topic="dark vessels in the strait"))
        data = second.briefings.file(second.briefings.get(record.id))
        assert data and data == first.briefings.file(record)
        with pg.store.pool.connection() as conn:
            assert conn.execute("SELECT count(*) AS n FROM briefing_artifacts").fetchone()["n"] == 1
    finally:
        first.close()
        second.close()


def test_pool_replaces_connections_the_server_dropped(pg):
    """After a database failover every pooled connection is dead. The pool must hand out live ones, not fail."""
    import psycopg

    pg.store.ping()
    with psycopg.connect(URL, autocommit=True) as admin:
        killed = admin.execute(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend'"
        ).fetchone()[0]
    assert killed >= 1
    for _ in range(3):
        pg.store.ping()
    assert pg.store.list_documents() == []
