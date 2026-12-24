"""Where rendered briefing files live: local disk (one host), or Postgres when several API replicas share one
database (Kubernetes), so any replica can serve a briefing another rendered. The interface matches what an
S3/MinIO store (README section 3) would need, so swapping one in is a matter of implementing three methods."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Protocol


class ArtifactStore(Protocol):
    def save(self, briefing_id: str, created_at: datetime, data: bytes, extension: str) -> str: ...

    def load(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...


class LocalArtifactStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("artifact key escapes the artifact root")
        return path

    def save(self, briefing_id: str, created_at: datetime, data: bytes, extension: str) -> str:
        key = f"briefings/{created_at:%Y/%m}/{briefing_id}.{extension}"
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        return key

    def load(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class PgArtifactStore:
    """Briefing files in the ``briefing_artifacts`` table (a few hundred KB each), shared by every replica."""

    def __init__(self, pool) -> None:
        self._pool = pool

    def save(self, briefing_id: str, created_at: datetime, data: bytes, extension: str) -> str:
        key = f"briefings/{created_at:%Y/%m}/{briefing_id}.{extension}"
        with self._pool.connection() as conn:
            conn.execute("INSERT INTO briefing_artifacts (key, data) VALUES (%s, %s) "
                         "ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data", (key, data))
        return key

    def load(self, key: str) -> bytes:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT data FROM briefing_artifacts WHERE key = %s", (key,)).fetchone()
        if row is None:
            raise FileNotFoundError(key)
        return bytes(row["data"])

    def delete(self, key: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM briefing_artifacts WHERE key = %s", (key,))


def build_artifact_store(settings, store) -> ArtifactStore:
    kind = settings.artifact_store
    pool = getattr(store, "pool", None)
    if kind == "postgres":
        if pool is None:
            raise ValueError("IBN_SINA_ARTIFACT_STORE=postgres needs IBN_SINA_STORE=postgres")
        return PgArtifactStore(pool)
    return LocalArtifactStore(settings.data_dir)
