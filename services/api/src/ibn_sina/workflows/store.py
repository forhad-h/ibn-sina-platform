"""Where workflow runs live: their state (one JSON document per run) and the event log the UI streams."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol


class WorkflowNotFound(LookupError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat()


class WorkflowStore(Protocol):
    def create(self, kind: str, question: str, state: dict[str, Any]) -> dict[str, Any]: ...

    def get(self, run_id: str) -> dict[str, Any]: ...

    def list(self, limit: int = 50) -> list[dict[str, Any]]: ...

    def save(self, run_id: str, status: str, state: dict[str, Any]) -> None: ...

    def add_event(self, run_id: str, event: dict[str, Any]) -> int:
        """Append an event; returns its sequence number (1, 2, ...)."""

    def events(self, run_id: str, after: int = 0) -> list[dict[str, Any]]: ...


class MemoryWorkflowStore:
    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def create(self, kind, question, state):
        run_id = str(uuid.uuid4())
        run = {"id": run_id, "kind": kind, "question": question, "status": "running", "state": state,
               "created_at": _now(), "updated_at": _now()}
        with self._lock:
            self._runs[run_id] = run
            self._events[run_id] = []
        return dict(run)

    def get(self, run_id):
        with self._lock:
            if run_id not in self._runs:
                raise WorkflowNotFound(run_id)
            return dict(self._runs[run_id])

    def list(self, limit=50):
        with self._lock:
            runs = sorted(self._runs.values(), key=lambda r: r["created_at"], reverse=True)
        return [{**{k: v for k, v in r.items() if k != "state"}, "clearance": r["state"].get("clearance"),
                 "owner": r["state"].get("owner")} for r in runs[:limit]]

    def save(self, run_id, status, state):
        with self._lock:
            if run_id not in self._runs:
                raise WorkflowNotFound(run_id)
            self._runs[run_id].update(status=status, state=state, updated_at=_now())

    def add_event(self, run_id, event):
        with self._lock:
            log = self._events[run_id]
            seq = len(log) + 1
            log.append({**event, "seq": seq, "at": _now()})
            return seq

    def events(self, run_id, after=0):
        with self._lock:
            if run_id not in self._events:
                raise WorkflowNotFound(run_id)
            return [e for e in self._events[run_id] if e["seq"] > after]


class PgWorkflowStore:
    def __init__(self, pool) -> None:
        self._pool = pool
        self._lock = threading.Lock()  # serialises sequence numbers within this process

    def create(self, kind, question, state):
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO workflow_runs (kind, question, status, state) VALUES (%s, %s, 'running', %s) "
                "RETURNING id::text AS id, kind, question, status, state, created_at, updated_at",
                (kind, question, Jsonb(state))).fetchone()
        return _row(row)

    def get(self, run_id):
        try:
            uuid.UUID(run_id)
        except ValueError as exc:
            raise WorkflowNotFound(run_id) from exc
        with self._pool.connection() as conn:
            row = conn.execute("SELECT id::text AS id, kind, question, status, state, created_at, updated_at "
                               "FROM workflow_runs WHERE id = %s", (run_id,)).fetchone()
        if row is None:
            raise WorkflowNotFound(run_id)
        return _row(row)

    def list(self, limit=50):
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT id::text AS id, kind, question, status, created_at, updated_at, "
                                "state->>'clearance' AS clearance, state->>'owner' AS owner FROM workflow_runs "
                                "ORDER BY created_at DESC "
                                "LIMIT %s", (limit,)).fetchall()
        return [_row(r) for r in rows]

    def save(self, run_id, status, state):
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            n = conn.execute("UPDATE workflow_runs SET status = %s, state = %s, updated_at = NOW() WHERE id = %s",
                             (status, Jsonb(state), run_id)).rowcount
        if not n:
            raise WorkflowNotFound(run_id)

    def add_event(self, run_id, event):
        from psycopg.types.json import Jsonb

        with self._lock, self._pool.connection() as conn, conn.transaction():
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM workflow_events WHERE run_id = %s",
                               (run_id,)).fetchone()["n"]
            conn.execute("INSERT INTO workflow_events (run_id, seq, event) VALUES (%s, %s, %s)",
                         (run_id, seq, Jsonb({**event, "seq": seq, "at": _now()})))
        return seq

    def events(self, run_id, after=0):
        self.get(run_id)
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT event FROM workflow_events WHERE run_id = %s AND seq > %s ORDER BY seq",
                                (run_id, after)).fetchall()
        return [r["event"] for r in rows]


def _row(r) -> dict[str, Any]:
    d = dict(r)
    for k in ("created_at", "updated_at"):
        if isinstance(d.get(k), datetime):
            d[k] = d[k].isoformat()
    return d
