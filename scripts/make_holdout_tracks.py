"""Writes eval/holdout/tracks/holdout-tracks.jsonl: fictional tracks for backtesting the anomaly detectors on
cases the sample tracks don't have, including near misses that must NOT be flagged.

Labelled anomalies are in eval/datasets/holdout-anomalies.jsonl. Run: python scripts/make_holdout_tracks.py
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "eval" / "holdout" / "tracks" / "holdout-tracks.jsonl"
KN = 0.514444


def ev(src, ext, kind, t, lat, lon, kn, hdg, name):
    e = {"schema_version": 1, "event_id": f"{src}-{ext}-{t:%Y%m%dT%H%M}", "source": src, "external_id": ext,
         "asset_type": kind, "callsign": name, "ts": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "lat": round(lat, 5),
         "lon": round(lon, 5), "speed_mps": round(kn * KN, 2), "heading_deg": hdg, "asset_metadata": {"name": name}}
    if kind == "aircraft":
        e["altitude_m"] = 9000.0
    return e


def steps(start, end, minutes):
    t = start
    while t <= end:
        yield t
        t += timedelta(minutes=minutes)


def main() -> None:
    d0 = datetime(2026, 5, 10, 0, 0, tzinfo=UTC)
    rows = []
    # 1. A gap of 1 hour 40 minutes: under the 2-hour threshold, must not be flagged.
    for t in steps(d0, d0 + timedelta(hours=10), 20):
        if not (d0 + timedelta(hours=3) < t < d0 + timedelta(hours=4, minutes=40)):
            k = (t - d0).total_seconds() / 3600
            rows.append(ev("aisstream", "247100001", "vessel", t, 40.0 + 0.05 * k, 5.0 + 0.05 * k, 9.0, 45, "ALBA"))
    # 2. A 9-hour gap far from anyone: dark, high severity, and alone (not coordinated).
    for t in steps(d0, d0 + timedelta(hours=20), 30):
        if not (d0 + timedelta(hours=2) < t < d0 + timedelta(hours=11)):
            k = (t - d0).total_seconds() / 3600
            rows.append(ev("aisstream", "247100002", "vessel", t, 41.5 + 0.04 * k, 3.0, 8.0, 0, "BREVA"))
    # 3. Another vessel dark at the same hours but 40 nautical miles from BREVA: not coordinated.
    for t in steps(d0, d0 + timedelta(hours=20), 30):
        if not (d0 + timedelta(hours=2) < t < d0 + timedelta(hours=10)):
            k = (t - d0).total_seconds() / 3600
            rows.append(ev("aisstream", "247100003", "vessel", t, 41.5 + 0.04 * k, 3.89, 8.0, 0, "CORSA"))
    # 4. Two vessels that pass within 0.3 nautical miles at 12 knots: a crossing, not an encounter.
    for i, t in enumerate(steps(d0 + timedelta(hours=1), d0 + timedelta(hours=5), 10)):
        f = i / 24
        rows.append(ev("aisstream", "247100004", "vessel", t, 39.0, 6.0 + 0.8 * f, 12.0, 90, "DORA"))
        rows.append(ev("aisstream", "247100005", "vessel", t, 39.0 + 0.004, 6.8 - 0.8 * f, 12.0, 270, "ELBA"))
    # 5. A 3-hour slow meeting of two vessels at sea: an encounter.
    for i, t in enumerate(steps(d0 + timedelta(hours=6), d0 + timedelta(hours=14), 20)):
        m = i * 20
        alongside = 60 <= m <= 240
        for ext, name, side in (("247100006", "FARO", 1), ("247100007", "GAIA", -1)):
            if alongside:
                lat, lon, kn = 38.5 + 0.001 * side, 4.0 + 0.0004 * (m - 60) / 20, 1.2
            else:
                k = (60 - m) / 20 if m < 60 else (m - 240) / 20
                lat, lon, kn = 38.5 + 0.03 * k * side, 4.0 - 0.02 * k, 9.0
            rows.append(ev("aisstream", ext, "vessel", t, lat, lon, kn, 0, name))
    # 6. An aircraft with one ADS-B report 300 km off its track: a position jump.
    for i, t in enumerate(steps(d0 + timedelta(hours=8), d0 + timedelta(hours=9), 2)):
        lat, lon = 45.0 + 0.06 * i, 2.0 + 0.08 * i
        if i == 15:
            lat += 2.7
        rows.append(ev("opensky", "4ca1f2", "aircraft", t, lat, lon, 450.0, 40, "EIN42X"))
    # 7. An aircraft that flies 350 nautical miles in 50 minutes between reports: fast but possible, not a jump.
    rows.append(ev("opensky", "4ca1f3", "aircraft", d0 + timedelta(hours=12), 48.0, 0.0, 430.0, 90, "EIN77Y"))
    rows.append(ev("opensky", "4ca1f3", "aircraft", d0 + timedelta(hours=12, minutes=50), 48.0, 8.6, 430.0, 90,
                   "EIN77Y"))
    # 8. Two vessels that go dark together 0.8 nautical miles apart for 5 hours: coordinated.
    for t in steps(d0 + timedelta(hours=12), d0 + timedelta(hours=24), 20):
        if not (d0 + timedelta(hours=15) < t < d0 + timedelta(hours=20)):
            rows.append(ev("aisstream", "247100008", "vessel", t, 37.0, 7.0, 0.2, 0, "HERA"))
        if not (d0 + timedelta(hours=15, minutes=20) < t < d0 + timedelta(hours=20, minutes=40)):
            rows.append(ev("aisstream", "247100009", "vessel", t, 37.0, 7.0167, 0.3, 0, "IRIS"))
    rows.sort(key=lambda r: (r["ts"], r["external_id"]))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    print(f"wrote {len(rows)} events to {OUT}")


if __name__ == "__main__":
    main()
