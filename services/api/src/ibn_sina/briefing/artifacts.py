"""Where rendered briefing files live. Local disk today; the interface matches what an S3/MinIO store
(README section 3) would need, so swapping one in is a matter of implementing three methods."""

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
