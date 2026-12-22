"""Phase 5: anomaly detectors, the backtest, feedback and the endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from conftest import REPO, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.anomalies import AnomalyService, Detector, Thresholds, nm
from ibn_sina.eval.anomalies import load_anomaly_dataset, run_anomaly_eval
from ibn_sina.main import create_app
from ibn_sina.positions import Fix, MemoryPositionStore, ingest, load_jsonl
from ibn_sina.services import build_services

TRACKS = REPO / "samples" / "tracks" / "msma-ais-2026-03.jsonl"
HOLDOUT = REPO / "eval" / "holdout" / "tracks" / "holdout-tracks.jsonl"
T0 = datetime(2026, 6, 1, tzinfo=UTC)


def fix(ext, minutes, lat, lon, kn=10.0, kind="vessel"):
    t = T0 + timedelta(minutes=minutes)
    ev = {"schema_version": 1, "event_id": f"{ext}-{minutes}", "source": "test", "external_id": ext,
          "asset_type": kind, "ts": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "lat": lat, "lon": lon,
          "speed_mps": kn * 0.514444}
    return Fix.of(ev)


def test_distance():
    assert nm(0, 0, 1, 0) == pytest.approx(60.04, abs=0.05)  # one degree of latitude
    assert nm(36, -24, 36, -24) == 0


def test_dark_gap_severity_and_threshold():
    d = Detector()
    found = d.detect([fix("a", 0, 36, -24), fix("a", 110, 36, -24),       # 1 h 50: under the threshold
                      fix("a", 300, 36.1, -24), fix("a", 720, 36.2, -24)])  # 3 h 10 medium, 7 h high
    assert [(x.type, x.severity, x.details["hours"]) for x in found] == [("dark", "high", 7.0),
                                                                         ("dark", "medium", 3.17)]
    assert "7 hours" in found[0].explanation and found[0].evidence == ["a-300", "a-720"]


def test_position_jump_needs_distance_and_impossible_speed():
    d = Detector()
    # 30 nm in 10 minutes: impossible for a ship. 30 nm in 3 hours: fine.
    assert [x.type for x in d.detect([fix("s", 0, 36, -24), fix("s", 10, 36.5, -24)])] == ["position_jump"]
    assert d.detect([fix("s", 0, 36, -24), fix("s", 180, 36.5, -24)], ["position_jump"]) == []
    # Aircraft are allowed far more speed.
    assert d.detect([fix("p", 0, 45, 2, 450, "aircraft"), fix("p", 10, 45.5, 2, 450, "aircraft")]) == []
    # Out and straight back is one suspect report, not two jumps.
    spoof = d.detect([fix("s", 0, 36, -24), fix("s", 10, 37, -24), fix("s", 20, 36.01, -24)])
    assert len(spoof) == 1 and spoof[0].details["suspect_event_id"] == "s-10"


def test_coordinated_dark_needs_overlap_and_proximity():
    def pair(apart_deg):
        return [fix("x", 0, 36, -24), fix("x", 300, 36, -24),
                fix("y", 10, 36, -24 + apart_deg), fix("y", 320, 36, -24 + apart_deg)]
    kinds = [x.type for x in Detector().detect(pair(0.02))]
    assert kinds.count("coordinated_dark") == 1 and kinds.count("dark") == 2
    assert "coordinated_dark" not in [x.type for x in Detector().detect(pair(1.0))]  # ~49 nm apart


def test_encounter_needs_slow_close_and_long():
    def meet(kn, minutes, apart=0.002):
        return [f for m in range(0, minutes + 1, 20)
                for f in (fix("f1", m, 36, -24 + m * 0.0001, kn), fix("f2", m, 36 + apart, -24 + m * 0.0001, kn))]
    assert [x.type for x in Detector().detect(meet(1.0, 120))] == ["encounter"]
    assert Detector().detect(meet(9.0, 120)) == []        # moving: a crossing or convoy, not a meeting
    assert Detector().detect(meet(1.0, 40)) == []         # too short
    assert Detector().detect(meet(1.0, 120, apart=0.05)) == []  # 3 nm apart
    assert Detector(Thresholds(encounter_nm=5)).detect(meet(1.0, 120, apart=0.05))  # thresholds are settings


@pytest.mark.parametrize("tracks, labels", [
    (TRACKS, REPO / "eval" / "datasets" / "msma-anomalies.jsonl"),
    (HOLDOUT, REPO / "eval" / "datasets" / "holdout-anomalies.jsonl"),
])
def test_backtest(tracks, labels):
    store = MemoryPositionStore()
    ingest(store, load_jsonl(tracks.read_text()))
    report = run_anomaly_eval(AnomalyService(store), load_anomaly_dataset(labels))
    assert report.metrics == {"precision": 1.0, "recall": 1.0, "severity_accuracy": 1.0,
                              "evidence_validity": 1.0}, report.problems


def test_service_filters_and_feedback():
    store = MemoryPositionStore()
    ingest(store, load_jsonl(TRACKS.read_text()))
    svc = AnomalyService(store)
    every = svc.detect()
    assert {a.type for a in every} == {"dark", "position_jump", "coordinated_dark", "encounter"}
    assert [a.type for a in svc.detect(min_severity="high")].count("encounter") == 0
    day = svc.detect(since=datetime(2026, 3, 3, tzinfo=UTC), until=datetime(2026, 3, 3, 23, tzinfo=UTC))
    assert [a.type for a in day] == ["position_jump"]
    assert all(a.lat > 36 for a in svc.detect(bbox=(-26, 36.5, -24, 38)))
    assert {a.type for a in svc.detect(asset="538066702")} == {"encounter"}
    jump = day[0]
    svc.feedback(jump.id, "false", "known GPS fault")
    again = svc.detect(types=["position_jump"])[0]
    assert again.id == jump.id and again.verdict == "false" and again.note == "known GPS fault"
    with pytest.raises(ValueError):
        svc.feedback(jump.id, "maybe")


@pytest.fixture(scope="module")
def client():
    s = build_services(memory_settings())
    for name in ("msma-incident-report-ir-2026-017.md", "msma-maritime-watchlist-2026-q1.md"):
        s.ingestor.ingest_bytes(name, (REPO / "samples" / name).read_bytes())
    ingest(s.positions, load_jsonl(TRACKS.read_text()))
    with TestClient(create_app(services=s)) as c:
        yield c
    s.close()


def test_anomaly_endpoints_and_assistant_tool(client):
    body = client.get("/api/anomalies").json()
    assert body["count"] == 5
    kd = next(a for a in body["anomalies"] if a["type"] == "coordinated_dark")
    assert [x["name"] for x in kd["assets"]] == ["Kestrel Dawn", "Sable Horizon"]  # named from the entity graph
    assert kd["start"] == "2026-03-01T22:40:00Z"
    assert client.get("/api/anomalies", params={"types": "encounter"}).json()["count"] == 1
    assert client.get("/api/anomalies", params={"types": "nope"}).status_code == 422
    assert client.get("/api/anomalies", params={"min_severity": "extreme"}).status_code == 422
    assert client.post(f"/api/anomalies/{kd['id']}/feedback", json={"verdict": "true"}).status_code == 204
    assert client.post(f"/api/anomalies/{kd['id']}/feedback", json={"verdict": "x"}).status_code == 422
    assert client.post("/api/anomalies/bad id!/feedback", json={"verdict": "true"}).status_code == 404
    marked = client.get("/api/anomalies", params={"types": "coordinated_dark"}).json()["anomalies"][0]
    assert marked["verdict"] == "true"
    r = client.post("/api/agent", json={"question": "Did the Kestrel Dawn do anything unusual?"}).json()
    assert r["steps"][0]["name"] == "find_anomalies" and r["verification"]["verified"]
    assert "Sable Horizon" in r["answer"]
