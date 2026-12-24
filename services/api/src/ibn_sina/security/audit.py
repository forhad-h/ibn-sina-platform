"""A hash-chained audit log of what the AI did and for whom.

Each record holds its sequence number, time, actor, action, target, outcome and details, plus the hash of the
record before it (``prev``). The chain follows bayt-al-hikma's shared audit log (``/audit``, 0.9.0), so the
TypeScript platforms verify Ibn Sina's chain with the same code: a record's hash is
``sha256(prev + "\n" + canonical_json(record))``, hex, where the record is every stored field except ``prev`` and
``hash``, and ``prev`` is empty for the first record. Changing, deleting or reordering a record breaks the chain,
and ``verify`` names the first broken record. Publishing the latest hash somewhere else anchors the chain.

Chains written before this format (each hash over the whole record including ``prev``, first ``prev`` 64 zeros)
still verify: older records may open a chain, and the first record in the shared format links to the last of them.
``export_chain`` writes the shared-format part for bayt-al-hikma's ``verifyAuditChain``.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

from ibn_sina.security import current

GENESIS = "0" * 64  # the first "prev" of a chain in the earlier format
FORMAT = "bayt-al-hikma/audit@0.9"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def _js_number(x: float) -> str:
    """A float the way JavaScript's JSON.stringify writes it (shortest round-trip digits, its exponent rules)."""
    if not math.isfinite(x):
        raise TypeError("audit records cannot hold NaN or Infinity")
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    mantissa, _, exp = repr(abs(x)).lower().partition("e")
    whole, _, frac = mantissa.partition(".")
    digits = (whole + frac).lstrip("0")
    point = len(whole) + (int(exp) if exp else 0) - (len(whole + frac) - len((whole + frac).lstrip("0")))
    digits = digits.rstrip("0") or "0"
    k, n = len(digits), point  # value = 0.digits * 10**n
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * -n + digits
    e = n - 1
    body = digits[0] + ("." + digits[1:] if k > 1 else "")
    return f"{sign}{body}e{'+' if e > 0 else '-'}{abs(e)}"


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_normalize(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _encode(value: Any, out: list[str]) -> None:
    if value is None or value is True or value is False:
        out.append({None: "null", True: "true", False: "false"}[value])
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, float):
        out.append(_js_number(value))
    elif isinstance(value, str):
        out.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, list):
        out.append("[")
        for i, v in enumerate(value):
            if i:
                out.append(",")
            _encode(v, out)
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        for i, k in enumerate(sorted(value)):
            if i:
                out.append(",")
            out.append(json.dumps(k, ensure_ascii=False) + ":")
            _encode(value[k], out)
        out.append("}")
    else:
        out.append(json.dumps(str(value), ensure_ascii=False))


def canonical_json(record: Any) -> str:
    """bayt-al-hikma's ``canonicalJson``: JSON with keys sorted at every level and no spaces, numbers and strings
    written exactly as JavaScript writes them, so both languages hash the same bytes."""
    out: list[str] = []
    _encode(_normalize(record), out)
    return "".join(out)


def chain_hash(prev: str | None, record: dict[str, Any]) -> str:
    """bayt-al-hikma's ``auditHash``: the hash of ``record`` chained after the record whose hash is ``prev``."""
    body = {k: v for k, v in record.items() if k not in ("prev", "hash")}
    return hashlib.sha256(f"{prev or ''}\n{canonical_json(body)}".encode()).hexdigest()


def legacy_hash(record: dict[str, Any]) -> str:
    """The earlier format: SHA-256 over the canonical JSON of every field except ``hash`` (``prev`` included)."""
    return hashlib.sha256(canonical({k: v for k, v in record.items() if k != "hash"})).hexdigest()


record_hash = legacy_hash  # kept for callers of the earlier name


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
                prev = self._records[-1]["hash"] if self._records else None
                rec = build(len(self._records) + 1, prev)
                rec["hash"] = chain_hash(prev, rec)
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
            seq, prev = ((last["seq"], last["hash"]) if last else (0, None))
            for build in builds:
                seq += 1
                rec = build(seq, prev)
                rec["hash"] = chain_hash(prev, rec)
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
        prev: str | None = None
        n, after, legacy, shared = 0, 0, True, 0
        while True:
            batch = self.store.records(after, 5000)
            if not batch:
                break
            for rec in batch:
                n += 1
                if rec.get("seq") != n:
                    return {"ok": False, "records": n - 1, "broken_at": rec.get("seq"),
                            "reason": f"expected record {n}, found {rec.get('seq')} (a record is missing)"}
                expected_prev = GENESIS if (n == 1 and rec.get("prev") == GENESIS) else prev
                if rec.get("prev") != expected_prev:
                    return {"ok": False, "records": n - 1, "broken_at": n,
                            "reason": "its link to the previous record does not match"}
                if chain_hash(rec.get("prev"), rec) == rec.get("hash"):
                    legacy, shared = False, shared + 1
                elif not (legacy and legacy_hash(rec) == rec.get("hash")):
                    return {"ok": False, "records": n - 1, "broken_at": n,
                            "reason": "its contents do not match its hash (the record was changed)"}
                prev = rec["hash"]
            after = batch[-1]["seq"]
        return {"ok": True, "records": n, "head": prev if n else None, "format": FORMAT,
                "earlier_format_records": n - shared}

    def export_chain(self) -> dict[str, Any]:
        """The records in the shared format as bayt-al-hikma's ``verifyAuditChain`` reads them: ``rows`` of
        ``{prevHash, hash, record}``, with ``anchor`` the hash before the first row (the last record in the earlier
        format, if the chain began with some; otherwise null)."""
        anchor: str | None = None
        rows: list[dict[str, Any]] = []
        after = 0
        while True:
            batch = self.store.records(after, 5000)
            if not batch:
                break
            for rec in batch:
                if not rows and chain_hash(rec.get("prev"), rec) != rec.get("hash"):
                    anchor = rec["hash"]  # still in the earlier-format prefix
                    continue
                rows.append({"prevHash": rec.get("prev"), "hash": rec["hash"],
                             "record": {k: v for k, v in rec.items() if k not in ("prev", "hash")}})
            after = batch[-1]["seq"]
        return {"format": FORMAT, "anchor": anchor, "rows": rows}
