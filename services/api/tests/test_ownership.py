"""Conversations and analyses belong to whoever started them."""

from __future__ import annotations

import json

import pytest
from conftest import SAMPLES, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.main import create_app
from ibn_sina.security import SYSTEM, acting_as
from ibn_sina.security.auth import token_hash
from ibn_sina.services import build_services

TOKENS = {
    "ana": {"user": "ana", "roles": ["analyst"], "clearance": "SECRET"},
    "bob": {"user": "bob", "roles": ["analyst"], "clearance": "SECRET"},
    "rev": {"user": "rev", "roles": ["reviewer"], "clearance": "SECRET"},
    "aud": {"user": "aud", "roles": ["auditor"], "clearance": "SECRET"},
}


def H(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def client():
    tokens = [{"sha256": token_hash(t), **v} for t, v in TOKENS.items()]
    s = build_services(memory_settings(auth="token", api_tokens=json.dumps(tokens)), pdf=False)
    with acting_as(SYSTEM):
        for f in sorted(SAMPLES.glob("*.md")):
            s.ingestor.ingest_bytes(f.name, f.read_bytes())
    with TestClient(create_app(services=s)) as c:
        yield c
    s.close()


def test_conversations_are_private_to_their_owner(client):
    a = client.post("/api/chat", json={"question": "What is the Kestrel Dawn?"}, headers=H("ana")).json()
    cid = a["conversation_id"]
    assert client.get(f"/api/conversations/{cid}/messages", headers=H("ana")).status_code == 200
    # Another analyst can neither read nor continue it; a missing and a foreign id look the same.
    assert client.get(f"/api/conversations/{cid}/messages", headers=H("bob")).status_code == 404
    assert client.post("/api/chat", json={"question": "and its owner?", "conversation_id": cid},
                       headers=H("bob")).status_code == 404
    assert client.post("/api/agent", json={"question": "and its owner?", "conversation_id": cid},
                       headers=H("bob")).status_code == 404
    assert client.post("/api/agent/stream", json={"question": "and?", "conversation_id": cid},
                       headers=H("bob")).status_code == 404
    # The owner can continue through both the chat and the assistant.
    assert client.post("/api/agent", json={"question": "Who operates it?", "conversation_id": cid},
                       headers=H("ana")).status_code == 200
    mine = client.get("/api/conversations", headers=H("ana")).json()
    assert [c["id"] for c in mine] == [cid] and mine[0]["messages"] == 4
    assert client.get("/api/conversations", headers=H("bob")).json() == []
    assert client.get("/api/conversations?everyone=true", headers=H("bob")).status_code == 403
    # An auditor may read anyone's conversation, but not write into it.
    assert client.get(f"/api/conversations/{cid}/messages", headers=H("aud")).status_code == 200
    assert cid in [c["id"] for c in client.get("/api/conversations?everyone=true", headers=H("aud")).json()]
    assert client.post("/api/chat", json={"question": "x", "conversation_id": cid}, headers=H("aud")).status_code \
        in (403, 404)


def test_analyses_are_private_but_reviewers_see_them(client):
    run = client.post("/api/workflows", json={"question": "Analyse the Kestrel Dawn situation",
                                              "background": False}, headers=H("ana")).json()
    rid = run["id"]
    assert client.get(f"/api/workflows/{rid}", headers=H("ana")).status_code == 200
    assert client.get(f"/api/workflows/{rid}", headers=H("bob")).status_code == 404
    assert client.get(f"/api/workflows/{rid}/events", headers=H("bob")).status_code == 404
    assert rid not in [r["id"] for r in client.get("/api/workflows", headers=H("bob")).json()]
    assert rid in [r["id"] for r in client.get("/api/workflows", headers=H("rev")).json()]
    assert client.get(f"/api/workflows/{rid}", headers=H("rev")).status_code == 200


def test_single_user_mode_keeps_working():
    s = build_services(memory_settings(), pdf=False)
    try:
        with TestClient(create_app(services=s)) as c:
            cid = c.post("/api/chat", json={"question": "hello"}).json()["conversation_id"]
            assert c.get(f"/api/conversations/{cid}/messages").status_code == 200
            assert [x["id"] for x in c.get("/api/conversations").json()] == [cid]
    finally:
        s.close()
