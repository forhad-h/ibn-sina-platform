"""A hash-chained audit log of what the AI did and for whom.

Each record holds its sequence number, time, actor, action, target, outcome and details, plus the hash of the
record before it. Its own hash is SHA-256 over the canonical JSON of everything else (keys sorted, no spaces,
UTF-8), so changing, deleting or reordering any record breaks every hash after it, and ``verify`` names the
first broken record. Publishing the latest hash somewhere else (a ticket, another system) anchors the chain.

The format is written up in docs/phase-7.md as a candidate for bayt-al-hikma, where the reuse guide places the
shared audit log (al-Idrisi Plan 16, Nizam Plan 15), so the TypeScript platforms can verify the same chain.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

from ibn_sina.security import current

GENESIS = "0" * 64


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def record_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(canonical({k: v for k, v in record.items() if k != "hash"})).hexdigest()


def digest(text: str | None) -> str | None:
    """Questions and answers go into the log as digests, so the log proves what was said without becoming a
    second copy of classified content."""
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


class AuditStore(Protocol):
    def append(self, build) -> dict[str, Any]:
        """``build(seq, prev_hash)`` returns the record body; appended atomically with the chain."""

    def append_many(self, builds: list) -> list[dict[str, Any]]:
        """Several records in one atomic append, chained in order."""

    def records(self, after: int = 0, limit: int = 1000) -> list[dict[str, Any]]: ...


class MemoryAuditStore:
    def __init__(self) -> None:
        self._records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def append(self, build):
        return self.append_many([build])[0]

    def append_many(self, builds):
        with self._lock:
            out = []
            for build in builds:
                prev = self._records[-1]["hash"] if self._records else GENESIS
                rec = build(len(self._records) + 1, prev)
                rec["hash"] = record_hash(rec)
                self._records.append(rec)
                out.append(dict(rec))
            return out

    def records(self, after=0, limit=1000):
        with self._lock:
            return [dict(r) for r in self._records if r["seq"] > after][:limit]


class PgAuditStore:
    LOCK = 7_262_011  # advisory lock key: one appender at a time across processes

    def __init__(self, pool) -> None:
        self._pool = pool

    def append(self, build):
        return self.append_many([build])[0]

    def append_many(self, builds):
        from psycopg.types.json import Jsonb

        out = []
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (self.LOCK,))
            last = conn.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = ((last["seq"], last["hash"]) if last else (0, GENESIS))
            for build in builds:
                seq += 1
                rec = build(seq, prev)
                rec["hash"] = record_hash(rec)
                out.append(rec)
                prev = rec["hash"]
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO audit_log (seq, at, actor, action, record, hash, prev_hash) "
                                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                                [(r["seq"], r["at"], r["actor"]["user"], r["action"], Jsonb(r), r["hash"], r["prev"])
                                 for r in out])
        return out

    def records(self, after=0, limit=1000):
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT record FROM audit_log WHERE seq > %s ORDER BY seq LIMIT %s",
                                (after, limit)).fetchall()
        return [r["record"] for r in rows]


class _Pending:
    __slots__ = ("build", "record", "error", "done")

    def __init__(self, build) -> None:
        self.build, self.record, self.error, self.done = build, None, None, False


class AuditLog:
    """Appends are group-committed: while one append holds the chain, the records that arrive meanwhile wait and
    then go in together in a single transaction. Every caller still returns only after its own record is
    committed, so nothing is lost on a crash, but many requests share one lock and one round trip."""

    def __init__(self, store: AuditStore) -> None:
        self.store = store
        self._queue: list[_Pending] = []
        self._queue_lock = threading.Lock()
        self._write_lock = threading.Lock()

    def record(self, action: str, target: str | None = None, outcome: str = "ok",
               details: dict[str, Any] | None = None) -> dict[str, Any]:
        p = current()
        actor = {"user": p.user, "roles": list(p.roles), "method": p.method, "clearance": p.clearance}
        at = datetime.now(UTC).isoformat()

        def build(seq: int, prev: str) -> dict[str, Any]:
            return {"seq": seq, "at": at, "actor": actor, "action": action, "target": target, "outcome": outcome,
                    "details": json.loads(canonical(details or {})), "prev": prev}

        item = _Pending(build)
        with self._queue_lock:
            self._queue.append(item)
        with self._write_lock:
            if not item.done:
                with self._queue_lock:
                    batch, self._queue = self._queue, []
                try:
                    records = self.store.append_many([b.build for b in batch])
                    for b, rec in zip(batch, records, strict=True):
                        b.record = rec
                except Exception as exc:  # every caller in the batch sees the failure
                    for b in batch:
                        b.error = exc
                for b in batch:
                    b.done = True
        if item.error is not None:
            raise item.error
        return item.record

    def records(self, after: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        return self.store.records(after, limit)

    def verify(self) -> dict[str, Any]:
        prev, n, after = GENESIS, 0, 0
        while True:
            batch = self.store.records(after, 5000)
            if not batch:
                break
            for rec in batch:
                n += 1
                if rec.get("seq") != n:
                    return {"ok": False, "records": n - 1, "broken_at": rec.get("seq"),
                            "reason": f"expected record {n}, found {rec.get('seq')} (a record is missing)"}
                if rec.get("prev") != prev:
                    return {"ok": False, "records": n - 1, "broken_at": n,
                            "reason": "its link to the previous record does not match"}
                if record_hash(rec) != rec.get("hash"):
                    return {"ok": False, "records": n - 1, "broken_at": n,
                            "reason": "its contents do not match its hash (the record was changed)"}
                prev = rec["hash"]
            after = batch[-1]["seq"]
        return {"ok": True, "records": n, "head": prev if n else None}
