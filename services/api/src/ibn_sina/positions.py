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
from datetime import UTC, datetime, timedelta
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

    def count(self, since: datetime | None = None, until: datetime | None = None) -> int:
        """How many fixes fall in the window (to tell "nobody went dark" from "no data")."""

    def window(self, since: datetime | None = None, until: datetime | None = None,
               asset_type: str | None = None, limit: int = 200_000) -> list[Fix]:
        """Every fix in the window, oldest first (the input to anomaly detection)."""

    def verdicts(self, anomaly_ids: list[str]) -> dict[str, tuple[str, str]]:
        """Analysts' verdicts ("true" or "false", note) on anomalies, by anomaly id."""

    def set_verdict(self, anomaly_id: str, verdict: str, note: str = "") -> None: ...

    def gaps(self, min_gap: timedelta, since: datetime | None = None, until: datetime | None = None,
             bbox: tuple[float, float, float, float] | None = None, asset_type: str | None = None,
             limit: int = 50) -> list[Gap]:
        """Reporting gaps of at least ``min_gap`` between consecutive fixes of one asset that overlap
        [since, until], longest first. With ``until`` set, an asset whose last fix is ``min_gap`` or more before
        it is reported as still silent (``after`` is None). bbox filters on the fix before the gap."""


@dataclass
class Gap:
    before: Fix
    after: Fix | None  # None: still silent at ``as_of``
    as_of: datetime | None = None  # for a still-silent asset: the feed's latest fix from another asset

    def duration(self, until: datetime | None = None) -> timedelta:
        end = self.after.ts if self.after else (self.as_of or until or self.before.ts)
        return end - self.before.ts


def find_gaps(fixes: list[Fix], min_gap: timedelta, since: datetime | None, until: datetime | None,
              bbox, asset_type: str | None, limit: int) -> list[Gap]:
    """The shared gap logic over fixes already narrowed to the window (plus one fix either side)."""
    by_asset: dict[tuple[str, str], list[Fix]] = {}
    for f in fixes:
        if asset_type and f.asset_type != asset_type:
            continue
        by_asset.setdefault((f.source, f.external_id.lower()), []).append(f)
    # An asset counts as still silent only while its feed is demonstrably live: the same source must have a
    # later fix from some other asset, at least min_gap after the asset's last one. A feed that simply ends
    # (or a window with no data) says nothing about whether anyone went dark.
    live: dict[str, datetime] = {}
    for f in fixes:
        if until is None or f.ts <= until:
            live[f.source] = max(live.get(f.source, f.ts), f.ts)
    out: list[Gap] = []
    for track in by_asset.values():
        track.sort(key=lambda f: f.ts)
        for a, b in zip(track, track[1:], strict=False):
            if b.ts - a.ts >= min_gap and (since is None or b.ts >= since) and (until is None or a.ts <= until) \
                    and _in_bbox(a, bbox):
                out.append(Gap(a, b))
        last = max((f for f in track if until is None or f.ts <= until), key=lambda f: f.ts, default=None)
        if last is None or any(g.before is last for g in out):
            continue
        feed_latest = live.get(last.source)
        if until is not None and feed_latest is not None and feed_latest - last.ts >= min_gap \
                and _in_bbox(last, bbox) and (since is None or feed_latest >= since):
            out.append(Gap(last, None, feed_latest))
    out.sort(key=lambda g: g.duration(until), reverse=True)
    return out[:limit]


def _in_bbox(f: Fix, bbox) -> bool:
    if bbox is None:
        return True
    min_lon, min_lat, max_lon, max_lat = bbox
    lon_ok = (min_lon <= f.lon <= max_lon) if min_lon <= max_lon else (f.lon >= min_lon or f.lon <= max_lon)
    return lon_ok and min_lat <= f.lat <= max_lat


class MemoryPositionStore:
    def __init__(self) -> None:
        self._fixes: dict[str, Fix] = {}
        self._verdicts: dict[str, tuple[str, str]] = {}
        self._lock = threading.Lock()

    def verdicts(self, anomaly_ids):
        return {i: self._verdicts[i] for i in anomaly_ids if i in self._verdicts}

    def set_verdict(self, anomaly_id, verdict, note="") -> None:
        self._verdicts[anomaly_id] = (verdict, note)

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

    def count(self, since=None, until=None) -> int:
        with self._lock:
            return sum(1 for f in self._fixes.values()
                       if (since is None or f.ts >= since) and (until is None or f.ts <= until))

    def window(self, since=None, until=None, asset_type=None, limit=200_000) -> list[Fix]:
        with self._lock:
            out = [f for f in self._fixes.values() if (since is None or f.ts >= since)
                   and (until is None or f.ts <= until) and (asset_type is None or f.asset_type == asset_type)]
        out.sort(key=lambda f: f.ts)
        return out[:limit]

    def gaps(self, min_gap, since=None, until=None, bbox=None, asset_type=None, limit=50) -> list[Gap]:
        with self._lock:
            fixes = list(self._fixes.values())
        return find_gaps(fixes, min_gap, since, until, bbox, asset_type, limit)


class PgPositionStore:
    """Position events in Postgres (``position_events``; a TimescaleDB hypertable later)."""

    def __init__(self, pool) -> None:
        self._pool = pool

    def verdicts(self, anomaly_ids):
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT anomaly_id, verdict, note FROM anomaly_feedback WHERE anomaly_id = ANY(%s)",
                                (list(anomaly_ids),)).fetchall()
        return {r["anomaly_id"]: (r["verdict"], r["note"]) for r in rows}

    def set_verdict(self, anomaly_id, verdict, note="") -> None:
        with self._pool.connection() as conn:
            conn.execute("INSERT INTO anomaly_feedback (anomaly_id, verdict, note) VALUES (%s, %s, %s) "
                         "ON CONFLICT (anomaly_id) DO UPDATE SET verdict = EXCLUDED.verdict, note = EXCLUDED.note, "
                         "updated_at = NOW()", (anomaly_id, verdict, note))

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

    def count(self, since=None, until=None) -> int:
        with self._pool.connection() as conn:
            return conn.execute("SELECT count(*) AS n FROM position_events WHERE (%s::timestamptz IS NULL OR "
                                "ts >= %s) AND (%s::timestamptz IS NULL OR ts <= %s)",
                                (since, since, until, until)).fetchone()["n"]

    def window(self, since=None, until=None, asset_type=None, limit=200_000) -> list[Fix]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT event FROM position_events WHERE (%s::timestamptz IS NULL OR ts >= %s) AND "
                "(%s::timestamptz IS NULL OR ts <= %s) AND (%s::text IS NULL OR asset_type = %s) ORDER BY ts LIMIT %s",
                (since, since, until, until, asset_type, asset_type, limit)).fetchall()
        return [Fix.of(r["event"]) for r in rows]

    def gaps(self, min_gap, since=None, until=None, bbox=None, asset_type=None, limit=50) -> list[Gap]:
        # Consecutive fixes per asset with LAG; only pairs at least min_gap apart leave the database.
        conds, params = ["ts - prev_ts >= %s"], [min_gap]
        if since is not None:
            conds.append("ts >= %s")
            params.append(since)
        if until is not None:
            conds.append("prev_ts <= %s")
            params.append(until)
        type_cond, type_params = ("WHERE asset_type = %s", [asset_type]) if asset_type else ("", [])
        sql = (f"SELECT prev_event, event FROM (SELECT event, ts, LAG(ts) OVER w AS prev_ts, "
               f"LAG(event) OVER w AS prev_event FROM position_events {type_cond} "
               f"WINDOW w AS (PARTITION BY source, lower(external_id) ORDER BY ts)) t "
               f"WHERE prev_ts IS NOT NULL AND {' AND '.join(conds)}")
        tail_sql = (f"SELECT DISTINCT ON (source, lower(external_id)) event FROM position_events {type_cond} "
                    f"{'AND' if type_cond else 'WHERE'} ts <= %s ORDER BY source, lower(external_id), ts DESC")
        with self._pool.connection() as conn:
            pairs = conn.execute(sql, [*type_params, *params]).fetchall()
            tails = conn.execute(tail_sql, [*type_params, until]).fetchall() if until is not None else []
            live = {r["source"]: r["latest"] for r in conn.execute(
                "SELECT source, max(ts) AS latest FROM position_events WHERE ts <= %s GROUP BY source",
                (until,)).fetchall()} if until is not None else {}
        fixes: dict[str, Fix] = {}
        for r in pairs:
            for ev in (r["prev_event"], r["event"]):
                fixes.setdefault(ev["event_id"], Fix.of(ev))
        gaps = [Gap(fixes[r["prev_event"]["event_id"]], fixes[r["event"]["event_id"]]) for r in pairs]
        gaps = [g for g in gaps if _in_bbox(g.before, bbox)]
        befores = {g.before.event_id for g in gaps}
        for r in tails:
            last = Fix.of(r["event"])
            latest = live.get(last.source)
            if last.event_id not in befores and latest is not None and latest - last.ts >= min_gap \
                    and _in_bbox(last, bbox) and (since is None or latest >= since):
                gaps.append(Gap(last, None, latest))
        gaps.sort(key=lambda g: g.duration(until), reverse=True)
        return gaps[:limit]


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
