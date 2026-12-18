"""Integration tests against a real Postgres with pgvector. Set IBN_SINA_TEST_DATABASE_URL to run them."""

import os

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
                     "schema_meta CASCADE")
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
