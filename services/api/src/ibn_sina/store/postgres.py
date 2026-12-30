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

from ibn_sina.models import BriefingRecord, Chunk, Document, ScheduleRecord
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
        # Several worker processes start at once: CREATE EXTENSION IF NOT EXISTS is not safe concurrently, so take
        # the same lock as init() for it.
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SELECT pg_advisory_lock(424242)")
            try:
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            finally:
                conn.execute("SELECT pg_advisory_unlock(424242)")
        self._pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, open=True,
            kwargs={"row_factory": dict_row}, configure=register_vector,
            # Test each connection as it is handed out: after a database failover (a replicated Postgres promoting
            # a standby) the pool's old connections are dead, and without this the first request on each one fails.
            check=ConnectionPool.check_connection,
        )

    @property
    def pool(self) -> ConnectionPool:
        return self._pool

    def ping(self) -> None:
        with self.pool.connection(timeout=5) as conn:
            conn.execute("SELECT 1")

    def close(self) -> None:
        self._pool.close()

    def init(self, embedder_name: str, dimensions: int) -> None:
        sql = resources.files("ibn_sina.store").joinpath("schema.sql").read_text()
        sql = sql.replace("{dimensions}", str(int(dimensions)))
        with self._pool.connection() as conn:
            # A transaction-level lock: released at commit, so another process starting at the same moment sees
            # the finished schema (a session lock released before the commit let it race on CREATE EXTENSION).
            conn.execute("SELECT pg_advisory_xact_lock(424242)")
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
    def vector_search(self, embedding: list[float], limit: int,
                      document_ids: list[str] | None = None) -> list[Hit]:
        vec = _vec(embedding)
        with self._pool.connection() as conn:
            if document_ids is None:
                conn.execute(f"SET LOCAL hnsw.ef_search = {max(40, int(limit) * 2)}")
                rows = conn.execute(
                    f"SELECT {_CHUNK_COLS}, d.title, 1 - (c.embedding <=> %s) AS score "
                    "FROM document_chunks c JOIN documents d ON d.id = c.document_id "
                    "WHERE c.embedding IS NOT NULL ORDER BY c.embedding <=> %s LIMIT %s",
                    (vec, vec, limit),
                ).fetchall()
            else:
                # Scoped search (a briefing over chosen documents): an exact scan of those documents'
                # chunks. Filtering an HNSW scan afterwards could return fewer than ``limit`` rows.
                rows = conn.execute(
                    f"SELECT {_CHUNK_COLS}, d.title, 1 - (c.embedding <=> %s) AS score "
                    "FROM document_chunks c JOIN documents d ON d.id = c.document_id "
                    "WHERE c.embedding IS NOT NULL AND c.document_id = ANY(%s::uuid[]) "
                    "ORDER BY score DESC LIMIT %s",
                    (vec, _uuids(document_ids), limit),
                ).fetchall()
        return [Hit(_chunk(r), r["title"] or "", float(r["score"])) for r in rows]

    def lexical_search(self, query: str, limit: int, document_ids: list[str] | None = None) -> list[Hit]:
        tsq = or_tsquery(query)
        if not tsq:
            return []
        scope, params = "", [tsq]
        if document_ids is not None:
            scope = "AND c.document_id = ANY(%s::uuid[]) "
            params.append(_uuids(document_ids))
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_CHUNK_COLS}, d.title, ts_rank_cd(c.content_tsv, q, 1) AS score "
                "FROM document_chunks c JOIN documents d ON d.id = c.document_id, "
                f"to_tsquery('english', %s) q WHERE c.content_tsv @@ q {scope}ORDER BY score DESC LIMIT %s",
                (*params, limit),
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

    def conversation_owner(self, conversation_id: str) -> str | None:
        try:
            with self._pool.connection() as conn:
                row = conn.execute("SELECT user_id::text AS u FROM conversations WHERE id = %s",
                                   (conversation_id,)).fetchone()
        except psycopg.errors.InvalidTextRepresentation:
            return None
        return row["u"] if row else None

    def list_conversations(self, user_id: str | None, limit: int = 50) -> list[dict]:
        where, params = ("WHERE c.user_id = %s", [user_id]) if user_id is not None else ("", [])
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"""SELECT c.id::text AS id, c.title, c.created_at, c.updated_at,
                          (SELECT count(*) FROM messages m WHERE m.conversation_id = c.id) AS messages
                   FROM conversations c {where} ORDER BY c.updated_at DESC LIMIT %s""",
                [*params, limit],
            ).fetchall()
        return [{**r, "created_at": r["created_at"].isoformat(), "updated_at": r["updated_at"].isoformat(),
                 "messages": int(r["messages"])} for r in rows]

    def add_message(self, conversation_id, role, content, citations=None, model_id=None, latency_ms=None,
                    token_usage=None, tool_calls=None) -> str:
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO messages (conversation_id, role, content, citations, model_id, latency_ms, "
                "token_usage, tool_calls) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id::text AS id",
                (conversation_id, role, content, Jsonb(citations) if citations is not None else None,
                 model_id, latency_ms, Jsonb(token_usage) if token_usage else None,
                 Jsonb(tool_calls) if tool_calls is not None else None),
            ).fetchone()
            conn.execute("UPDATE conversations SET updated_at = NOW() WHERE id = %s", (conversation_id,))
        return row["id"]

    def get_messages(self, conversation_id: str) -> list[StoredMessage]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id::text, conversation_id::text, role, content, citations, model_id, latency_ms, "
                "created_at, tool_calls FROM messages WHERE conversation_id = %s ORDER BY created_at, id",
                (conversation_id,),
            ).fetchall()
        return [
            StoredMessage(r["id"], r["conversation_id"], r["role"], r["content"], r["citations"],
                          r["model_id"], r["latency_ms"], r["created_at"].isoformat(), r["tool_calls"])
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

    # Briefings ---------------------------------------------------------------
    def add_briefing(self, record: BriefingRecord) -> BriefingRecord:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO briefings (id, title, topic, classification, template, format, generated_by_model, "
                "request, content, sources, file_path, sha256, signature, schedule_id, latency_ms, created_at, "
                "generated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (record.id, record.title, record.topic, record.classification, record.template, record.format,
                 record.generated_by_model, Jsonb(record.request), Jsonb(record.content), Jsonb(record.sources),
                 record.file_path, record.sha256, Jsonb(record.signature) if record.signature else None,
                 record.schedule_id, record.latency_ms, record.created_at, ANONYMOUS_USER),
            )
        return record

    def _one_briefing(self, where: str, value: str) -> BriefingRecord | None:
        try:
            with self._pool.connection() as conn:
                row = conn.execute(f"SELECT {_BRIEFING_COLS} FROM briefings WHERE {where} = %s", (value,)).fetchone()
        except psycopg.errors.InvalidTextRepresentation:
            return None
        return _briefing(row) if row else None

    def get_briefing(self, briefing_id: str) -> BriefingRecord | None:
        return self._one_briefing("id", briefing_id)

    def find_briefing_by_sha256(self, sha256: str) -> BriefingRecord | None:
        return self._one_briefing("sha256", sha256)

    def list_briefings(self, limit: int = 100) -> list[BriefingRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_BRIEFING_COLS} FROM briefings ORDER BY created_at DESC LIMIT %s", (limit,)
            ).fetchall()
        return [_briefing(r) for r in rows]

    def delete_briefing(self, briefing_id: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("DELETE FROM briefings WHERE id = %s", (briefing_id,)).rowcount > 0

    def add_schedule(self, record: ScheduleRecord) -> ScheduleRecord:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO briefing_schedules (id, name, cron, request, enabled, next_run_at, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (record.id, record.name, record.cron, Jsonb(record.request), record.enabled, record.next_run_at,
                 record.created_at),
            )
        return record

    def get_schedule(self, schedule_id: str) -> ScheduleRecord | None:
        try:
            with self._pool.connection() as conn:
                row = conn.execute(
                    f"SELECT {_SCHEDULE_COLS} FROM briefing_schedules WHERE id = %s", (schedule_id,)
                ).fetchone()
        except psycopg.errors.InvalidTextRepresentation:
            return None
        return _schedule(row) if row else None

    def list_schedules(self) -> list[ScheduleRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT {_SCHEDULE_COLS} FROM briefing_schedules ORDER BY created_at").fetchall()
        return [_schedule(r) for r in rows]

    def update_schedule(self, schedule_id, *, enabled=None, next_run_at=None) -> ScheduleRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "UPDATE briefing_schedules SET enabled = COALESCE(%s, enabled), "
                f"next_run_at = COALESCE(%s, next_run_at) WHERE id = %s RETURNING {_SCHEDULE_COLS}",
                (enabled, next_run_at, schedule_id),
            ).fetchone()
        return _schedule(row) if row else None

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("DELETE FROM briefing_schedules WHERE id = %s", (schedule_id,)).rowcount > 0

    def claim_due_schedules(self, now, next_run) -> list[ScheduleRecord]:
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                f"SELECT {_SCHEDULE_COLS} FROM briefing_schedules WHERE enabled AND next_run_at <= %s "
                "ORDER BY next_run_at FOR UPDATE SKIP LOCKED",
                (now,),
            ).fetchall()
            claimed = [_schedule(r) for r in rows]
            for s in claimed:
                conn.execute(
                    "UPDATE briefing_schedules SET next_run_at = %s, last_run_at = %s WHERE id = %s",
                    (next_run(s, now), now, s.id),
                )
        return claimed

    def record_schedule_run(self, schedule_id, ran_at, briefing_id, error) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE briefing_schedules SET last_run_at = %s, last_briefing_id = %s, last_error = %s "
                "WHERE id = %s",
                (ran_at, briefing_id, error, schedule_id),
            )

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


_BRIEFING_COLS = (
    "id::text, title, topic, classification, template, format, generated_by_model, request, content, sources, "
    "file_path, sha256, signature, schedule_id::text, latency_ms, created_at"
)
_SCHEDULE_COLS = (
    "id::text, name, cron, request, enabled, next_run_at, last_run_at, last_briefing_id::text, last_error, created_at"
)


def _briefing(row: dict) -> BriefingRecord:
    return BriefingRecord(
        id=row["id"], title=row["title"], topic=row["topic"], classification=row["classification"],
        template=row["template"] or "", format=row["format"], generated_by_model=row["generated_by_model"] or "",
        request=row["request"] or {}, content=row["content"] or {}, sources=row["sources"] or [],
        file_path=row["file_path"], sha256=row["sha256"], signature=row["signature"],
        schedule_id=row["schedule_id"], latency_ms=row["latency_ms"], created_at=row["created_at"],
    )


def _schedule(row: dict) -> ScheduleRecord:
    return ScheduleRecord(
        id=row["id"], name=row["name"], cron=row["cron"], request=row["request"] or {},
        next_run_at=row["next_run_at"], enabled=row["enabled"], last_run_at=row["last_run_at"],
        last_briefing_id=row["last_briefing_id"], last_error=row["last_error"], created_at=row["created_at"],
    )


def _uuids(ids: list[str]) -> list[str]:
    """Keep only well-formed UUIDs, so a bad ID narrows the scope instead of failing the query."""
    import uuid

    out = []
    for i in ids:
        try:
            out.append(str(uuid.UUID(str(i))))
        except ValueError:
            continue
    return out


def _vec(embedding: list[float] | None) -> Any:
    if embedding is None:
        return None
    import numpy as np

    return np.asarray(embedding, dtype=np.float32)
