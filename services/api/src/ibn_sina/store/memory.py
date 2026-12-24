"""In-process store: exact cosine search plus Okapi BM25. Not persistent; used by tests and the eval CLI."""

from __future__ import annotations

import copy
import math
import threading
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import numpy as np

from ibn_sina.models import BriefingRecord, Chunk, Document, ScheduleRecord, new_id
from ibn_sina.store.base import ANONYMOUS_USER, EmbeddingMismatch, Hit, StoredMessage
from ibn_sina.text import terms


class MemoryStore:
    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self._docs: dict[str, Document] = {}
        self._chunks: dict[str, Chunk] = {}
        self._terms: dict[str, Counter] = {}
        self._conversations: dict[str, dict[str, Any]] = {}
        self._messages: dict[str, list[StoredMessage]] = {}
        self._eval_runs: list[dict[str, Any]] = []
        self._briefings: dict[str, BriefingRecord] = {}
        self._schedules: dict[str, ScheduleRecord] = {}
        self._lock = threading.RLock()
        self._embedder: tuple[str, int] | None = None
        self.k1, self.b = k1, b

    def init(self, embedder_name: str, dimensions: int) -> None:
        if self._embedder and self._chunks and self._embedder != (embedder_name, dimensions):
            raise EmbeddingMismatch(f"store holds {self._embedder}, configured {embedder_name}")
        self._embedder = (embedder_name, dimensions)

    # Documents -------------------------------------------------------------
    def find_document(self, source: str, external_id: str) -> Document | None:
        with self._lock:
            for d in self._docs.values():
                if d.source == source and d.external_id == external_id:
                    return d
        return None

    def add_document(self, doc: Document, chunks: list[Chunk]) -> Document:
        with self._lock:
            doc.chunk_count = len(chunks)
            self._docs[doc.id] = doc
            for c in chunks:
                self._chunks[c.id] = c
                self._terms[c.id] = Counter(terms(c.content))
        return doc

    def get_document(self, document_id: str) -> Document | None:
        return self._docs.get(document_id)

    def list_documents(self) -> list[Document]:
        return sorted(self._docs.values(), key=lambda d: d.ingested_at, reverse=True)

    def delete_document(self, document_id: str) -> bool:
        with self._lock:
            if document_id not in self._docs:
                return False
            del self._docs[document_id]
            for cid in [c.id for c in self._chunks.values() if c.document_id == document_id]:
                del self._chunks[cid]
                del self._terms[cid]
        return True

    def get_chunk(self, chunk_id: str) -> tuple[Chunk, str] | None:
        c = self._chunks.get(chunk_id)
        return (c, self._docs[c.document_id].title) if c else None

    def get_chunks(self, document_id: str) -> list[Chunk]:
        return sorted(
            (c for c in self._chunks.values() if c.document_id == document_id), key=lambda c: c.chunk_index
        )

    # Retrieval -------------------------------------------------------------
    def vector_search(self, embedding: list[float], limit: int,
                      document_ids: list[str] | None = None) -> list[Hit]:
        allowed = set(document_ids) if document_ids is not None else None
        with self._lock:
            chunks = [c for c in self._chunks.values() if c.embedding is not None
                      and (allowed is None or c.document_id in allowed)]
            if not chunks:
                return []
            mat = np.asarray([c.embedding for c in chunks], dtype=np.float32)
            q = np.asarray(embedding, dtype=np.float32)
            denom = np.linalg.norm(mat, axis=1) * (np.linalg.norm(q) or 1.0)
            sims = (mat @ q) / np.where(denom == 0, 1.0, denom)
            order = np.argsort(-sims)[:limit]
            return [Hit(chunks[i], self._docs[chunks[i].document_id].title, float(sims[i])) for i in order]

    def lexical_search(self, query: str, limit: int, document_ids: list[str] | None = None) -> list[Hit]:
        q_terms = set(terms(query))
        allowed = set(document_ids) if document_ids is not None else None
        with self._lock:
            n = len(self._chunks)
            if not n or not q_terms:
                return []
            avg_len = sum(sum(t.values()) for t in self._terms.values()) / n
            df = Counter()
            for tf in self._terms.values():
                for t in q_terms:
                    if t in tf:
                        df[t] += 1
            scored: list[tuple[float, str]] = []
            for cid, tf in self._terms.items():
                if allowed is not None and self._chunks[cid].document_id not in allowed:
                    continue
                length = sum(tf.values())
                score = 0.0
                for t in q_terms:
                    f = tf.get(t, 0)
                    if not f:
                        continue
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    score += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * length / avg_len))
                if score > 0:
                    scored.append((score, cid))
            scored.sort(reverse=True)
            return [
                Hit(self._chunks[cid], self._docs[self._chunks[cid].document_id].title, s)
                for s, cid in scored[:limit]
            ]

    # Conversations ---------------------------------------------------------
    def create_conversation(self, title: str, user_id: str = ANONYMOUS_USER) -> str:
        cid = new_id()
        now = datetime.now(UTC).isoformat()
        self._conversations[cid] = {"title": title, "user_id": user_id, "created_at": now, "updated_at": now}
        self._messages[cid] = []
        return cid

    def conversation_exists(self, conversation_id: str) -> bool:
        return conversation_id in self._conversations

    def conversation_owner(self, conversation_id: str) -> str | None:
        c = self._conversations.get(conversation_id)
        return c["user_id"] if c else None

    def list_conversations(self, user_id: str | None, limit: int = 50) -> list[dict]:
        rows = [{"id": cid, "title": c["title"], "created_at": c["created_at"], "updated_at": c["updated_at"],
                 "messages": len(self._messages.get(cid, []))}
                for cid, c in self._conversations.items() if user_id is None or c["user_id"] == user_id]
        rows.sort(key=lambda r: r["updated_at"], reverse=True)
        return rows[:limit]

    def add_message(self, conversation_id, role, content, citations=None, model_id=None, latency_ms=None,
                    token_usage=None, tool_calls=None) -> str:
        mid = new_id()
        self._conversations[conversation_id]["updated_at"] = datetime.now(UTC).isoformat()
        self._messages[conversation_id].append(
            StoredMessage(mid, conversation_id, role, content, citations, model_id, latency_ms,
                          datetime.now(UTC).isoformat(), tool_calls)
        )
        return mid

    def get_messages(self, conversation_id: str) -> list[StoredMessage]:
        return list(self._messages.get(conversation_id, []))

    def record_eval_run(self, suite_name, model_id, config, total, metrics) -> str:
        rid = new_id()
        self._eval_runs.append({"id": rid, "suite_name": suite_name, "model_id": model_id, "metrics": metrics})
        return rid

    # Re-embedding ----------------------------------------------------------
    def iter_chunks(self) -> list[Chunk]:
        return list(self._chunks.values())

    def reset_embeddings(self, embedder_name: str, dimensions: int) -> None:
        for c in self._chunks.values():
            c.embedding = None
        self._embedder = (embedder_name, dimensions)

    def set_embeddings(self, pairs: list[tuple[str, list[float]]]) -> None:
        for cid, emb in pairs:
            self._chunks[cid].embedding = emb

    # Briefings ---------------------------------------------------------------
    def add_briefing(self, record: BriefingRecord) -> BriefingRecord:
        with self._lock:
            self._briefings[record.id] = copy.deepcopy(record)
        return record

    def get_briefing(self, briefing_id: str) -> BriefingRecord | None:
        b = self._briefings.get(briefing_id)
        return copy.deepcopy(b) if b else None

    def list_briefings(self, limit: int = 100) -> list[BriefingRecord]:
        items = sorted(self._briefings.values(), key=lambda b: b.created_at, reverse=True)[:limit]
        return [copy.deepcopy(b) for b in items]

    def find_briefing_by_sha256(self, sha256: str) -> BriefingRecord | None:
        for b in self._briefings.values():
            if b.sha256 == sha256:
                return copy.deepcopy(b)
        return None

    def delete_briefing(self, briefing_id: str) -> bool:
        with self._lock:
            return self._briefings.pop(briefing_id, None) is not None

    def add_schedule(self, record: ScheduleRecord) -> ScheduleRecord:
        with self._lock:
            self._schedules[record.id] = copy.deepcopy(record)
        return record

    def get_schedule(self, schedule_id: str) -> ScheduleRecord | None:
        s = self._schedules.get(schedule_id)
        return copy.deepcopy(s) if s else None

    def list_schedules(self) -> list[ScheduleRecord]:
        return [copy.deepcopy(s) for s in sorted(self._schedules.values(), key=lambda s: s.created_at)]

    def update_schedule(self, schedule_id, *, enabled=None, next_run_at=None) -> ScheduleRecord | None:
        with self._lock:
            s = self._schedules.get(schedule_id)
            if s is None:
                return None
            if enabled is not None:
                s.enabled = enabled
            if next_run_at is not None:
                s.next_run_at = next_run_at
            return copy.deepcopy(s)

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            return self._schedules.pop(schedule_id, None) is not None

    def claim_due_schedules(self, now: datetime, next_run) -> list[ScheduleRecord]:
        claimed = []
        with self._lock:
            for s in sorted(self._schedules.values(), key=lambda s: s.next_run_at):
                if s.enabled and s.next_run_at <= now:
                    claimed.append(copy.deepcopy(s))
                    s.next_run_at = next_run(s, now)
                    s.last_run_at = now
        return claimed

    def record_schedule_run(self, schedule_id, ran_at, briefing_id, error) -> None:
        with self._lock:
            s = self._schedules.get(schedule_id)
            if s is not None:
                s.last_run_at, s.last_briefing_id, s.last_error = ran_at, briefing_id, error

    def ping(self) -> None:
        return None

    def close(self) -> None:
        pass
