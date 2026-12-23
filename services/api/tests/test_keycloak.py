"""Sign-in against a real Keycloak with the development realm (deploy/keycloak/ibn-sina-realm.json).

Runs only when IBN_SINA_TEST_KEYCLOAK_URL is set (CI starts Keycloak for it). It does what the web page does:
the Authorization Code flow with PKCE through Keycloak's login form, then calls the API with the token.
"""

from __future__ import annotations

import base64
import hashlib
import html
import os
import re
import secrets
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
from conftest import SAMPLES, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.main import create_app
from ibn_sina.security import SYSTEM, acting_as
from ibn_sina.services import build_services

KC = os.environ.get("IBN_SINA_TEST_KEYCLOAK_URL")
pytestmark = pytest.mark.skipif(not KC, reason="set IBN_SINA_TEST_KEYCLOAK_URL to run against Keycloak")
ISSUER = f"{KC}/realms/ibn-sina" if KC else ""
REDIRECT = "http://localhost:8000/"


def sign_in(username: str, password: str, send_verifier: bool = True) -> dict:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    with httpx.Client(follow_redirects=False, timeout=20) as web:
        page = web.get(f"{ISSUER}/protocol/openid-connect/auth?" + urlencode({
            "client_id": "ibn-sina-web", "response_type": "code", "scope": "openid profile",
            "redirect_uri": REDIRECT, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}))
        assert page.status_code == 200, page.text[:300]
        action = html.unescape(re.search(r'<form[^>]+id="kc-form-login"[^>]+action="([^"]+)"', page.text).group(1))
        # Keycloak marks its session cookies Secure; browsers send those to http://localhost, httpx doesn't.
        cookie = "; ".join(f"{c.name}={c.value}" for c in web.cookies.jar)
        back = web.post(action, data={"username": username, "password": password, "credentialId": ""},
                        headers={"Cookie": cookie})
        assert back.status_code == 302, back.text[:300]
        location = back.headers["location"]
        assert location.startswith(REDIRECT)
        query = parse_qs(urlparse(location).query)
        assert query["state"] == [state]
        tokens = web.post(f"{ISSUER}/protocol/openid-connect/token", data={
            "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
            "client_id": "ibn-sina-web", **({"code_verifier": verifier} if send_verifier else {})})
        assert tokens.status_code == 200, tokens.text
        return tokens.json()


@pytest.fixture(scope="module")
def client():
    s = build_services(memory_settings(auth="oidc", oidc_issuer=ISSUER, oidc_audience="ibn-sina-api",
                                       oidc_client_id="ibn-sina-web"), pdf=False)
    with acting_as(SYSTEM):
        s.ingestor.ingest_bytes("open.md", (SAMPLES / "msma-vessel-reporting-policy.md").read_bytes())
        s.ingestor.ingest_bytes("restricted.md", b"# Restricted\n\nThe Sable Horizon will be boarded at Tessaly.",
                                classification="SECRET")
    with TestClient(create_app(services=s)) as c:
        yield c
    s.close()


def test_web_page_sign_in_config(client):
    cfg = client.get("/api/auth/config").json()
    assert cfg["mode"] == "oidc" and cfg["oidc"]["client_id"] == "ibn-sina-web"
    assert httpx.get(cfg["oidc"]["authorization_endpoint"], params={"client_id": "ibn-sina-web"}).status_code in (
        200, 302, 400)  # the endpoint exists at the advertised address


def test_keycloak_tokens_sign_in_with_roles_and_clearance(client):
    ana = sign_in("ana", "ana-dev-password")
    me = client.get("/api/whoami", headers={"Authorization": f"Bearer {ana['access_token']}"}).json()
    assert me["user"] == "ana" and "analyst" in me["roles"] and me["clearance"] == "SECRET"
    assert not any(r.startswith("clearance-") for r in me["roles"])
    docs = client.get("/api/documents", headers={"Authorization": f"Bearer {ana['access_token']}"}).json()
    assert len(docs) == 2

    vic = sign_in("vic", "vic-dev-password")
    h = {"Authorization": f"Bearer {vic['access_token']}"}
    assert client.get("/api/whoami", headers=h).json()["clearance"] == "UNCLASSIFIED"
    assert len(client.get("/api/documents", headers=h).json()) == 1  # the SECRET one is hidden
    assert client.post("/api/agent", json={"question": "x"}, headers=h).status_code == 403  # viewers can't

    # The refresh token gives a new access token that works too.
    fresh = httpx.post(f"{ISSUER}/protocol/openid-connect/token", data={
        "grant_type": "refresh_token", "refresh_token": ana["refresh_token"], "client_id": "ibn-sina-web"}).json()
    assert client.get("/api/whoami", headers={"Authorization": f"Bearer {fresh['access_token']}"}).status_code == 200


def test_bad_logins_and_tampered_tokens_are_refused(client):
    with pytest.raises(AssertionError):
        sign_in("ana", "wrong-password")
    with pytest.raises(AssertionError, match="PKCE|code_verifier|invalid_grant"):
        sign_in("ana", "ana-dev-password", send_verifier=False)  # the realm enforces PKCE
    ana = sign_in("ana", "ana-dev-password")
    head, body, sig = ana["access_token"].split(".")
    forged = ".".join([head, body, sig[:-4] + ("AAAA" if not sig.endswith("AAAA") else "BBBB")])
    assert client.get("/api/whoami", headers={"Authorization": f"Bearer {forged}"}).json().get("user") != "ana"
    assert client.get("/api/documents", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    # The id token is for the web client, not the API audience.
    assert client.get("/api/documents", headers={"Authorization": f"Bearer {ana['id_token']}"}).status_code == 401


def test_signing_out_revokes_the_keycloak_token(client):
    ana = sign_in("ana", "ana-dev-password")
    h = {"Authorization": f"Bearer {ana['access_token']}"}
    assert client.get("/api/documents", headers=h).status_code == 200
    assert client.post("/api/auth/logout", headers=h).json() == {"revoked": True}  # Keycloak tokens carry a jti
    assert client.get("/api/documents", headers=h).status_code == 401
    other = sign_in("ana", "ana-dev-password")  # a new sign-in still works
    assert client.get("/api/documents", headers={"Authorization": f"Bearer {other['access_token']}"}).status_code == 200
