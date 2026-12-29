"""Ibn Sina's OIDC check against bayt-al-hikma's shared /auth module: the same tokens, the same verdicts.

scripts/bayt_auth_vectors.mjs mints tokens with the shared module's test issuer and records what its verifier says
about each; this test runs Ibn Sina's check on the same tokens with the same public keys. CI sets
IBN_SINA_BAYT_AUTH_VECTORS to that file; without it the test is skipped.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import jwt
import pytest
from conftest import memory_settings

from ibn_sina.security.auth import CLEARANCE_ROLE, Authenticator, AuthError
from ibn_sina.security.policy import Policy

VECTORS = os.environ.get("IBN_SINA_BAYT_AUTH_VECTORS")
pytestmark = pytest.mark.skipif(not VECTORS, reason="set IBN_SINA_BAYT_AUTH_VECTORS (scripts/bayt_auth_vectors.mjs)")


class LocalKeys:
    """The shared test issuer's public keys, looked up by key id the way PyJWKClient does."""

    def __init__(self, jwks: dict) -> None:
        self.keys = jwt.PyJWKSet.from_dict(jwks)

    def get_signing_key_from_jwt(self, token: str):
        kid = jwt.get_unverified_header(token).get("kid")
        return next(k for k in self.keys.keys if k.key_id == kid)


def _cases():
    data = json.loads(Path(VECTORS).read_text()) if VECTORS else {"cases": []}
    return data, data["cases"]


DATA, CASES = _cases()


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_same_verdict_as_the_shared_module(case):
    auth = Authenticator(memory_settings(auth="oidc", oidc_issuer=DATA["issuer"], oidc_audience=DATA["audience"]),
                         Policy(), jwks_client=LocalKeys(DATA["jwks"]))
    want = case["bayt"]
    try:
        p = auth.authenticate(f"Bearer {case['token']}" if case["token"] else None)
    except AuthError as exc:
        assert not want["ok"], f"Ibn Sina refused a token the shared module accepts: {exc}"
        assert exc.code == want["code"], f"refused as {exc.code}, the shared module says {want['code']}"
        return
    assert want["ok"], f"Ibn Sina accepted a token the shared module refuses ({want['code']})"
    assert p.user == want["username"]
    # Ibn Sina reads clearance-<level> roles as the clearance, not as roles; every other role is the same
    assert sorted(p.roles) == [r for r in want["roles"] if not r.startswith(CLEARANCE_ROLE)]


def test_the_vectors_cover_both_outcomes():
    assert {c["bayt"]["ok"] for c in CASES} == {True, False}
    assert {c["bayt"]["code"] for c in CASES if not c["bayt"]["ok"]} >= {"missing", "invalid", "expired"}
