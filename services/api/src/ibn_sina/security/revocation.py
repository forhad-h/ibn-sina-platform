"""Token revocation: refuse a token before it expires.

Tokens are checked by signature and expiry, which can't take back a token that was stolen or belongs to someone
who left. The revocation list closes that gap, for both sign-in methods:

* ``jti:<id>``: one OIDC access token (its ``jti`` claim). Kept until the token would have expired anyway.
* ``sha256:<hex>``: one API token, by the SHA-256 it is configured with. It stays refused until removed.
* ``user:<name>``: everything issued to a user before a moment (``not_before``): "sign out everywhere", or a
  compromised account. Matches the OIDC ``preferred_username`` or ``sub``, or an API token's user. API tokens
  have no issue time, so they count as issued before any cut-off.

Signing out of the web page revokes the token it was using. Keycloak ending a session stops refresh, but an
access token stays valid until it expires (15 minutes in the development realm); the list closes that window.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

SINGLE_TOKEN_DEFAULT_TTL = timedelta(days=1)  # when a jti is revoked without knowing its expiry


@dataclass(frozen=True)
class Revocation:
    key: str
    revoked_by: str
    revoked_at: datetime
    not_before: datetime | None = None
    expires_at: datetime | None = None
    reason: str | None = None

    def to_dict(self) -> dict:
        kind, _, value = self.key.partition(":")
        return {"key": self.key, "kind": kind, "value": value if kind != "sha256" else value[:12] + "…",
                "revoked_by": self.revoked_by, "revoked_at": self.revoked_at.isoformat(),
                "not_before": self.not_before.isoformat() if self.not_before else None,
                "expires_at": self.expires_at.isoformat() if self.expires_at else None, "reason": self.reason}


class MemoryRevocationStore:
    def __init__(self) -> None:
        self._rows: dict[str, Revocation] = {}
        self._lock = threading.Lock()

    def put(self, r: Revocation) -> None:
        with self._lock:
            self._rows[r.key] = r
            now = datetime.now(UTC)
            for k in [k for k, v in self._rows.items() if v.expires_at and v.expires_at < now]:
                del self._rows[k]

    def get_many(self, keys: list[str]) -> list[Revocation]:
        with self._lock:
            return [self._rows[k] for k in keys if k in self._rows]

    def remove(self, key: str) -> bool:
        with self._lock:
            return self._rows.pop(key, None) is not None

    def list(self) -> list[Revocation]:
        with self._lock:
            return sorted(self._rows.values(), key=lambda r: r.revoked_at, reverse=True)


class PgRevocationStore:
    def __init__(self, pool) -> None:
        self._pool = pool

    def put(self, r: Revocation) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO revoked_tokens (key, not_before, expires_at, revoked_at, revoked_by, reason) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (key) DO UPDATE SET not_before = EXCLUDED.not_before, "
                "expires_at = EXCLUDED.expires_at, revoked_at = EXCLUDED.revoked_at, "
                "revoked_by = EXCLUDED.revoked_by, reason = EXCLUDED.reason",
                (r.key, r.not_before, r.expires_at, r.revoked_at, r.revoked_by, r.reason))
            conn.execute("DELETE FROM revoked_tokens WHERE expires_at IS NOT NULL AND expires_at < NOW()")

    def get_many(self, keys: list[str]) -> list[Revocation]:
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT * FROM revoked_tokens WHERE key = ANY(%s)", (keys,)).fetchall()
        return [_row(r) for r in rows]

    def remove(self, key: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("DELETE FROM revoked_tokens WHERE key = %s", (key,)).rowcount > 0

    def list(self) -> list[Revocation]:
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT * FROM revoked_tokens ORDER BY revoked_at DESC LIMIT 1000").fetchall()
        return [_row(r) for r in rows]


def _row(r) -> Revocation:
    return Revocation(r["key"], r["revoked_by"], r["revoked_at"], r["not_before"], r["expires_at"], r["reason"])


class RevocationList:
    """Checks keys against the store, with a short cache so a busy page doesn't hit the database on every call.
    ``cache_seconds`` bounds how long another process may take to notice a revocation."""

    def __init__(self, store, cache_seconds: float = 5.0) -> None:
        self.store, self.cache_seconds = store, cache_seconds
        self._cache: dict[tuple[str, ...], tuple[float, list[Revocation]]] = {}
        self._lock = threading.Lock()

    def revoked(self, *, token_id: str | None, users: tuple[str, ...], issued_at: datetime | None) -> Revocation | None:
        keys = ([token_id] if token_id else []) + [f"user:{u}" for u in users if u]
        if not keys:
            return None
        found = self._lookup(tuple(keys))
        for r in found:
            if r.key == token_id:
                return r
            if r.key.startswith("user:") and (issued_at is None or r.not_before is None or issued_at < r.not_before):
                return r
        return None

    def _lookup(self, keys: tuple[str, ...]) -> list[Revocation]:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(keys)
            if hit and now - hit[0] < self.cache_seconds:
                return hit[1]
        rows = self.store.get_many(list(keys))
        with self._lock:
            if len(self._cache) > 10_000:
                self._cache.clear()
            self._cache[keys] = (now, rows)
        return rows

    def add(self, key: str, by: str, *, reason: str | None = None, not_before: datetime | None = None,
            expires_at: datetime | None = None) -> Revocation:
        now = datetime.now(UTC)
        if key.startswith("user:"):
            not_before = not_before or now
        elif expires_at is None and key.startswith("jti:"):
            expires_at = now + SINGLE_TOKEN_DEFAULT_TTL
        r = Revocation(key, by, now, not_before, expires_at, reason)
        self.store.put(r)
        self.clear_cache()
        return r

    def remove(self, key: str) -> bool:
        ok = self.store.remove(key)
        self.clear_cache()
        return ok

    def list(self) -> list[Revocation]:
        return self.store.list()

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()


def build_revocations(store) -> RevocationList:
    pool = getattr(store, "pool", None)
    return RevocationList(PgRevocationStore(pool) if pool is not None else MemoryRevocationStore())
