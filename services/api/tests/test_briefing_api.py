import pytest
from conftest import SAMPLES, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.briefing.render import pdf_available
from ibn_sina.main import create_app
from ibn_sina.services import build_services


@pytest.fixture(scope="module")
def client():
    svc = build_services(memory_settings())
    with TestClient(create_app(services=svc)) as c:
        files = [("files", (f.name, f.read_bytes())) for f in sorted(SAMPLES.iterdir())
                 if f.is_file() and f.name != "README.md"]
        assert c.post("/api/documents", files=files).status_code == 200
        yield c


def test_templates_are_listed(client):
    templates = {t["key"]: t for t in client.get("/api/briefing-templates").json()}
    assert set(templates) >= {"standard", "daily"} and "Key Judgments" in templates["standard"]["sections"]


def test_create_read_download_and_delete_a_briefing(client):
    r = client.post("/api/briefings", json={"request": "Brief me on GNSS spoofing in the strait for the next 30 days",
                                            "as_of": "2026-03-01"})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["statements"] >= 8 and b["classification"] == "UNCLASSIFIED" and b["request"]["horizon_days"] == 30
    assert b["content"]["sections"][0]["statements"][0]["citations"]
    assert b["signed"] == pdf_available() and b["format"] == ("pdf" if pdf_available() else "html")

    assert client.get("/api/briefings").json()[0]["id"] == b["id"]
    assert client.get(f"/api/briefings/{b['id']}").json()["sha256"] == b["sha256"]
    html = client.get(f"/api/briefings/{b['id']}/html")
    assert html.status_code == 200 and "Key Judgments" in html.text
    md = client.get(f"/api/briefings/{b['id']}/markdown")
    assert md.text.startswith("**UNCLASSIFIED**") and md.headers["content-type"].startswith("text/markdown")
    f = client.get(f"/api/briefings/{b['id']}/file")
    assert f.status_code == 200 and f.headers["x-content-sha256"] == b["sha256"]
    assert "attachment" in f.headers["content-disposition"]

    v = client.post("/api/briefings/verify", files={"file": ("b", f.content)}).json()
    assert v["registered"] and v["authentic"] and v["briefing_id"] == b["id"]
    if pdf_available():
        assert v["signature"]["authentic"], v["signature"]
    v2 = client.post("/api/briefings/verify", files={"file": ("b", f.content + b"x")}).json()
    assert not v2["registered"] and not v2["authentic"]
    if pdf_available():
        assert v2["signature"]["signed"] and not v2["signature"]["covers_whole_file"]

    assert client.delete(f"/api/briefings/{b['id']}").status_code == 204
    assert client.get(f"/api/briefings/{b['id']}").status_code == 404


def test_explicit_fields_override_the_sentence(client):
    r = client.post("/api/briefings", json={"request": "daily brief on drone sightings near ports",
                                            "horizon_days": 7, "title": "Drones", "classification": "confidential"})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["template"] == "daily" and b["title"] == "Drones" and b["classification"] == "CONFIDENTIAL"
    assert b["request"]["horizon_days"] == 7


@pytest.mark.parametrize(("body", "code"), [
    ({}, 422),
    ({"topic": "volcanic eruption in Iceland"}, 422),
    ({"topic": "GNSS", "template": "nope"}, 422),
    ({"topic": "GNSS", "document_ids": ["00000000-0000-0000-0000-000000000000"]}, 422),
    ({"topic": "GNSS", "horizon_days": 0}, 422),
])
def test_bad_requests(client, body, code):
    assert client.post("/api/briefings", json=body).status_code == code


def test_unknown_ids_are_404(client):
    for url in ("/api/briefings/nope", "/api/briefings/00000000-0000-0000-0000-000000000000/file",
                "/api/briefing-schedules/nope/run"):
        method = client.post if url.endswith("/run") else client.get
        assert method(url).status_code == 404


def test_schedule_crud_and_run_now(client):
    r = client.post("/api/briefing-schedules", json={"name": "Weekday GNSS", "cron": "0 6 * * mon-fri",
                                                     "briefing": {"topic": "GNSS spoofing in the strait"}})
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["enabled"] and s["next_run_at"]
    assert client.post("/api/briefing-schedules", json={"cron": "daily", "briefing": {"topic": "x"}}).status_code == 422

    run = client.post(f"/api/briefing-schedules/{s['id']}/run")
    assert run.status_code == 200 and run.json()["schedule_id"] == s["id"]
    listed = client.get("/api/briefing-schedules").json()
    assert listed[0]["last_briefing_id"] == run.json()["id"]

    off = client.patch(f"/api/briefing-schedules/{s['id']}", json={"enabled": False}).json()
    assert off["enabled"] is False
    assert client.delete(f"/api/briefing-schedules/{s['id']}").status_code == 204
    assert client.get("/api/briefing-schedules").json() == []


def test_upload_classification_flows_into_briefings(client):
    note = b"# Harbour sonar note\n\nThe harbour sonar array detected three submarine contacts near Cape Halvard.\n"
    r = client.post("/api/documents", files=[("files", ("sonar.md", note))], data={"classification": "secret"})
    assert r.json()[0]["document"]["classification"] == "SECRET"
    b = client.post("/api/briefings", json={"topic": "submarine contacts near Cape Halvard"}).json()
    assert b["classification"] == "SECRET"
