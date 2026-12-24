"""Token revocation: sign-out revokes the page's token, an admin can revoke one token or everything a user was
issued, and revoked tokens are refused before they expire."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from conftest import memory_settings
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from ibn_sina.main import create_app
from ibn_sina.security.auth import token_hash
from ibn_sina.security.revocation import MemoryRevocationStore, RevocationList
from ibn_sina.services import build_services

ISS = "https://kc.example/realms/intel"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def tok(user="ana", jti="t-1", roles=("analyst",), iat=None, **over) -> str:
    now = int(time.time())
    claims = {"iss": ISS, "aud": "ibn-sina-api", "sub": f"sub-{user}", "preferred_username": user, "jti": jti,
              "iat": now if iat is None else iat, "exp": now + 900, "realm_access": {"roles": list(roles)}, **over}
    return "Bearer " + jwt.encode(claims, KEY, algorithm="RS256")


@pytest.fixture
def oidc():
    s = build_services(memory_settings(auth="oidc", oidc_issuer=ISS, oidc_audience="ibn-sina-api"), pdf=False)
    s.auth.oidc["jwks"] = SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=KEY.public_key()))
    with TestClient(create_app(services=s)) as c:
        c.services = s
        yield c
    s.close()


def H(t):
    return {"Authorization": t}


def test_sign_out_revokes_only_that_token(oidc):
    a1, a2 = tok(jti="a1"), tok(jti="a2")
    assert oidc.get("/api/whoami", headers=H(a1)).json()["user"] == "ana"
    assert oidc.post("/api/auth/logout", headers=H(a1)).json() == {"revoked": True}
    assert oidc.get("/api/documents", headers=H(a1)).status_code == 401
    assert oidc.get("/api/whoami", headers=H(a1)).status_code == 401  # a refused token is reported, not ignored
    assert oidc.get("/api/documents", headers=H(a2)).status_code == 200  # another session of ana's still works
    assert oidc.post("/api/auth/logout").status_code == 401
    actions = [r["action"] for r in oidc.services.audit.records()]
    assert "auth.logout" in actions and "auth.denied" in actions


def test_admin_revokes_everything_a_user_was_issued(oidc):
    admin = tok(user="boss", jti="b1", roles=("admin",))
    old = tok(jti="o1", iat=int(time.time()) - 60)
    assert oidc.get("/api/documents", headers=H(old)).status_code == 200
    assert oidc.post("/api/auth/revocations", json={"user": "ana", "reason": "laptop stolen"},
                     headers=H(admin)).status_code == 201
    assert oidc.get("/api/documents", headers=H(old)).status_code == 401
    time.sleep(1.1)  # token times are whole seconds: one issued in the cut-off's second is refused (fails closed)
    fresh = tok(jti="n1")  # signed in again after the cut-off
    assert oidc.get("/api/documents", headers=H(fresh)).status_code == 200
    listed = oidc.get("/api/auth/revocations", headers=H(admin)).json()
    assert listed[0]["key"] == "user:ana" and listed[0]["reason"] == "laptop stolen"
    assert listed[0]["revoked_by"] == "boss"
    assert oidc.get("/api/auth/revocations", headers=H(fresh)).status_code == 403  # analysts can't see or revoke
    assert oidc.post("/api/auth/revocations", json={"user": "boss"}, headers=H(fresh)).status_code == 403
    assert oidc.delete("/api/auth/revocations/user:ana", headers=H(admin)).status_code == 204
    assert oidc.get("/api/documents", headers=H(old)).status_code == 200
    assert oidc.delete("/api/auth/revocations/user:ana", headers=H(admin)).status_code == 404
    # One token by its id, and the subject claim works as well as the user name.
    assert oidc.post("/api/auth/revocations", json={"jti": "o1"}, headers=H(admin)).status_code == 201
    assert oidc.get("/api/documents", headers=H(old)).status_code == 401
    assert oidc.post("/api/auth/revocations", json={"user": "sub-ana"}, headers=H(admin)).status_code == 201
    assert oidc.get("/api/documents", headers=H(tok(jti="z9", iat=int(time.time()) - 5))).status_code == 401
    assert oidc.post("/api/auth/revocations", json={"user": "x", "jti": "y"}, headers=H(admin)).status_code == 422


def test_api_tokens_are_revoked_by_an_admin_not_by_signing_out():
    tokens = [{"sha256": token_hash("adm"), "user": "root", "roles": ["admin"]},
              {"sha256": token_hash("v1"), "user": "vic", "roles": ["viewer"]},
              {"sha256": token_hash("v2"), "user": "vic", "roles": ["viewer"]}]
    s = build_services(memory_settings(auth="token", api_tokens=json.dumps(tokens)), pdf=False)
    try:
        with TestClient(create_app(services=s)) as c:
            assert c.post("/api/auth/logout", headers=H("Bearer v1")).json() == {"revoked": False}
            assert c.get("/api/documents", headers=H("Bearer v1")).status_code == 200
            r = c.post("/api/auth/revocations", json={"token_sha256": token_hash("v1").upper()},
                       headers=H("Bearer adm"))
            assert r.status_code == 201 and len(r.json()["value"]) < 20  # the list never shows the whole hash
            assert c.get("/api/documents", headers=H("Bearer v1")).status_code == 401
            assert c.get("/api/documents", headers=H("Bearer v2")).status_code == 200
            c.post("/api/auth/revocations", json={"user": "vic"}, headers=H("Bearer adm"))
            assert c.get("/api/documents", headers=H("Bearer v2")).status_code == 401  # API tokens have no issue time
            assert c.get("/api/documents", headers=H("Bearer adm")).status_code == 200
    finally:
        s.close()


def test_cache_and_expiry():
    store = MemoryRevocationStore()
    a, b = RevocationList(store, cache_seconds=60), RevocationList(store, cache_seconds=0)
    assert a.revoked(token_id="jti:x", users=("ana",), issued_at=None) is None
    b.add("jti:x", "admin")
    assert b.revoked(token_id="jti:x", users=(), issued_at=None) is not None
    assert a.revoked(token_id="jti:x", users=("ana",), issued_at=None) is None  # another process: cached up to 60 s
    a.clear_cache()
    assert a.revoked(token_id="jti:x", users=("ana",), issued_at=None) is not None
    b.add("jti:old", "admin", expires_at=datetime.now(UTC) - timedelta(seconds=1))
    b.add("jti:y", "admin")  # adding sweeps entries whose tokens have expired anyway
    assert "jti:old" not in [r.key for r in b.list()]
