"""Writes samples/tracks/msma-ais-2026-03.jsonl: fictional AIS fixes as position events v1 (bayt-al-hikma).

The tracks match the sample corpus: Kestrel Dawn (MMSI 538009112) stops transmitting at 22:40 on 1 March 2026
at anchor and resumes at 04:20 on 2 March; Sable Horizon (IMO 9372212, carried in asset_metadata) goes quiet
alongside it and heads south once it resumes. Times are UTC, the corpus's local time. Coordinates are in open
water and fictional, like the Meridian Strait itself. Run: python scripts/make_sample_tracks.py
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "samples" / "tracks" / "msma-ais-2026-03.jsonl"
ANCHORAGE = (36.412, -24.318)  # the eastern anchorage off Port Selwyn (fictional)


def event(mmsi: str, name: str, t: datetime, lat: float, lon: float, speed_kn: float, heading: float,
          meta: dict) -> dict:
    return {"schema_version": 1, "event_id": f"aisstream-{mmsi}-{t:%Y%m%dT%H%M}", "source": "aisstream",
            "external_id": mmsi, "asset_type": "vessel", "callsign": name, "ts": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lat": round(lat, 5), "lon": round(lon, 5), "speed_mps": round(speed_kn * 0.514444, 2),
            "heading_deg": heading, "asset_metadata": meta}


def every(start: datetime, end: datetime, minutes: int):
    t = start
    while t <= end:
        yield t
        t += timedelta(minutes=minutes)


def main() -> None:
    rows = []
    kd = {"name": "KESTREL DAWN", "imo": "9481738", "ship_type": "crude oil tanker"}
    t0 = datetime(2026, 3, 1, 14, 0, tzinfo=UTC)
    # Inbound to the anchorage, then at anchor until AIS stops at 22:40.
    for i, t in enumerate(every(t0, datetime(2026, 3, 1, 18, 0, tzinfo=UTC), 20)):
        f = i / 12
        rows.append(event("538009112", "KESTREL DAWN", t, ANCHORAGE[0] + 0.30 * (1 - f), ANCHORAGE[1] - 0.25 * (1 - f),
                          9.5 * (1 - f) + 0.2, 140.0, kd))
    for t in every(datetime(2026, 3, 1, 18, 20, tzinfo=UTC), datetime(2026, 3, 1, 22, 40, tzinfo=UTC), 20):
        k = (t - t0).total_seconds() / 3600
        rows.append(event("538009112", "KESTREL DAWN", t, ANCHORAGE[0] + 0.0004 * math.sin(k),
                          ANCHORAGE[1] + 0.0004 * math.cos(k), 0.1, 212.0, kd))
    # Resumes at 04:20 on 2 March, about 1.6 nautical miles from where it went quiet, then sails north-west.
    for i, t in enumerate(every(datetime(2026, 3, 2, 4, 20, tzinfo=UTC), datetime(2026, 3, 2, 9, 0, tzinfo=UTC), 20)):
        rows.append(event("538009112", "KESTREL DAWN", t, ANCHORAGE[0] + 0.018 + 0.025 * i,
                          ANCHORAGE[1] + 0.021 - 0.03 * i, 0.3 if i == 0 else 11.2, 318.0, kd))

    sh = {"name": "SABLE HORIZON", "imo": "9372212", "ship_type": "oil tanker"}
    for t in every(datetime(2026, 3, 1, 19, 0, tzinfo=UTC), datetime(2026, 3, 1, 22, 50, tzinfo=UTC), 20):
        f = (t - datetime(2026, 3, 1, 19, 0, tzinfo=UTC)).total_seconds() / (230 * 60)
        rows.append(event("636019874", "SABLE HORIZON", t, ANCHORAGE[0] - 0.12 * (1 - f) + 0.015,
                          ANCHORAGE[1] + 0.20 * (1 - f) + 0.02, 8.0 * (1 - f) + 0.3, 300.0, sh))
    for i, t in enumerate(every(datetime(2026, 3, 2, 2, 50, tzinfo=UTC), datetime(2026, 3, 2, 9, 0, tzinfo=UTC), 20)):
        rows.append(event("636019874", "SABLE HORIZON", t, ANCHORAGE[0] + 0.016 - 0.04 * i,
                          ANCHORAGE[1] + 0.022 + 0.004 * i, 12.4, 176.0, sh))

    # A ferry that reports steadily all night: background traffic with no gaps.
    ferry = {"name": "TESSALY STAR", "ship_type": "passenger ferry"}
    for i, t in enumerate(every(datetime(2026, 3, 1, 18, 0, tzinfo=UTC), datetime(2026, 3, 2, 9, 0, tzinfo=UTC), 30)):
        rows.append(event("538077421", "TESSALY STAR", t, 36.30 + 0.002 * (i % 20), -24.60 + 0.012 * (i % 20),
                          14.0, 75.0 if (i // 20) % 2 == 0 else 255.0, ferry))

    # A cargo ship whose reported position jumps about 50 nautical miles for one report and back: the policy's
    # "possible spoofing" case.
    ms = {"name": "MERIDIAN SPIRIT", "ship_type": "general cargo"}
    for i, t in enumerate(every(datetime(2026, 3, 3, 6, 0, tzinfo=UTC), datetime(2026, 3, 3, 12, 0, tzinfo=UTC), 20)):
        lat, lon = 36.10 + 0.04 * i, -25.20 + 0.05 * i
        if t == datetime(2026, 3, 3, 9, 0, tzinfo=UTC):
            lat, lon = lat + 0.82, lon - 0.15  # the spoofed report
        rows.append(event("538055601", "MERIDIAN SPIRIT", t, lat, lon, 12.0, 45.0, ms))

    # Two fishing vessels that meet at sea with AIS on: about 2.5 hours side by side at under 2 knots.
    meet = (35.95, -24.90)
    for name, mmsi, side in (("TERN ROSE", "538066702", 1), ("GULL BAY", "538066703", -1)):
        meta = {"name": name, "ship_type": "fishing"}
        for i, t in enumerate(every(datetime(2026, 3, 4, 1, 0, tzinfo=UTC), datetime(2026, 3, 4, 8, 0, tzinfo=UTC),
                                    15)):
            minutes = i * 15
            if 120 <= minutes <= 270:  # alongside, drifting together
                lat, lon, kn = meet[0] + 0.0005 * side, meet[1] + 0.0003 * (minutes - 120) / 15, 0.8
            else:
                k = (120 - minutes) / 15 if minutes < 120 else (minutes - 270) / 15
                lat, lon, kn = meet[0] + 0.03 * k * side, meet[1] - 0.02 * k, 8.5
            rows.append(event(mmsi, name, t, lat, lon, kn, 90.0 + 90 * side, meta))

    rows.sort(key=lambda r: (r["ts"], r["external_id"]))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    print(f"wrote {len(rows)} events to {OUT}")


if __name__ == "__main__":
    main()
