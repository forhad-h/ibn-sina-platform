"""Upstream tracks: position events v1, the wire format shared by the five platforms.

al-Idrisi, Ibn Majid and Nizam al-Mulk exchange position fixes as *position event v1*
(``spec/position-event.v1.schema.json``, copied from bayt-al-hikma at a pinned tag). Ibn Sina accepts the same
events (``POST /api/positions``, ``ibn-sina positions import``), validates every one against that schema, keeps
them, and answers questions such as "where was the Kestrel Dawn last seen?" by joining a fix's
(source, external_id) to an entity's identifiers: a vessel's MMSI, an aircraft's ICAO24 address or registration.

This is the read side only. Ibn Sina never edits a track; a feed that sends the same ``event_id`` twice keeps the
first copy.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from importlib import resources
from typing import Any, Protocol

ASSET_TYPES = ("vehicle", "aircraft", "vessel", "person", "other")
# Which entity identifiers can name a tracked asset's external_id.
IDENTIFIER_KEYS = {"vessel": ("mmsi",), "aircraft": ("icao24", "registration")}


class InvalidPositionEvent(ValueError):
    pass


@lru_cache
def _validator():
    from jsonschema import Draft202012Validator, FormatChecker

    schema = json.loads(resources.files("ibn_sina.spec").joinpath("position-event.v1.schema.json").read_text())
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate(event: dict[str, Any]) -> list[str]:
    """Problems with ``event`` as a position event v1 (empty when it is valid)."""
    errors = sorted(_validator().iter_errors(event), key=lambda e: list(e.absolute_path))
    out = []
    for e in errors:
        where = ".".join(str(p) for p in e.absolute_path) or "event"
        out.append(f"{where}: {e.message}")
    return out


@dataclass
class Fix:
    event_id: str
    source: str
    external_id: str
    asset_type: str
    ts: datetime
    lat: float
    lon: float
    callsign: str | None = None
    speed_mps: float | None = None
    heading_deg: float | None = None
    altitude_m: float | None = None
    event: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def of(cls, event: dict[str, Any]) -> Fix:
        problems = validate(event)
        if problems:
            raise InvalidPositionEvent("; ".join(problems[:5]))
        ts = datetime.fromisoformat(event["ts"].replace("Z", "+00:00"))
        return cls(event["event_id"], event["source"], event["external_id"], event["asset_type"], ts.astimezone(UTC),
                   float(event["lat"]), float(event["lon"]), event.get("callsign"), event.get("speed_mps"),
                   event.get("heading_deg"), event.get("altitude_m"), event)

    def to_dict(self) -> dict[str, Any]:
        return {"event_id": self.event_id, "source": self.source, "external_id": self.external_id,
                "asset_type": self.asset_type, "ts": self.ts.isoformat().replace("+00:00", "Z"), "lat": self.lat,
                "lon": self.lon, "callsign": self.callsign, "speed_mps": self.speed_mps,
                "heading_deg": self.heading_deg, "altitude_m": self.altitude_m,
                "asset_metadata": self.event.get("asset_metadata") or {}}


@dataclass
class IngestReport:
    accepted: int = 0
    duplicates: int = 0
    rejected: list[dict[str, Any]] = field(default_factory=list)  # {"index", "event_id", "errors"}


class PositionStore(Protocol):
    def add(self, fixes: list[Fix]) -> int:
        """Store fixes; returns how many were new (event_id not seen before)."""

    def query(self, assets: list[tuple[str | None, str]], since: datetime | None = None,
              until: datetime | None = None, bbox: tuple[float, float, float, float] | None = None,
              limit: int = 200, imos: list[str] | None = None) -> list[Fix]:
        """Fixes for (asset_type or None, external_id) pairs, or whose asset_metadata carries one of ``imos``,
        newest first. bbox = (min_lon, min_lat, max_lon, max_lat)."""

    def stats(self) -> dict[str, Any]: ...


def _in_bbox(f: Fix, bbox) -> bool:
    if bbox is None:
        return True
    min_lon, min_lat, max_lon, max_lat = bbox
    lon_ok = (min_lon <= f.lon <= max_lon) if min_lon <= max_lon else (f.lon >= min_lon or f.lon <= max_lon)
    return lon_ok and min_lat <= f.lat <= max_lat


class MemoryPositionStore:
    def __init__(self) -> None:
        self._fixes: dict[str, Fix] = {}
        self._lock = threading.Lock()

    def add(self, fixes: list[Fix]) -> int:
        new = 0
        with self._lock:
            for f in fixes:
                if f.event_id not in self._fixes:
                    self._fixes[f.event_id] = f
                    new += 1
        return new

    def query(self, assets, since=None, until=None, bbox=None, limit=200, imos=None) -> list[Fix]:
        wanted = {(t, e.lower()) for t, e in assets}
        imo_set = {str(i) for i in imos or []}
        out = [f for f in self._fixes.values()
               if ((f.asset_type, f.external_id.lower()) in wanted or (None, f.external_id.lower()) in wanted
                   or (imo_set and str((f.event.get("asset_metadata") or {}).get("imo", "")) in imo_set))
               and (since is None or f.ts >= since) and (until is None or f.ts <= until) and _in_bbox(f, bbox)]
        out.sort(key=lambda f: f.ts, reverse=True)
        return out[:limit]

    def stats(self) -> dict[str, Any]:
        return {"fixes": len(self._fixes), "assets": len({(f.source, f.external_id) for f in self._fixes.values()})}


class PgPositionStore:
    """Position events in Postgres (``position_events``; a TimescaleDB hypertable later)."""

    def __init__(self, pool) -> None:
        self._pool = pool

    def add(self, fixes: list[Fix]) -> int:
        from psycopg.types.json import Jsonb

        if not fixes:
            return 0
        ids = [f.event_id for f in fixes]
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            before = cur.execute("SELECT count(*) AS n FROM position_events WHERE event_id = ANY(%s)",
                                 (ids,)).fetchone()["n"]
            cur.executemany(
                "INSERT INTO position_events (event_id, source, external_id, asset_type, ts, lat, lon, callsign, "
                "speed_mps, heading_deg, altitude_m, event) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (event_id) DO NOTHING",
                [(f.event_id, f.source, f.external_id, f.asset_type, f.ts, f.lat, f.lon, f.callsign, f.speed_mps,
                  f.heading_deg, f.altitude_m, Jsonb(f.event)) for f in fixes],
            )
            return len(set(ids)) - before

    def query(self, assets, since=None, until=None, bbox=None, limit=200, imos=None) -> list[Fix]:
        if not assets and not imos:
            return []
        conds, params = [], []
        ors = []
        if imos:
            ors.append("event->'asset_metadata'->>'imo' = ANY(%s)")
            params.append([str(i) for i in imos])
        for t, ext in assets:
            if t is None:
                ors.append("lower(external_id) = %s")
                params.append(ext.lower())
            else:
                ors.append("(asset_type = %s AND lower(external_id) = %s)")
                params += [t, ext.lower()]
        conds.append("(" + " OR ".join(ors) + ")")
        if since is not None:
            conds.append("ts >= %s")
            params.append(since)
        if until is not None:
            conds.append("ts <= %s")
            params.append(until)
        if bbox is not None:
            min_lon, min_lat, max_lon, max_lat = bbox
            conds.append("lat BETWEEN %s AND %s")
            params += [min_lat, max_lat]
            if min_lon <= max_lon:
                conds.append("lon BETWEEN %s AND %s")
                params += [min_lon, max_lon]
            else:
                conds.append("(lon >= %s OR lon <= %s)")
                params += [min_lon, max_lon]
        with self._pool.connection() as conn:
            rows = conn.execute(f"SELECT event FROM position_events WHERE {' AND '.join(conds)} "
                                "ORDER BY ts DESC LIMIT %s", [*params, limit]).fetchall()
        return [Fix.of(r["event"]) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._pool.connection() as conn:
            r = conn.execute("SELECT count(*) AS fixes, count(DISTINCT (source, external_id)) AS assets "
                             "FROM position_events").fetchone()
        return {"fixes": r["fixes"], "assets": r["assets"]}


def ingest(store: PositionStore, events: list[Any]) -> IngestReport:
    report = IngestReport()
    fixes: list[Fix] = []
    seen: set[str] = set()
    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            report.rejected.append({"index": i, "event_id": None, "errors": ["event: not an object"]})
            continue
        try:
            fix = Fix.of(ev)
        except InvalidPositionEvent as exc:
            report.rejected.append({"index": i, "event_id": ev.get("event_id"), "errors": str(exc).split("; ")})
            continue
        if fix.event_id in seen:
            report.duplicates += 1
            continue
        seen.add(fix.event_id)
        fixes.append(fix)
    new = store.add(fixes)
    report.accepted = new
    report.duplicates += len(fixes) - new
    return report


def load_jsonl(text: str) -> list[Any]:
    out = []
    for n, line in enumerate(text.splitlines(), start=1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise InvalidPositionEvent(f"line {n} is not valid JSON") from exc
    return out


def asset_keys(entity) -> list[tuple[str, str]]:
    """(asset_type, external_id) pairs that identify an entity's tracks."""
    keys = []
    for key in IDENTIFIER_KEYS.get(entity.entity_type, ()):
        for value in entity.identifiers.get(key, []):
            keys.append((entity.entity_type, str(value)))
    return keys
