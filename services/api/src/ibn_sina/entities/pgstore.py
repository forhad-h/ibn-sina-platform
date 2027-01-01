"""Postgres graph store: entities, mentions and relation evidence in the same database as the documents.

Mentions and evidence reference chunks with ON DELETE CASCADE, so deleting a document removes what was
extracted from it; the service then re-resolves so entities left without mentions disappear.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from ibn_sina.entities.models import (
    CO_MENTION,
    Edge,
    Entity,
    FeedRecord,
    LinkOverride,
    Mention,
    Override,
    RelationEvidence,
)
from ibn_sina.entities.normalize import fold
from ibn_sina.entities.store import aggregate_edges

_LOCK_ID = 424243
_ENTITY_COLS = ("id::text, canonical_name, entity_type, wikidata_id, aliases, identifiers, metadata, mention_count, "
                "document_count, created_at, updated_at")
_MENTION_COLS = ("m.id::text, m.entity_id::text, m.document_id::text, m.chunk_id::text, m.mention_text, "
                 "m.start_offset, m.end_offset, m.confidence, m.extraction_method, m.entity_type, m.name, m.sentence, "
                 "m.identifiers, m.attributes, m.source, m.feed_record_id::text, m.page")


def _entity(row: dict) -> Entity:
    return Entity(
        id=row["id"], canonical_name=row["canonical_name"], entity_type=row["entity_type"],
        aliases=list(row["aliases"] or []), identifiers=row["identifiers"] or {}, wikidata_id=row["wikidata_id"],
        mention_count=row["mention_count"] or 0, document_count=row["document_count"] or 0,
        metadata=row["metadata"] or {}, created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _mention(row: dict, prefix: str = "") -> Mention:
    def g(k):
        return (row[prefix + k])
    return Mention(
        id=g("id"), entity_type=g("entity_type"), text=g("mention_text"), name=g("name"),
        document_id=g("document_id"), chunk_id=g("chunk_id"), start=g("start_offset"), end=g("end_offset"),
        sentence=g("sentence") or "", confidence=g("confidence") or 0.0, method=g("extraction_method") or "",
        identifiers=g("identifiers") or {}, attributes=g("attributes") or {}, source=g("source"),
        external_ref=g("feed_record_id"), entity_id=g("entity_id"), page=g("page"),
        document_title=row.get(prefix + "document_title"),
    )


class PgGraphStore:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    @contextmanager
    def lock(self) -> Iterator[None]:
        with self._pool.connection() as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
            try:
                yield
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))

    # Writes ---------------------------------------------------------------------------------------------------
    @staticmethod
    def _insert(conn, mentions: list[Mention], relations: list[RelationEvidence]) -> None:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO entity_mentions (id, document_id, chunk_id, mention_text, start_offset, end_offset, "
                "confidence, extraction_method, entity_type, name, sentence, identifiers, attributes, source, "
                "feed_record_id, page, entity_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL)",
                [(m.id, m.document_id, m.chunk_id, m.text, m.start, m.end, m.confidence, m.method, m.entity_type,
                  m.name, m.sentence, Jsonb(m.identifiers), Jsonb(m.attributes), m.source, m.external_ref, m.page)
                 for m in mentions],
            )
            cur.executemany(
                "INSERT INTO entity_relation_evidence (id, subject_mention_id, object_mention_id, relation_type, "
                "sentence, document_id, chunk_id, confidence, extraction_method, source, feed_record_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [(r.id, r.subject_mention_id, r.object_mention_id, r.relation_type, r.sentence, r.document_id,
                  r.chunk_id, r.confidence, r.method, r.source, r.external_ref) for r in relations],
            )

    def replace_document(self, document_id: str, mentions: list[Mention],
                         relations: list[RelationEvidence]) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM entity_mentions WHERE document_id = %s", (document_id,))
            self._insert(conn, mentions, relations)

    def delete_document(self, document_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM entity_mentions WHERE document_id = %s", (document_id,))

    def replace_feed(self, source: str, records: list[FeedRecord], mentions: list[Mention],
                     relations: list[RelationEvidence]) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM entity_feed_records WHERE source = %s", (source,))
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO entity_feed_records (id, source, record_id, record, observed_at, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    [(f.id, f.source, f.record_id, Jsonb(f.record), f.observed_at, f.created_at) for f in records],
                )
            self._insert(conn, mentions, relations)

    def delete_feed(self, source: str) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute("DELETE FROM entity_feed_records WHERE source = %s", (source,))
            return cur.rowcount > 0

    def list_feeds(self) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT source, count(*) AS records, max(created_at) AS imported_at FROM entity_feed_records "
                "GROUP BY source ORDER BY source").fetchall()
        return [dict(r) for r in rows]

    def get_feed_record(self, record_id: str) -> FeedRecord | None:
        with self._pool.connection() as conn:
            r = conn.execute("SELECT id::text, source, record_id, record, observed_at, created_at "
                             "FROM entity_feed_records WHERE id = %s", (record_id,)).fetchone()
        return FeedRecord(r["id"], r["source"], r["record_id"], r["record"], r["observed_at"],
                          r["created_at"]) if r else None

    def all_mentions(self) -> list[Mention]:
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT {_MENTION_COLS} FROM entity_mentions m").fetchall()
        return [_mention(r) for r in rows]

    def apply_resolution(self, entities: list[Entity], assignment: dict[str, str]) -> None:
        with self._pool.connection() as conn, conn.transaction():
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO entities (id, canonical_name, entity_type, wikidata_id, aliases, identifiers, "
                    "metadata, mention_count, document_count, created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET "
                    "canonical_name = EXCLUDED.canonical_name, entity_type = EXCLUDED.entity_type, "
                    "wikidata_id = EXCLUDED.wikidata_id, aliases = EXCLUDED.aliases, "
                    "identifiers = EXCLUDED.identifiers, metadata = EXCLUDED.metadata, "
                    "mention_count = EXCLUDED.mention_count, document_count = EXCLUDED.document_count, "
                    "updated_at = EXCLUDED.updated_at",
                    [(e.id, e.canonical_name, e.entity_type, e.wikidata_id, e.aliases, Jsonb(e.identifiers),
                      Jsonb(e.metadata), e.mention_count, e.document_count, e.created_at, e.updated_at)
                     for e in entities],
                )
            conn.execute("CREATE TEMP TABLE _assign (mention_id UUID PRIMARY KEY, entity_id UUID) ON COMMIT DROP")
            with conn.cursor() as cur, cur.copy("COPY _assign (mention_id, entity_id) FROM STDIN") as copy:
                for mid, eid in assignment.items():
                    copy.write_row((mid, eid))
            conn.execute("UPDATE entity_mentions m SET entity_id = a.entity_id FROM _assign a "
                         "WHERE a.mention_id = m.id AND m.entity_id IS DISTINCT FROM a.entity_id")
            conn.execute("DELETE FROM entities e WHERE NOT (e.id = ANY(%s::uuid[]))", ([e.id for e in entities],))

    # Reads ----------------------------------------------------------------------------------------------------
    def get_entity(self, entity_id: str) -> Entity | None:
        with self._pool.connection() as conn:
            r = conn.execute(f"SELECT {_ENTITY_COLS} FROM entities WHERE id = %s", (entity_id,)).fetchone()
        return _entity(r) if r else None

    def get_entities(self, entity_ids: list[str]) -> dict[str, Entity]:
        if not entity_ids:
            return {}
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT {_ENTITY_COLS} FROM entities WHERE id = ANY(%s::uuid[])",
                                (list(entity_ids),)).fetchall()
        return {r["id"]: _entity(r) for r in rows}

    def list_entities(self, entity_type: str | None = None, query: str | None = None, limit: int = 50,
                      offset: int = 0) -> tuple[list[Entity], int]:
        where, params = ["TRUE"], []
        if entity_type:
            where.append("entity_type = %s")
            params.append(entity_type)
        order = "mention_count DESC, canonical_name"
        if query:
            q = fold(query)
            # Exact name, alias or identifier first, then prefix, then substring and trigram similarity.
            where.append("(lower(canonical_name) LIKE %s OR EXISTS (SELECT 1 FROM unnest(aliases) a "
                         "WHERE lower(a) LIKE %s) OR identifiers::text ILIKE %s OR similarity(lower(canonical_name),"
                         " %s) > 0.4)")
            params += [f"%{q}%", f"%{q}%", f"%{query.strip()}%", q]
            order = ("CASE WHEN lower(canonical_name) = %s OR %s = ANY(SELECT lower(a) FROM unnest(aliases) a) "
                     "OR identifiers::text ILIKE %s THEN 0 WHEN lower(canonical_name) LIKE %s THEN 1 ELSE 2 END, "
                     "mention_count DESC, canonical_name")
        sql_where = " AND ".join(where)
        with self._pool.connection() as conn:
            total = conn.execute(f"SELECT count(*) AS n FROM entities WHERE {sql_where}", params).fetchone()["n"]
            order_params = [q, q, f'%"{query.strip()}"%', f"{q}%"] if query else []
            rows = conn.execute(
                f"SELECT {_ENTITY_COLS} FROM entities WHERE {sql_where} ORDER BY {order} LIMIT %s OFFSET %s",
                [*params, *order_params, limit, offset]).fetchall()
        return [_entity(r) for r in rows], total

    def mentions_of(self, entity_id: str, limit: int = 200) -> list[Mention]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_MENTION_COLS}, d.title AS document_title FROM entity_mentions m "
                "LEFT JOIN documents d ON d.id = m.document_id WHERE m.entity_id = %s "
                "ORDER BY d.title NULLS LAST, m.chunk_id, m.start_offset LIMIT %s", (entity_id, limit)).fetchall()
        return [_mention(r) for r in rows]

    def edges(self, entity_ids: list[str] | None = None, include_co_mentions: bool = True,
              limit: int = 2000) -> list[Edge]:
        where = ["s.entity_id IS NOT NULL", "o.entity_id IS NOT NULL", "s.entity_id <> o.entity_id"]
        params: list[Any] = []
        if entity_ids is not None:
            where.append("(s.entity_id = ANY(%s::uuid[]) OR o.entity_id = ANY(%s::uuid[]))")
            params += [list(entity_ids), list(entity_ids)]
        if not include_co_mentions:
            where.append("r.relation_type <> %s")
            params.append(CO_MENTION)
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT s.entity_id::text AS src, o.entity_id::text AS dst, r.relation_type, r.confidence, "
                "r.document_id::text AS doc FROM entity_relation_evidence r "
                "JOIN entity_mentions s ON s.id = r.subject_mention_id "
                "JOIN entity_mentions o ON o.id = r.object_mention_id WHERE " + " AND ".join(where),
                params).fetchall()
        edges = aggregate_edges([(r["src"], r["dst"], r["relation_type"], r["confidence"] or 0.0, r["doc"])
                                 for r in rows])
        edges.sort(key=lambda e: (e.relation_type == CO_MENTION, -e.evidence_count, -e.confidence))
        return edges[:limit]

    def evidence(self, source_id: str, target_id: str, relation_type: str | None = None,
                 limit: int = 20) -> list[tuple[RelationEvidence, Mention, Mention]]:
        cols_s = ", ".join(f"{c.replace('m.', 's.')} AS s_{c.split('.')[1].split('::')[0]}"
                           for c in _MENTION_COLS.split(", "))
        cols_o = ", ".join(f"{c.replace('m.', 'o.')} AS o_{c.split('.')[1].split('::')[0]}"
                           for c in _MENTION_COLS.split(", "))
        params: list[Any] = [source_id, target_id, target_id, source_id]
        extra = ""
        if relation_type:
            extra = " AND r.relation_type = %s"
            params.append(relation_type)
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT r.id::text AS r_id, r.subject_mention_id::text AS r_s, r.object_mention_id::text AS r_o, "
                f"r.relation_type, r.sentence AS r_sentence, r.document_id::text AS r_doc, r.chunk_id::text AS "
                f"r_chunk, r.confidence AS r_conf, r.extraction_method AS r_method, r.source AS r_source, "
                f"r.feed_record_id::text AS r_feed, {cols_s}, {cols_o}, ds.title AS s_document_title, "
                f"dob.title AS o_document_title FROM entity_relation_evidence r "
                f"JOIN entity_mentions s ON s.id = r.subject_mention_id "
                f"JOIN entity_mentions o ON o.id = r.object_mention_id "
                f"LEFT JOIN documents ds ON ds.id = s.document_id LEFT JOIN documents dob ON dob.id = o.document_id "
                f"WHERE ((s.entity_id = %s AND o.entity_id = %s) OR (s.entity_id = %s AND o.entity_id = %s)){extra} "
                f"ORDER BY r.confidence DESC, ds.title, r.sentence LIMIT %s", [*params, limit]).fetchall()
        out = []
        for r in rows:
            ev = RelationEvidence(r["r_id"], r["r_s"], r["r_o"], r["relation_type"], r["r_sentence"] or "",
                                  r["r_doc"], r["r_chunk"], r["r_conf"] or 0.0, r["r_method"] or "", r["r_source"],
                                  r["r_feed"])
            out.append((ev, _mention(r, "s_"), _mention(r, "o_")))
        return out

    def chunk_ids_for_entities(self, entity_ids: list[str], limit: int = 50) -> list[tuple[str, str, int]]:
        if not entity_ids:
            return []
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id::text AS chunk_id, entity_id::text AS entity_id, count(*) AS n "
                "FROM entity_mentions WHERE entity_id = ANY(%s::uuid[]) AND chunk_id IS NOT NULL "
                "GROUP BY chunk_id, entity_id ORDER BY n DESC, chunk_id LIMIT %s",
                (list(entity_ids), limit)).fetchall()
        return [(r["chunk_id"], r["entity_id"], r["n"]) for r in rows]

    def list_overrides(self) -> list[Override]:
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT id::text, key_a, key_b, decision, note, created_at FROM entity_overrides "
                                "ORDER BY created_at").fetchall()
        return [Override(r["id"], r["key_a"], r["key_b"], r["decision"], r["note"] or "", r["created_at"])
                for r in rows]

    def add_override(self, override: Override) -> Override:
        a, b = sorted((override.key_a, override.key_b))
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM entity_overrides WHERE (key_a = %s AND key_b = %s) OR (key_a = %s AND "
                         "key_b = %s)", (a, b, b, a))
            conn.execute("INSERT INTO entity_overrides (id, key_a, key_b, decision, note, created_at) "
                         "VALUES (%s,%s,%s,%s,%s,%s)",
                         (override.id, a, b, override.decision, override.note, override.created_at))
        override.key_a, override.key_b = a, b
        return override

    def delete_override(self, override_id: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("DELETE FROM entity_overrides WHERE id = %s", (override_id,)).rowcount > 0

    def list_link_overrides(self) -> list[LinkOverride]:
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT id::text, key, wikidata_id, note, created_at FROM entity_links "
                                "ORDER BY created_at").fetchall()
        return [LinkOverride(r["id"], r["key"], r["wikidata_id"], r["note"] or "", r["created_at"]) for r in rows]

    def set_link_override(self, link: LinkOverride) -> LinkOverride:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM entity_links WHERE key = %s", (link.key,))  # one decision per name
            conn.execute("INSERT INTO entity_links (id, key, wikidata_id, note, created_at) "
                         "VALUES (%s,%s,%s,%s,%s)",
                         (link.id, link.key, link.wikidata_id, link.note, link.created_at))
        return link

    def delete_link_override(self, link_id: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("DELETE FROM entity_links WHERE id = %s", (link_id,)).rowcount > 0

    def stats(self) -> dict[str, Any]:
        with self._pool.connection() as conn:
            by_type = {r["entity_type"]: r["n"] for r in conn.execute(
                "SELECT entity_type, count(*) AS n FROM entities GROUP BY entity_type").fetchall()}
            r = conn.execute(
                "SELECT (SELECT count(*) FROM entity_mentions) AS mentions, "
                "(SELECT count(*) FROM entity_relation_evidence WHERE relation_type <> %s) AS typed, "
                "(SELECT count(*) FROM entity_relation_evidence WHERE relation_type = %s) AS co, "
                "(SELECT count(DISTINCT source) FROM entity_feed_records) AS feeds, "
                "(SELECT count(*) FROM entity_overrides) AS overrides, "
                "(SELECT count(*) FROM entity_links) AS link_overrides", (CO_MENTION, CO_MENTION)).fetchone()
        return {"entities": sum(by_type.values()), "by_type": by_type, "mentions": r["mentions"],
                "relation_evidence": r["typed"], "co_mentions": r["co"], "feeds": r["feeds"],
                "overrides": r["overrides"], "link_overrides": r["link_overrides"]}
