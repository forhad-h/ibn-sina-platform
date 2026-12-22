"""Phase 5: anomaly detection over position events (AIS and ADS-B tracks).

Detectors are explainable rules with thresholds taken from the kind of policy the sample corpus describes
(a vessel is dark after hours without AIS; a jump of more than 20 nautical miles between consecutive reports
is a possible spoofing case). Each anomaly names the fixes it rests on, so an analyst or the research assistant
can cite them, and carries a plain-language explanation built from those fixes. Analysts mark anomalies true or
false; ``eval-anomalies`` backtests the detectors against labelled tracks.

* ``dark``             - one asset stopped reporting for ``dark_hours`` or more (high above ``dark_high_hours``)
* ``position_jump``    - consecutive fixes further apart than ``jump_nm`` at an impossible implied speed
* ``coordinated_dark`` - two assets went dark at overlapping times close to each other (a possible unreported
                         ship-to-ship transfer or meeting)
* ``encounter``        - two vessels stayed within ``encounter_nm`` of each other at low speed for
                         ``encounter_minutes`` or more with AIS on (a possible transfer at sea)
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ibn_sina.positions import Fix

ANOMALY_TYPES = ("dark", "position_jump", "coordinated_dark", "encounter")
SEVERITIES = ("low", "medium", "high")
KNOT = 0.514444  # m/s
EARTH_NM = 3440.065


@dataclass
class Thresholds:
    dark_hours: float = 2.0
    dark_high_hours: float = 6.0
    jump_nm: float = 20.0
    max_speed_kn: dict[str, float] = field(default_factory=lambda: {"vessel": 50.0, "aircraft": 700.0,
                                                                    "vehicle": 120.0, "person": 15.0,
                                                                    "other": 200.0})
    coordinated_nm: float = 3.0
    coordinated_overlap_minutes: float = 30.0
    encounter_nm: float = 0.5
    encounter_speed_kn: float = 2.0
    encounter_minutes: float = 60.0
    encounter_bin_minutes: float = 15.0
    encounter_max_gap_minutes: float = 60.0  # a run continues across reports this far apart (sparse AIS)


@dataclass
class Anomaly:
    id: str
    type: str
    severity: str
    score: float
    start: datetime
    end: datetime
    assets: list[dict[str, str]]
    lat: float
    lon: float
    explanation: str
    evidence: list[str]  # event ids of the fixes the anomaly rests on
    details: dict[str, Any] = field(default_factory=dict)
    verdict: str | None = None  # analyst feedback: "true" | "false"
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["start"] = _iso(self.start)
        d["end"] = _iso(self.end)
        return d


def nm_between(a: Fix, b: Fix) -> float:
    """Great-circle distance in nautical miles."""
    return nm(a.lat, a.lon, b.lat, b.lon)


def nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_NM * math.asin(min(1.0, math.sqrt(h)))


def _iso(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def _when(t: datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M UTC")


def _dur(td: timedelta) -> str:
    h, m = divmod(round(td.total_seconds() / 60), 60)
    return f"{h} hours {m} minutes" if h and m else f"{h} hours" if h else f"{m} minutes"


def _pos(f: Fix) -> str:
    return f"{abs(f.lat):.4f}°{'N' if f.lat >= 0 else 'S'}, {abs(f.lon):.4f}°{'E' if f.lon >= 0 else 'W'}"


def _anomaly_id(kind: str, evidence: list[str]) -> str:
    return hashlib.sha1((kind + "|" + "|".join(sorted(evidence))).encode()).hexdigest()[:16]


def _speed_kn(f: Fix) -> float | None:
    return None if f.speed_mps is None else f.speed_mps / KNOT


class Detector:
    def __init__(self, thresholds: Thresholds | None = None, namer: Callable[[Fix], str] | None = None) -> None:
        self.t = thresholds or Thresholds()
        self.namer = namer or (lambda f: (f.callsign or f.external_id))

    def _asset(self, f: Fix) -> dict[str, str]:
        return {"name": self.namer(f), "source": f.source, "external_id": f.external_id, "asset_type": f.asset_type}

    def detect(self, fixes: list[Fix], types: list[str] | None = None) -> list[Anomaly]:
        tracks: dict[tuple[str, str], list[Fix]] = defaultdict(list)
        for f in fixes:
            tracks[(f.source, f.external_id.lower())].append(f)
        for tr in tracks.values():
            tr.sort(key=lambda f: f.ts)
        wanted = set(types or ANOMALY_TYPES)
        out: list[Anomaly] = []
        dark = self._dark(tracks)
        if "dark" in wanted:
            out += dark
        if "position_jump" in wanted:
            out += self._jumps(tracks)
        if "coordinated_dark" in wanted:
            out += self._coordinated(dark)
        if "encounter" in wanted:
            out += self._encounters(tracks)
        out.sort(key=lambda a: (SEVERITIES.index(a.severity), a.score), reverse=True)
        return out

    # ------------------------------------------------------------------------------------------------------
    def _dark(self, tracks) -> list[Anomaly]:
        out = []
        for tr in tracks.values():
            for a, b in zip(tr, tr[1:], strict=False):
                gap = b.ts - a.ts
                hours = gap.total_seconds() / 3600
                if hours < self.t.dark_hours:
                    continue
                moved = nm_between(a, b)
                high = hours > self.t.dark_high_hours
                name = self.namer(a)
                text = (f"{name} sent no position reports for {_dur(gap)} ({hours:.1f} hours), from {_when(a.ts)} "
                        f"to {_when(b.ts)}" + (", longer than the 6-hour dark-vessel threshold" if high else "") +
                        f". It went silent at {_pos(a)} and reappeared {moved:.1f} nautical miles away.")
                out.append(Anomaly(_anomaly_id("dark", [a.event_id, b.event_id]), "dark", "high" if high else "medium",
                                   round(min(1.0, hours / 12), 3), a.ts, b.ts, [self._asset(a)], a.lat, a.lon, text,
                                   [a.event_id, b.event_id], {"hours": round(hours, 2), "moved_nm": round(moved, 2)}))
        return out

    def _jumps(self, tracks) -> list[Anomaly]:
        out = []
        for tr in tracks.values():
            limit = self.t.max_speed_kn.get(tr[0].asset_type, self.t.max_speed_kn["other"])

            def impossible(a: Fix, b: Fix, limit: float = limit) -> tuple[float, float] | None:
                dist = nm_between(a, b)
                hours = (b.ts - a.ts).total_seconds() / 3600
                implied = dist / hours if hours > 0 else math.inf
                return (dist, implied) if dist > self.t.jump_nm and implied > limit else None

            i = 0
            while i < len(tr) - 1:
                a, b = tr[i], tr[i + 1]
                hop = impossible(a, b)
                if hop is None:
                    i += 1
                    continue
                c = tr[i + 2] if i + 2 < len(tr) else None
                back = impossible(b, c) if c is not None else None
                name = self.namer(a)
                if back is not None and impossible(a, c) is None:
                    # Out and straight back: one report is the outlier, not two separate jumps.
                    dist = max(hop[0], back[0])
                    text = (f"One position report for {name}, at {_when(b.ts)}, placed it {dist:.1f} nautical miles "
                            f"away from the reports either side ({_when(a.ts)} and {_when(c.ts)}), at {_pos(b)}. "
                            f"Getting there and back would need about {min(hop[1], back[1]):.0f} knots, more than a "
                            f"{a.asset_type} can make ({limit:.0f} knots), so that report is likely spoofed or wrong.")
                    ev = [a.event_id, b.event_id, c.event_id]
                    out.append(Anomaly(_anomaly_id("position_jump", ev), "position_jump", "high",
                                       round(min(1.0, min(hop[1], back[1]) / (limit * 4)), 3), a.ts, c.ts,
                                       [self._asset(a)], b.lat, b.lon, text, ev,
                                       {"distance_nm": round(dist, 2), "suspect_event_id": b.event_id,
                                        "implied_speed_kn": round(min(hop[1], back[1]), 1)}))
                    i += 2
                    continue
                dist, implied = hop
                speed = "instantly" if math.isinf(implied) else f"at an implied {implied:.0f} knots"
                text = (f"{name}'s reported position jumped {dist:.1f} nautical miles between {_when(a.ts)} and "
                        f"{_when(b.ts)}, {speed}, from {_pos(a)} to {_pos(b)}. That is faster than a "
                        f"{a.asset_type} can move ({limit:.0f} knots), so one of the reports is likely spoofed or "
                        f"wrong.")
                score = 1.0 if math.isinf(implied) else round(min(1.0, implied / (limit * 4)), 3)
                out.append(Anomaly(_anomaly_id("position_jump", [a.event_id, b.event_id]), "position_jump", "high",
                                   score, a.ts, b.ts, [self._asset(a)], b.lat, b.lon, text, [a.event_id, b.event_id],
                                   {"distance_nm": round(dist, 2),
                                    "implied_speed_kn": None if math.isinf(implied) else round(implied, 1)}))
                i += 1
        return out

    def _coordinated(self, dark: list[Anomaly]) -> list[Anomaly]:
        out = []
        overlap_min = timedelta(minutes=self.t.coordinated_overlap_minutes)
        for i, a in enumerate(dark):
            for b in dark[i + 1:]:
                if a.assets[0]["external_id"] == b.assets[0]["external_id"]:
                    continue
                overlap = min(a.end, b.end) - max(a.start, b.start)
                if overlap < overlap_min:
                    continue
                apart = nm(a.lat, a.lon, b.lat, b.lon)
                if apart > self.t.coordinated_nm:
                    continue
                first, second = sorted((a, b), key=lambda x: x.start)
                lag = second.start - first.start
                together = "at the same time" if lag < timedelta(minutes=1) else f"within {_dur(lag)} of each other"
                text = (f"{first.assets[0]['name']} and {second.assets[0]['name']} both stopped reporting {together}, "
                        f"{apart:.1f} nautical miles apart, "
                        f"and stayed silent together for {_dur(overlap)} ({_when(max(a.start, b.start))} to "
                        f"{_when(min(a.end, b.end))}). Going dark together is consistent with an unreported meeting "
                        f"or ship-to-ship transfer.")
                ev = a.evidence + b.evidence
                out.append(Anomaly(_anomaly_id("coordinated_dark", ev), "coordinated_dark", "high",
                                   round(min(1.0, overlap.total_seconds() / 3600 / 6), 3), max(a.start, b.start),
                                   min(a.end, b.end), first.assets + second.assets, first.lat, first.lon, text, ev,
                                   {"distance_nm": round(apart, 2),
                                    "overlap_hours": round(overlap.total_seconds() / 3600, 2)}))
        return out

    def _encounters(self, tracks) -> list[Anomaly]:
        """Close, slow vessel pairs per time bin (a grid narrows the pairs), merged into continuous runs."""
        bin_s = self.t.encounter_bin_minutes * 60
        cell = max(self.t.encounter_nm / 60 * 2, 0.01)  # degrees of latitude, roughly twice the radius
        slow: dict[int, dict[tuple, Fix]] = defaultdict(dict)  # bin -> asset -> latest slow fix in that bin
        for key, tr in tracks.items():
            if tr[0].asset_type != "vessel":
                continue
            for f in tr:
                kn = _speed_kn(f)
                if kn is not None and kn <= self.t.encounter_speed_kn:
                    slow[int(f.ts.timestamp() // bin_s)][key] = f
        close: dict[tuple, list[tuple[int, Fix, Fix]]] = defaultdict(list)
        for b, fixes in slow.items():
            grid: dict[tuple[int, int], list[tuple]] = defaultdict(list)
            for key, f in fixes.items():
                grid[(int(f.lat // cell), int(f.lon // cell))].append(key)
            for (gy, gx), keys in grid.items():
                near = [k for dy in (-1, 0, 1) for dx in (-1, 0, 1) for k in grid.get((gy + dy, gx + dx), [])]
                for k1 in keys:
                    for k2 in near:
                        if k1 < k2 and nm_between(fixes[k1], fixes[k2]) <= self.t.encounter_nm:
                            close[(k1, k2)].append((b, fixes[k1], fixes[k2]))
        out = []
        need = timedelta(minutes=self.t.encounter_minutes)
        max_gap = timedelta(minutes=self.t.encounter_max_gap_minutes)
        for hits in close.values():
            hits.sort(key=lambda h: h[0])
            runs, run = [], [hits[0]]
            for h in hits[1:]:
                if min(h[1].ts, h[2].ts) - max(run[-1][1].ts, run[-1][2].ts) <= max_gap:
                    run.append(h)
                else:
                    runs.append(run)
                    run = [h]
            runs.append(run)
            for run in runs:
                start = min(run[0][1].ts, run[0][2].ts)
                end = max(run[-1][1].ts, run[-1][2].ts)
                if end - start < need:
                    continue
                a, b = run[0][1], run[0][2]
                closest = min(nm_between(x, y) for _, x, y in run)
                ev = [x for _, f1, f2 in (run[0], run[-1]) for x in (f1.event_id, f2.event_id)]
                text = (f"{self.namer(a)} and {self.namer(b)} stayed within {self.t.encounter_nm:g} nautical miles "
                        f"of each other (closest {closest:.2f}) at {self.t.encounter_speed_kn:g} knots or less for "
                        f"{_dur(end - start)}, from {_when(start)} to {_when(end)}, near {_pos(a)}. A long, slow "
                        f"meeting at sea is consistent with a transfer of cargo, catch or people.")
                out.append(Anomaly(_anomaly_id("encounter", ev), "encounter", "medium",
                                   round(min(1.0, (end - start).total_seconds() / 3600 / 4), 3), start, end,
                                   [self._asset(a), self._asset(b)], a.lat, a.lon, text, list(dict.fromkeys(ev)),
                                   {"closest_nm": round(closest, 3),
                                    "hours": round((end - start).total_seconds() / 3600, 2)}))
        return out


def make_namer(entities) -> Callable[[Fix], str]:
    """Names a fix's asset: the entity it belongs to (by MMSI / ICAO24 / IMO in the graph), else the feed's
    call sign or name, else its id."""
    cache: dict[tuple[str, str], str] = {}

    def name(f: Fix) -> str:
        key = (f.external_id, str((f.event.get("asset_metadata") or {}).get("imo") or ""))
        if key not in cache:
            found = None
            for q in key:
                hit = entities.lookup(q) if q and entities is not None else None
                if hit is not None and hit.entity_type in ("vessel", "aircraft"):
                    found = hit.canonical_name
                    break
            label = f.callsign or (f.event.get("asset_metadata") or {}).get("name")
            cache[key] = found or (str(label).title() if label else f.external_id)
        return cache[key]

    return name


def in_bbox(a: Anomaly, bbox: tuple[float, float, float, float] | None) -> bool:
    if bbox is None:
        return True
    min_lon, min_lat, max_lon, max_lat = bbox
    lon_ok = (min_lon <= a.lon <= max_lon) if min_lon <= max_lon else (a.lon >= min_lon or a.lon <= max_lon)
    return lon_ok and min_lat <= a.lat <= max_lat


class AnomalyService:
    """Detects anomalies in a window of a position store and attaches analysts' verdicts."""

    def __init__(self, positions, namer: Callable[[Fix], str] | None = None,
                 thresholds: Thresholds | None = None) -> None:
        self.positions = positions
        self.detector = Detector(thresholds, namer)

    def detect(self, since: datetime | None = None, until: datetime | None = None, types: list[str] | None = None,
               bbox: tuple[float, float, float, float] | None = None, min_severity: str = "low",
               asset: str | None = None, limit: int = 100) -> list[Anomaly]:
        # Read a margin either side so a gap or encounter that straddles the window edge is still seen whole.
        margin = timedelta(hours=max(self.detector.t.dark_high_hours * 4, 24))
        fixes = self.positions.window(since - margin if since else None, until + margin if until else None)
        found = [a for a in self.detector.detect(fixes, types)
                 if (since is None or a.end >= since) and (until is None or a.start <= until) and in_bbox(a, bbox)
                 and SEVERITIES.index(a.severity) >= SEVERITIES.index(min_severity)
                 and (asset is None or any(asset.lower() in (x["external_id"].lower(), x["name"].lower())
                                           for x in a.assets))]
        verdicts = self.positions.verdicts([a.id for a in found]) if found else {}
        for a in found:
            if a.id in verdicts:
                a.verdict, a.note = verdicts[a.id]
        return found[:limit]

    def feedback(self, anomaly_id: str, verdict: str, note: str = "") -> None:
        if verdict not in ("true", "false"):
            raise ValueError("verdict must be 'true' or 'false'")
        self.positions.set_verdict(anomaly_id, verdict, note)
