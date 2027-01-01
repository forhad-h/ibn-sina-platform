"""Phase 7: authentication, the role policy, clearance filtering, tool permissions and the audit log."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import jwt
import pytest
from conftest import REPO, SAMPLES, memory_settings
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from ibn_sina.main import create_app
from ibn_sina.positions import ingest, load_jsonl
from ibn_sina.security import Principal, acting_as
from ibn_sina.security.audit import FORMAT, AuditLog, MemoryAuditStore
from ibn_sina.security.auth import Authenticator, AuthError, token_hash
from ibn_sina.security.policy import DEFAULT_ROLES, Policy
from ibn_sina.services import build_services

TOKENS = {
    "analyst-secret": {"user": "ana", "roles": ["analyst"], "clearance": "SECRET"},
    "viewer-unclass": {"user": "vic", "roles": ["viewer"], "clearance": "UNCLASSIFIED"},
    "reviewer-secret": {"user": "rev", "roles": ["reviewer"], "clearance": "SECRET"},
    "auditor": {"user": "aud", "roles": ["auditor"]},
    "ingest": {"user": "feed", "roles": ["ingest"], "clearance": "UNCLASSIFIED"},
    "chatter": {"user": "cat", "roles": ["chatter"], "clearance": "SECRET"},
}
SECRET_DOC = """# Restricted source report: Kestrel Dawn tasking

The crude oil tanker Kestrel Dawn is operated by Black Reef Logistics under a charter signed in January 2026.
A second tanker, MV Grey Heron (IMO 9876547), sailed with it from Kelmara on 20 February 2026.
"""


def H(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    policy = tmp_path_factory.mktemp("p") / "policy.json"
    policy.write_text(json.dumps({"roles": {**DEFAULT_ROLES, "chatter": ["chat", "agent", "documents:read",
                                                                          "tool:search_documents"]}}))
    tokens = [{"sha256": token_hash(t), **v} for t, v in TOKENS.items()]
    s = build_services(memory_settings(auth="token", api_tokens=json.dumps(tokens), policy_file=str(policy)),
                       pdf=False)
    with acting_as(Principal("loader", ("admin",), None, "system", frozenset({"*"}))):
        for name in ("msma-incident-report-ir-2026-017.md", "msma-maritime-watchlist-2026-q1.md",
                     "msma-vessel-reporting-policy.md"):
            s.ingestor.ingest_bytes(name, (SAMPLES / name).read_bytes())
        s.ingestor.ingest_bytes("restricted-report.md", SECRET_DOC.encode(), classification="SECRET")
        ingest(s.positions, load_jsonl((REPO / "samples" / "tracks" / "msma-ais-2026-03.jsonl").read_text()))
    with TestClient(create_app(services=s)) as c:
        c.services = s
        yield c
    s.close()


def test_every_route_has_a_deliberate_permission():
    app = create_app(services=build_services(memory_settings(), pdf=False))
    unmapped = []
    for path, ops in app.openapi()["paths"].items():
        concrete = path.replace("{", "").replace("}", "")
        for method in ops:
            if Policy.permission_for(method.upper(), concrete) == "admin" and concrete != "/api/entities/rebuild":
                unmapped.append(f"{method.upper()} {path}")
    assert unmapped == []


def test_authentication(client):
    assert client.get("/api/health").status_code == 200  # public
    r = client.get("/api/documents")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")
    assert client.get("/api/documents", headers=H("wrong")).status_code == 401
    me = client.get("/api/whoami", headers=H("analyst-secret")).json()
    assert me["user"] == "ana" and me["clearance"] == "SECRET" and "agent" in me["permissions"]
    assert client.get("/api/whoami", headers=H("auditor")).json()["clearance"] == "UNCLASSIFIED"  # the default
    # no token: anonymous; a token that is refused: 401 from whoami (the page then offers sign-in again)
    assert client.get("/api/whoami").json()["user"] == "anonymous"
    r = client.get("/api/whoami", headers=H("wrong"))
    assert r.status_code == 401 and "ended" in r.json()["detail"]
    assert client.get("/api/health", headers=H("wrong")).status_code == 200  # other public routes still answer


def test_role_policy(client):
    assert client.post("/api/agent", headers=H("viewer-unclass"), json={"question": "x"}).status_code == 403
    assert client.post("/api/chat", headers=H("viewer-unclass"),
                       json={"question": "What is the fine for a second AIS breach?"}).status_code == 200
    assert client.post("/api/positions", headers=H("analyst-secret"), json=[]).status_code == 403
    assert client.post("/api/positions", headers=H("ingest"), json=[]).status_code == 200
    assert client.get("/api/audit", headers=H("analyst-secret")).status_code == 403
    assert client.post("/api/entities/rebuild", headers=H("reviewer-secret")).status_code == 403


def test_clearance_filters_documents_chunks_and_answers(client):
    viewer = {d["metadata"]["filename"] for d in client.get("/api/documents", headers=H("viewer-unclass")).json()}
    analyst = {d["metadata"]["filename"] for d in client.get("/api/documents", headers=H("analyst-secret")).json()}
    assert "restricted-report.md" in analyst and "restricted-report.md" not in viewer
    secret = next(d for d in client.get("/api/documents", headers=H("analyst-secret")).json()
                  if d["metadata"]["filename"] == "restricted-report.md")
    assert client.get(f"/api/documents/{secret['id']}", headers=H("viewer-unclass")).status_code == 404
    chunks = client.get(f"/api/documents/{secret['id']}/chunks", headers=H("analyst-secret")).json()
    assert client.get(f"/api/chunks/{chunks[0]['id']}", headers=H("viewer-unclass")).status_code == 404
    q = {"question": "Who operates the Kestrel Dawn under a charter?"}
    a = client.post("/api/chat", headers=H("analyst-secret"), json=q).json()
    v = client.post("/api/chat", headers=H("viewer-unclass"), json=q).json()
    assert any(c["document_id"] == secret["id"] for c in a["citations"])
    assert all(c["document_id"] != secret["id"] for c in v["citations"]) and "Black Reef" not in v["answer"]


def test_clearance_filters_the_entity_graph(client):
    def search(tok, q):
        return [e["name"] for e in client.get("/api/entities", params={"q": q}, headers=H(tok)).json()["items"]]

    assert "Grey Heron" in search("analyst-secret", "Grey Heron")
    assert "Grey Heron" not in search("viewer-unclass", "Grey Heron")
    assert client.get("/api/entities", params={"q": "9876547"}, headers=H("viewer-unclass")).json()["total"] == 0
    kd = client.get("/api/entities", params={"q": "9481738"}, headers=H("viewer-unclass")).json()["items"][0]
    for tok, should_see in (("analyst-secret", True), ("viewer-unclass", False)):
        d = client.get(f"/api/entities/{kd['id']}/dossier", headers=H(tok)).json()
        names = {r["entity"]["name"] for r in d["relations"]}
        assert ("Black Reef Logistics" in names) is should_see
        docs = {x["title"] for x in d["documents"]}
        assert any("Restricted source report" in t for t in docs) is should_see
        sentences = json.dumps(d)
        assert ("Black Reef" in sentences) is should_see
    hidden_id = next(e["id"] for e in client.get("/api/entities", params={"q": "Grey Heron"},
                                                 headers=H("analyst-secret")).json()["items"])
    assert client.get(f"/api/entities/{hidden_id}", headers=H("viewer-unclass")).status_code == 404
    graph = client.get(f"/api/entities/{kd['id']}/graph", headers=H("viewer-unclass")).json()
    assert "Black Reef Logistics" not in {n["name"] for n in graph["nodes"]}


def test_tool_permissions_follow_the_policy(client):
    r = client.post("/api/agent", headers=H("chatter"), json={"question": "Where was the Kestrel Dawn last seen?"})
    body = r.json()
    track = next(s for s in body["steps"] if s["name"] == "track_positions")
    assert "do not allow the track_positions tool" in track["error"]
    assert "track_positions" in body["verification"]["tools_failed"]
    ok = client.post("/api/agent", headers=H("analyst-secret"),
                     json={"question": "Where was the Kestrel Dawn last seen?"}).json()
    assert ok["steps"][0]["name"] == "track_positions" and not ok["steps"][0]["error"]


def test_workflows_and_briefings_respect_clearance(client):
    run = client.post("/api/workflows", headers=H("reviewer-secret"),
                      json={"question": "Analyse the Kestrel Dawn situation and recommend courses of action"}).json()
    for _ in range(100):
        st = client.get(f"/api/workflows/{run['id']}", headers=H("reviewer-secret")).json()
        if st["status"] != "running":
            break
        time.sleep(0.1)
    assert st["status"] == "awaiting_review"
    assert st["state"]["started_by"] == "rev" and st["state"]["clearance"] == "SECRET"
    assert client.get(f"/api/workflows/{run['id']}", headers=H("viewer-unclass")).status_code == 404
    assert run["id"] not in {r["id"] for r in client.get("/api/workflows", headers=H("viewer-unclass")).json()}
    b = client.post("/api/briefings", headers=H("analyst-secret"),
                    json={"request": "Brief me on who operates the Kestrel Dawn under charter"}).json()
    assert b["classification"] == "SECRET"  # it cites the restricted report
    assert client.get(f"/api/briefings/{b['id']}", headers=H("viewer-unclass")).status_code == 404
    assert b["id"] not in {x["id"] for x in client.get("/api/briefings", headers=H("viewer-unclass")).json()}
    assert client.get(f"/api/briefings/{b['id']}", headers=H("analyst-secret")).status_code == 200


def test_audit_chain_records_ai_actions_and_denials(client):
    recs = client.get("/api/audit", headers=H("auditor"), params={"limit": 1000}).json()
    actions = {r["action"] for r in recs}
    assert {"ai.chat", "ai.agent", "auth.denied", "policy.denied", "api.request", "ai.workflow.start",
            "ai.workflow.analysis"} <= actions
    chat = next(r for r in recs if r["action"] == "ai.chat")
    assert len(chat["details"]["question_sha256"]) == 64 and "question" not in chat["details"]
    agent = next(r for r in recs if r["action"] == "ai.agent" and r["actor"]["user"] == "cat")
    assert agent["details"]["tools"][0]["error"]
    assert client.get("/api/audit/verify", headers=H("auditor")).json()["ok"] is True


def test_audit_verify_detects_tampering():
    log = AuditLog(MemoryAuditStore())
    for i in range(5):
        log.record("test", str(i), details={"n": i})
    assert log.verify() == {"ok": True, "records": 5, "head": log.records()[-1]["hash"], "format": FORMAT,
                            "earlier_format_records": 0}
    log.store._records[2]["details"]["n"] = 99  # change a record
    assert log.verify()["broken_at"] == 3 and "changed" in log.verify()["reason"]
    log.store._records[2]["details"]["n"] = 2
    del log.store._records[3]  # remove one
    assert log.verify()["broken_at"] == 5 and "missing" in log.verify()["reason"]


# --- OIDC (Keycloak-style tokens, signed with a test key) --------------------------------------------------------

@pytest.fixture(scope="module")
def keys():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _oidc(keys):
    settings = memory_settings(auth="oidc", oidc_issuer="https://kc.example/realms/intel", oidc_audience="ibn-sina")
    jwks = SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=keys.public_key()))
    return Authenticator(settings, Policy(), jwks_client=jwks)


def _jwt(keys, **over):
    claims = {"iss": "https://kc.example/realms/intel", "aud": "ibn-sina", "sub": "u-1",
              "preferred_username": "lt.marrow", "exp": int(time.time()) + 300,
              "realm_access": {"roles": ["analyst", "offline_access"]},
              "resource_access": {"ibn-sina": {"roles": ["reviewer"]}}, "clearance": "SECRET", **over}
    return jwt.encode(claims, keys, algorithm="RS256")


def test_oidc_tokens(keys):
    auth = _oidc(keys)
    p = auth.authenticate("Bearer " + _jwt(keys))
    assert p.user == "lt.marrow" and p.clearance == "SECRET" and p.method == "oidc"
    assert {"analyst", "reviewer"} <= set(p.roles) and p.can("workflows:review")
    for bad in (_jwt(keys, exp=int(time.time()) - 10), _jwt(keys, aud="other"),
                _jwt(keys, iss="https://evil.example"),
                _jwt(rsa.generate_private_key(public_exponent=65537, key_size=2048))):
        with pytest.raises(AuthError):
            auth.authenticate("Bearer " + bad)
    with pytest.raises(AuthError):
        auth.authenticate(None)
    assert auth.authenticate("Bearer " + _jwt(keys, clearance=None)).clearance == "UNCLASSIFIED"


def test_oidc_follows_the_shared_token_rules(keys, monkeypatch):
    """The rules of bayt-al-hikma's /auth module (tests/test_bayt_auth.py checks the verdicts against it in CI)."""
    auth = _oidc(keys)
    for typ in ("ID", "Refresh"):  # Keycloak ID and refresh tokens are not access tokens
        with pytest.raises(AuthError, match="not an access token"):
            auth.authenticate("Bearer " + _jwt(keys, typ=typ))
    assert auth.authenticate("Bearer " + _jwt(keys, typ="Bearer")).user == "lt.marrow"
    p = auth.authenticate("Bearer " + _jwt(keys, realm_access=None, resource_access=None,
                                          roles="analyst", groups=["reviewer", " "]))
    assert {"analyst", "reviewer"} == set(p.roles)  # Auth0, Entra ID or Cognito style claims
    assert auth.authenticate("Bearer " + _jwt(keys, preferred_username=None)).user == "u-1"
    assert auth.authenticate("Bearer " + _jwt(keys, exp=int(time.time()) - 2)).user  # within 5 s of tolerance
    with pytest.raises(AuthError) as e:
        auth.authenticate("Bearer " + _jwt(keys, exp=int(time.time()) - 30))
    assert e.value.code == "expired"
    with pytest.raises(AuthError) as e:
        auth.authenticate("Bearer ")
    assert e.value.code == "missing"
    hs = jwt.encode({"iss": "https://kc.example/realms/intel", "aud": "ibn-sina", "sub": "x",
                     "exp": int(time.time()) + 60}, "secret-secret-secret-secret-secret!", algorithm="HS256")
    with pytest.raises(AuthError):
        auth.authenticate("Bearer " + hs)  # only RS256, PS256 and ES256

    from ibn_sina.security.auth import DiscoveredJWKS

    def down(*a, **k):
        raise ConnectionError("no route")

    monkeypatch.setattr("httpx.get", down)
    settings = memory_settings(auth="oidc", oidc_issuer="https://kc.example/realms/intel", oidc_audience="ibn-sina")
    offline = Authenticator(settings, Policy())
    assert isinstance(offline.oidc["jwks"], DiscoveredJWKS)
    with pytest.raises(AuthError) as e:
        offline.authenticate("Bearer " + _jwt(keys))
    assert e.value.code == "unavailable"  # the provider's keys, not the caller's token


def test_unavailable_key_set_answers_503(monkeypatch, tmp_path):


    def down(*a, **k):
        raise ConnectionError("no route")

    monkeypatch.setattr("httpx.get", down)
    app = create_app(memory_settings(auth="oidc", oidc_issuer="https://kc.example/realms/intel",
                                     oidc_audience="ibn-sina", data_dir=str(tmp_path)))
    with TestClient(app) as c:
        token = "Bearer " + jwt.encode({"sub": "x"}, rsa.generate_private_key(public_exponent=65537, key_size=2048),
                                       algorithm="RS256")
        assert c.get("/api/documents", headers={"Authorization": token}).status_code == 503
        assert c.get("/api/whoami", headers={"Authorization": token}).status_code == 503
        assert c.get("/api/documents").status_code == 401


def test_misconfiguration_is_refused():
    with pytest.raises(ValueError):
        Authenticator(memory_settings(auth="token", api_tokens="[]"), Policy())
    with pytest.raises(ValueError):
        Authenticator(memory_settings(auth="oidc"), Policy())
    with pytest.raises(ValueError):
        Authenticator(memory_settings(auth="token", api_tokens='[{"user": "x", "sha256": "short"}]'), Policy())


def test_clearance_from_keycloak_roles_and_web_sign_in_config():
    from ibn_sina.security.auth import clearance_from_roles

    assert clearance_from_roles(["analyst", "clearance-confidential", "clearance-secret"]) == "SECRET"
    assert clearance_from_roles(["clearance-top_secret"]) == "TOP_SECRET"
    assert clearance_from_roles(["clearance-cosmic", "viewer"]) is None  # unknown levels never count
    assert clearance_from_roles([]) is None
    auth = Authenticator(memory_settings(auth="oidc", oidc_issuer="https://kc.example/realms/intel",
                                         oidc_audience="ibn-sina-api", oidc_client_id="ibn-sina-web"),
                         Policy(), jwks_client=object())
    cfg = auth.web_config(memory_settings(oidc_issuer="https://kc.example/realms/intel", oidc_client_id="ibn-sina-web"))
    assert cfg["oidc"]["authorization_endpoint"] == "https://kc.example/realms/intel/protocol/openid-connect/auth"
    assert cfg["oidc"]["token_endpoint"].endswith("/token") and cfg["oidc"]["scope"] == "openid profile"
    assert Authenticator(memory_settings(), Policy()).web_config(memory_settings()) == {"mode": "none"}


def test_concurrent_audit_appends_keep_one_valid_chain():
    from concurrent.futures import ThreadPoolExecutor

    log = AuditLog(MemoryAuditStore())
    with ThreadPoolExecutor(16) as pool:
        recs = list(pool.map(lambda i: log.record("ai.chat", f"c{i}"), range(200)))
    assert sorted(r["seq"] for r in recs) == list(range(1, 201))  # every caller got its own committed record
    assert log.verify() == {"ok": True, "records": 200, "head": log.records()[-1]["hash"], "format": FORMAT,
                            "earlier_format_records": 0}


def test_an_analyst_corrects_a_wikidata_link_and_a_viewer_cannot(client):
    entity_id = client.get("/api/entities?limit=1", headers=H("analyst-secret")).json()["items"][0]["id"]

    assert client.post(f"/api/entities/{entity_id}/wikidata", json={"wikidata_id": "nope"},
                       headers=H("analyst-secret")).status_code == 422
    set_it = client.post(f"/api/entities/{entity_id}/wikidata", json={"wikidata_id": "Q842", "note": "checked"},
                         headers=H("analyst-secret"))
    assert set_it.status_code == 200 and set_it.json()["wikidata_id"] == "Q842"

    listed = client.get("/api/entity-links", headers=H("analyst-secret")).json()
    assert [(c["wikidata_id"], c["note"]) for c in listed] == [("Q842", "checked")]
    assert client.post(f"/api/entities/{entity_id}/wikidata", json={"wikidata_id": "Q1"},
                       headers=H("viewer-unclass")).status_code == 403  # a viewer may look, not decide

    assert client.delete(f"/api/entity-links/{listed[0]['id']}", headers=H("analyst-secret")).status_code == 204
    assert client.get("/api/entity-links", headers=H("analyst-secret")).json() == []
    assert client.delete(f"/api/entity-links/{listed[0]['id']}", headers=H("analyst-secret")).status_code == 404


def test_an_analyst_clears_a_link_from_the_entity_and_the_page_is_told_who_set_it(client):
    entity_id = client.get("/api/entities?limit=1", headers=H("analyst-secret")).json()["items"][0]["id"]
    assert client.delete(f"/api/entities/{entity_id}/wikidata", headers=H("analyst-secret")).status_code == 404

    set_it = client.post(f"/api/entities/{entity_id}/wikidata", json={"wikidata_id": "Q842"},
                         headers=H("analyst-secret")).json()
    assert set_it["wikidata_id"] == "Q842" and set_it["wikidata_by_analyst"] is True
    assert client.delete(f"/api/entities/{entity_id}/wikidata", headers=H("viewer-unclass")).status_code == 403

    cleared = client.delete(f"/api/entities/{entity_id}/wikidata", headers=H("analyst-secret"))
    assert cleared.status_code == 200 and cleared.json()["wikidata_id"] is None
    assert cleared.json()["wikidata_by_analyst"] is False
    assert client.get("/api/entity-links", headers=H("analyst-secret")).json() == []


def test_the_audit_log_says_which_entities_an_analyst_decided_about(client):
    """An auditor should be able to see who joined two entities and why, not just that a request was made."""
    page = client.get("/api/entities?type=person&limit=2", headers=H("analyst-secret")).json()
    one, other = page["items"][0], page["items"][1]

    client.post(f"/api/entities/{one['id']}/merge", json={"other_id": other["id"], "note": "same officer"},
                headers=H("analyst-secret"))
    client.post(f"/api/entities/{one['id']}/wikidata", json={"wikidata_id": "Q842", "note": "registry"},
                headers=H("analyst-secret"))
    client.delete(f"/api/entities/{one['id']}/wikidata", headers=H("analyst-secret"))

    records = {r["action"]: r for r in client.get("/api/audit", headers=H("auditor")).json()}
    merge = records["entity.merge"]
    assert merge["actor"]["user"] == "ana" and merge["details"]["note"] == "same officer"
    assert set(merge["details"]["names"]) == {one["name"], other["name"]}
    link = records["entity.link"]
    assert link["details"]["wikidata_id"] == "Q842" and link["target"]
    assert records["entity.link_cleared"]["details"]["wikidata_id"] is None
    # the generic record is not written as well, so one decision is one line in the log
    paths = [r["target"] for r in client.get("/api/audit", headers=H("auditor")).json() if r["action"] == "api.request"]
    assert not any("wikidata" in (p or "") or "merge" in (p or "") for p in paths)

    overrides = client.get("/api/entity-overrides", headers=H("analyst-secret")).json()
    client.delete(f"/api/entity-overrides/{overrides[0]['id']}", headers=H("analyst-secret"))
    undone = {r["action"]: r for r in client.get("/api/audit", headers=H("auditor")).json()}["entity.decision_undone"]
    assert undone["details"]["decision"] == "same"
