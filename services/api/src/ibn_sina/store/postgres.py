"""Postgres store: pgvector (HNSW, cosine) for dense search and a tsvector GIN index for lexical search."""

from __future__ import annotations

import re
from importlib import resources
from typing import Any

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from ibn_sina.models import Chunk, Document
from ibn_sina.store.base import ANONYMOUS_USER, EmbeddingMismatch, Hit, StoredMessage
from ibn_sina.text import STOPWORDS, tokenize

_DOC_COLS = (
    "id::text, source, external_id, title, url, mime_type, content_hash, body, metadata, classification, "
    "ingested_at, (SELECT count(*) FROM document_chunks c WHERE c.document_id = d.id) AS chunk_count"
)
_CHUNK_COLS = "c.id::text, c.document_id::text, c.chunk_index, c.content, c.token_count, c.metadata"


def _doc(row: dict) -> Document:
    return Document(
        id=row["id"], source=row["source"], external_id=row["external_id"], title=row["title"] or "",
        url=row["url"], mime_type=row["mime_type"] or "", content_hash=row["content_hash"],
        body=row["body"] or "", metadata=row["metadata"] or {}, classification=row["classification"],
        ingested_at=row["ingested_at"], chunk_count=row["chunk_count"],
    )


def _chunk(row: dict) -> Chunk:
    return Chunk(
        id=row["id"], document_id=row["document_id"], chunk_index=row["chunk_index"],
        content=row["content"], token_count=row["token_count"] or 0, metadata=row["metadata"] or {},
    )


def or_tsquery(query: str) -> str | None:
    """Turn a natural-language question into an OR tsquery ('policy | retention | ...').

    plainto_tsquery ANDs every word, which makes long questions match nothing; BM25-style ranking
    wants any-term matching with rarer terms weighing more, which ts_rank approximates.
    """
    words = [w for w in tokenize(query) if w not in STOPWORDS]
    words = [re.sub(r"[^a-z0-9]", "", w) for w in words]
    words = list(dict.fromkeys(w for w in words if w))
    return " | ".join(words) if words else None


class PgStore:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10) -> None:
        self._dsn = dsn
        # The vector type has to exist before connections register the adapter.
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        self._pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, open=True,
            kwargs={"row_factory": dict_row}, configure=register_vector,
        )

    def close(self) -> None:
        self._pool.close()

    def init(self, embedder_name: str, dimensions: int) -> None:
        sql = resources.files("ibn_sina.store").joinpath("schema.sql").read_text()
        sql = sql.replace("{dimensions}", str(int(dimensions)))
        with self._pool.connection() as conn:
            conn.execute("SELECT pg_advisory_lock(424242)")
            try:
                conn.execute(sql)
                rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM schema_meta")}
                if not rows:
                    self._write_meta(conn, embedder_name, dimensions)
                elif rows.get("embedder") != embedder_name or rows.get("dimensions") != str(dimensions):
                    has_chunks = conn.execute("SELECT EXISTS (SELECT 1 FROM document_chunks) AS x").fetchone()
                    if has_chunks["x"]:
                        raise EmbeddingMismatch(
                            f"Stored vectors were made with {rows.get('embedder')} "
                            f"({rows.get('dimensions')} dims) but the service is configured for "
                            f"{embedder_name} ({dimensions} dims). Run `ibn-sina reindex` to re-embed."
                        )
                    self._retype(conn, embedder_name, dimensions)
                self._ensure_hnsw(conn)
            finally:
                conn.execute("SELECT pg_advisory_unlock(424242)")

    @staticmethod
    def _write_meta(conn, embedder_name: str, dimensions: int) -> None:
        for k, v in (("embedder", embedder_name), ("dimensions", str(dimensions))):
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES (%s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (k, v),
            )

    def _retype(self, conn, embedder_name: str, dimensions: int) -> None:
        conn.execute("DROP INDEX IF EXISTS document_chunks_embedding_hnsw")
        conn.execute(
            f"ALTER TABLE document_chunks ALTER COLUMN embedding TYPE vector({int(dimensions)}) USING NULL"
        )
        self._write_meta(conn, embedder_name, dimensions)

    @staticmethod
    def _ensure_hnsw(conn) -> None:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS document_chunks_embedding_hnsw ON document_chunks "
            "USING hnsw (embedding vector_cosine_ops)"
        )

    # Documents -------------------------------------------------------------
    def find_document(self, source: str, external_id: str) -> Document | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_DOC_COLS} FROM documents d WHERE source = %s AND external_id = %s",
                (source, external_id),
            ).fetchone()
        return _doc(row) if row else None

    def add_document(self, doc: Document, chunks: list[Chunk]) -> Document:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO documents (id, source, external_id, title, url, mime_type, content_hash, body, "
                "metadata, classification, ingested_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (doc.id, doc.source, doc.external_id, doc.title, doc.url, doc.mime_type, doc.content_hash,
                 doc.body, Jsonb(doc.metadata), doc.classification, doc.ingested_at),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO document_chunks (id, document_id, chunk_index, content, token_count, "
                    "embedding, metadata) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    [
                        (c.id, c.document_id, c.chunk_index, c.content, c.token_count,
                         _vec(c.embedding), Jsonb(c.metadata))
                        for c in chunks
                    ],
                )
        doc.chunk_count = len(chunks)
        return doc

    def get_document(self, document_id: str) -> Document | None:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_DOC_COLS} FROM documents d WHERE id = %s", (document_id,)).fetchone()
        return _doc(row) if row else None

    def list_documents(self) -> list[Document]:
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT {_DOC_COLS} FROM documents d ORDER BY ingested_at DESC").fetchall()
        return [_doc(r) for r in rows]

    def delete_document(self, document_id: str) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute("DELETE FROM documents WHERE id = %s", (document_id,))
            return cur.rowcount > 0

    def get_chunk(self, chunk_id: str) -> tuple[Chunk, str] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_CHUNK_COLS}, d.title FROM document_chunks c JOIN documents d ON d.id = c.document_id "
                "WHERE c.id = %s",
                (chunk_id,),
            ).fetchone()
        return (_chunk(row), row["title"] or "") if row else None

    def get_chunks(self, document_id: str) -> list[Chunk]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_CHUNK_COLS} FROM document_chunks c WHERE c.document_id = %s ORDER BY chunk_index",
                (document_id,),
            ).fetchall()
        return [_chunk(r) for r in rows]

    # Retrieval -------------------------------------------------------------
    def vector_search(self, embedding: list[float], limit: int) -> list[Hit]:
        with self._pool.connection() as conn:
            conn.execute(f"SET LOCAL hnsw.ef_search = {max(40, int(limit) * 2)}")
            rows = conn.execute(
                f"SELECT {_CHUNK_COLS}, d.title, 1 - (c.embedding <=> %s) AS score "
                "FROM document_chunks c JOIN documents d ON d.id = c.document_id "
                "WHERE c.embedding IS NOT NULL ORDER BY c.embedding <=> %s LIMIT %s",
                (_vec(embedding), _vec(embedding), limit),
            ).fetchall()
        return [Hit(_chunk(r), r["title"] or "", float(r["score"])) for r in rows]

    def lexical_search(self, query: str, limit: int) -> list[Hit]:
        tsq = or_tsquery(query)
        if not tsq:
            return []
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_CHUNK_COLS}, d.title, ts_rank_cd(c.content_tsv, q, 1) AS score "
                "FROM document_chunks c JOIN documents d ON d.id = c.document_id, "
                "to_tsquery('english', %s) q WHERE c.content_tsv @@ q ORDER BY score DESC LIMIT %s",
                (tsq, limit),
            ).fetchall()
        return [Hit(_chunk(r), r["title"] or "", float(r["score"])) for r in rows]

    # Conversations ---------------------------------------------------------
    def create_conversation(self, title: str, user_id: str = ANONYMOUS_USER) -> str:
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO conversations (user_id, title) VALUES (%s, %s) RETURNING id::text AS id",
                (user_id, title),
            ).fetchone()
        return row["id"]

    def conversation_exists(self, conversation_id: str) -> bool:
        try:
            with self._pool.connection() as conn:
                row = conn.execute("SELECT 1 FROM conversations WHERE id = %s", (conversation_id,)).fetchone()
        except psycopg.errors.InvalidTextRepresentation:
            return False
        return row is not None

    def add_message(self, conversation_id, role, content, citations=None, model_id=None, latency_ms=None,
                    token_usage=None) -> str:
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO messages (conversation_id, role, content, citations, model_id, latency_ms, "
                "token_usage) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id::text AS id",
                (conversation_id, role, content, Jsonb(citations) if citations is not None else None,
                 model_id, latency_ms, Jsonb(token_usage) if token_usage else None),
            ).fetchone()
            conn.execute("UPDATE conversations SET updated_at = NOW() WHERE id = %s", (conversation_id,))
        return row["id"]

    def get_messages(self, conversation_id: str) -> list[StoredMessage]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id::text, conversation_id::text, role, content, citations, model_id, latency_ms, "
                "created_at FROM messages WHERE conversation_id = %s ORDER BY created_at, id",
                (conversation_id,),
            ).fetchall()
        return [
            StoredMessage(r["id"], r["conversation_id"], r["role"], r["content"], r["citations"],
                          r["model_id"], r["latency_ms"], r["created_at"].isoformat())
            for r in rows
        ]

    def record_eval_run(self, suite_name: str, model_id: str, config: dict, total: int, metrics: dict) -> str:
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO eval_runs (suite_name, model_id, config, total_examples, metrics, finished_at) "
                "VALUES (%s,%s,%s,%s,%s,NOW()) RETURNING id::text AS id",
                (suite_name, model_id, Jsonb(config), total, Jsonb(metrics)),
            ).fetchone()
        return row["id"]

    # Re-embedding ----------------------------------------------------------
    def iter_chunks(self) -> list[Chunk]:
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT {_CHUNK_COLS} FROM document_chunks c ORDER BY document_id").fetchall()
        return [_chunk(r) for r in rows]

    def reset_embeddings(self, embedder_name: str, dimensions: int) -> None:
        with self._pool.connection() as conn:
            self._retype(conn, embedder_name, dimensions)

    def set_embeddings(self, pairs: list[tuple[str, list[float]]]) -> None:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.executemany(
                "UPDATE document_chunks SET embedding = %s WHERE id = %s", [(_vec(e), cid) for cid, e in pairs]
            )
            self._ensure_hnsw(conn)


def _vec(embedding: list[float] | None) -> Any:
    if embedding is None:
        return None
    import numpy as np

    return np.asarray(embedding, dtype=np.float32)
