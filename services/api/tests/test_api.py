import pytest
from conftest import SAMPLES, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.main import create_app
from ibn_sina.services import build_services


@pytest.fixture
def client():
    svc = build_services(memory_settings())
    with TestClient(create_app(services=svc)) as c:
        yield c


def _upload(client, *names):
    files = [("files", (n, (SAMPLES / n).read_bytes())) for n in names]
    return client.post("/api/documents", files=files)


def test_health_and_ui(client):
    assert client.get("/api/health").json()["llm"] == "extractive-v1"
    assert "<html" in client.get("/").text.lower()


def test_upload_ask_and_follow_citations(client):
    r = _upload(client, "msma-port-access-procedures.pdf", "msma-vessel-reporting-policy.md")
    assert r.status_code == 200 and all(x["created"] for x in r.json())
    assert len(client.get("/api/documents").json()) == 2

    chat = client.post("/api/chat", json={"question": "How many visitors can one escort accompany?"}).json()
    assert chat["grounded"] and "4 visitors" in chat["answer"]
    cite = chat["citations"][0]
    assert cite["page"] == 2
    chunk = client.get(f"/api/chunks/{cite['chunk_id']}").json()
    assert "4 visitors" in chunk["content"]

    conv = chat["conversation_id"]
    follow = client.post("/api/chat", json={"question": "What is a dark vessel?", "conversation_id": conv})
    assert follow.status_code == 200
    messages = client.get(f"/api/conversations/{conv}/messages").json()
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[1]["citations"][0]["chunk_id"] == cite["chunk_id"]


def test_unsupported_upload_is_422(client):
    r = client.post("/api/documents", files=[("files", ("x.png", b"\x89PNG\r\n\x1a\n"))])
    assert r.status_code == 422


def test_delete_document_removes_it_from_search(client):
    doc = _upload(client, "msma-vessel-reporting-policy.md").json()[0]["document"]
    assert client.delete(f"/api/documents/{doc['id']}").status_code == 204
    chat = client.post("/api/chat", json={"question": "What is a dark vessel?"}).json()
    assert not chat["grounded"]


def test_unknown_ids_are_404(client):
    assert client.get("/api/documents/not-a-uuid").status_code == 404
    assert client.get("/api/chunks/00000000-0000-0000-0000-000000000001").status_code == 404
    r = client.post("/api/chat", json={"question": "hi", "conversation_id": "00000000-0000-0000-0000-000000000009"})
    assert r.status_code == 404


def test_ready_reports_the_database(client):
    assert client.get("/api/ready").json() == {"status": "ready"}
