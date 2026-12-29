"""Authentication: no auth (development), static API tokens, or OpenID Connect bearer tokens (Keycloak).

* ``none``  - every request acts as an unrestricted local user (the previous behaviour).
* ``token`` - ``Authorization: Bearer <token>``; tokens are configured by their SHA-256 only, with a user, roles
  and a clearance, in ``IBN_SINA_API_TOKENS`` (JSON) or a file.
* ``oidc``  - a signed access token from the identity provider, checked the way bayt-al-hikma's shared ``/auth``
  module checks one (v0.15.0, taken from Nizam al-Mulk), so every platform accepts and refuses the same tokens:
  signature (RS256, PS256 or ES256) from the provider's keys, found through OIDC discovery unless
  ``IBN_SINA_OIDC_JWKS_URL`` is set; issuer; audience; expiry and subject, with 5 seconds of clock tolerance; and
  that it is an access token (an ID or refresh token, ``typ`` other than ``Bearer``, is refused). Roles come from
  Keycloak's ``realm_access.roles`` and this client's ``resource_access`` roles, and from a plain ``roles`` or
  ``groups`` claim (Auth0, Entra ID, Cognito); the clearance comes from a claim or a ``clearance-<level>`` role.
  CI mints tokens with the shared module's test issuer and checks both verdicts agree (tests/test_bayt_auth.py).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ibn_sina.briefing import classification as cls
from ibn_sina.security import UNRESTRICTED, Principal
from ibn_sina.security.policy import Policy


class AuthError(Exception):
    """A refused token. ``code`` follows bayt-al-hikma's ``AuthError``: missing, invalid and expired are the
    caller's (401); unavailable means the provider's keys could not be fetched (503)."""

    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


ALGORITHMS = ["RS256", "PS256", "ES256"]  # the shared module's list
CLOCK_TOLERANCE_SEC = 5


def _strings(v) -> list[str]:
    items = v if isinstance(v, list) else [v] if isinstance(v, str) else []
    return [x.strip() for x in items if isinstance(x, str) and x.strip()]


def roles_from_claims(claims: dict, audience: str) -> list[str]:
    """Roles as bayt-al-hikma's ``identityFromClaims`` reads them."""
    realm = claims.get("realm_access") or {}
    resource = (claims.get("resource_access") or {}).get(audience) or {}
    return list(dict.fromkeys(_strings(realm.get("roles")) + _strings(resource.get("roles"))
                              + _strings(claims.get("roles")) + _strings(claims.get("groups"))))


class DiscoveredJWKS:
    """The issuer's key set, found through OIDC discovery once (``jwks_uri``); retried on the next call if that
    fails, as the shared module's ``discoveredJwks`` does."""

    def __init__(self, issuer: str) -> None:
        self.issuer = issuer.rstrip("/")
        self._client = None

    def get_signing_key_from_jwt(self, token: str):
        import httpx
        import jwt

        if self._client is None:
            try:
                r = httpx.get(self.issuer + "/.well-known/openid-configuration", timeout=5)
                r.raise_for_status()
                uri = r.json().get("jwks_uri")
            except Exception as exc:
                raise jwt.PyJWKClientConnectionError(f"OIDC discovery failed: {type(exc).__name__}") from exc
            if not uri:
                raise jwt.PyJWKClientConnectionError("OIDC discovery has no jwks_uri")
            self._client = jwt.PyJWKClient(uri, cache_keys=True, lifespan=300)
        return self._client.get_signing_key_from_jwt(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Authenticator:
    def __init__(self, settings, policy: Policy, jwks_client: Any | None = None) -> None:
        self.mode = settings.auth
        self.policy = policy
        self.default_clearance = cls.normalize(settings.auth_default_clearance)
        self.tokens: list[dict[str, Any]] = []
        if self.mode == "token":
            raw = settings.api_tokens or (Path(settings.api_tokens_file).read_text() if settings.api_tokens_file
                                          else "[]")
            self.tokens = json.loads(raw)
            for t in self.tokens:
                if not isinstance(t, dict) or len(str(t.get("sha256", ""))) != 64 or not t.get("user"):
                    raise ValueError("each API token needs a user and the token's sha256")
            if not self.tokens:
                raise ValueError("IBN_SINA_AUTH=token needs at least one token in IBN_SINA_API_TOKENS")
        self.revocations = None  # a RevocationList, set by build_services
        self.oidc = None
        if self.mode == "oidc":
            if not (settings.oidc_issuer and settings.oidc_audience):
                raise ValueError("IBN_SINA_AUTH=oidc needs IBN_SINA_OIDC_ISSUER and IBN_SINA_OIDC_AUDIENCE")
            if jwks_client is None:
                import jwt

                jwks_client = (jwt.PyJWKClient(settings.oidc_jwks_url, cache_keys=True, lifespan=300)
                               if settings.oidc_jwks_url else DiscoveredJWKS(settings.oidc_issuer))
            self.oidc = {"issuer": settings.oidc_issuer, "audience": settings.oidc_audience,
                         "clearance_claim": settings.oidc_clearance_claim, "jwks": jwks_client}

    def authenticate(self, authorization: str | None) -> Principal:
        if self.mode == "none":
            return UNRESTRICTED
        if not authorization or not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
            raise AuthError("missing bearer token", "missing")
        token = authorization[7:].strip()
        return self._token(token) if self.mode == "token" else self._jwt(token)

    def _principal(self, user: str, roles, clearance: str | None, method: str, **token) -> Principal:
        roles = tuple(sorted(set(roles)))
        p = Principal(user, roles, cls.normalize(clearance) if clearance else self.default_clearance, method,
                      self.policy.permissions(roles), **token)
        if self.revocations is not None:
            hit = self.revocations.revoked(token_id=p.token_id, users=tuple({user, p.subject} - {None}),
                                           issued_at=p.issued_at)
            if hit is not None:
                raise AuthError("token revoked")
        return p

    def _token(self, token: str) -> Principal:
        digest = token_hash(token)
        for t in self.tokens:
            if hmac.compare_digest(digest, str(t["sha256"]).lower()):
                return self._principal(t["user"], t.get("roles", []), t.get("clearance"), "token",
                                       token_id=f"sha256:{digest}")
        raise AuthError("unknown token")

    def _jwt(self, token: str) -> Principal:
        import jwt

        o = self.oidc
        try:
            key = o["jwks"].get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=ALGORITHMS, audience=o["audience"], issuer=o["issuer"],
                                leeway=CLOCK_TOLERANCE_SEC, options={"require": ["exp", "iss", "aud", "sub"]})
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("token expired", "expired") from exc
        except jwt.PyJWKClientConnectionError as exc:  # the provider's keys could not be fetched: ours, not theirs
            raise AuthError(f"cannot check token: {exc}", "unavailable") from exc
        except Exception as exc:  # wrong issuer or audience, bad signature, unknown key, unexpected algorithm
            raise AuthError(f"invalid token: {type(exc).__name__}") from exc
        if claims.get("typ") is not None and claims.get("typ") != "Bearer":
            raise AuthError(f"not an access token (typ {claims.get('typ')})")
        if not (isinstance(claims.get("sub"), str) and claims["sub"].strip()):
            raise AuthError("token has no subject")
        roles = roles_from_claims(claims, o["audience"])
        user = (claims.get("preferred_username") or "").strip() or claims["sub"].strip()
        clearance = claims.get(o["clearance_claim"]) or clearance_from_roles(roles)
        def stamp(v):
            return (datetime.fromtimestamp(v, UTC) if isinstance(v, int | float) else None)
        return self._principal(user, [r for r in roles if not r.startswith(CLEARANCE_ROLE)], clearance, "oidc",
                               token_id=f"jti:{claims['jti']}" if claims.get("jti") else None,
                               issued_at=stamp(claims.get("iat")), expires_at=stamp(claims.get("exp")),
                               subject=claims.get("sub"))

    def web_config(self, settings) -> dict[str, Any]:
        """What the web page needs to sign in: the mode and, for OIDC with a public client, the endpoints."""
        out: dict[str, Any] = {"mode": self.mode}
        if self.mode == "oidc" and settings.oidc_client_id:
            base = settings.oidc_issuer.rstrip("/") + "/protocol/openid-connect"
            out["oidc"] = {"issuer": settings.oidc_issuer, "client_id": settings.oidc_client_id,
                           "scope": settings.oidc_scope,
                           "authorization_endpoint": settings.oidc_authorization_url or base + "/auth",
                           "token_endpoint": settings.oidc_token_url or base + "/token",
                           "end_session_endpoint": settings.oidc_logout_url or base + "/logout"}
        return out


CLEARANCE_ROLE = "clearance-"


def clearance_from_roles(roles) -> str | None:
    """The highest clearance among realm roles named ``clearance-<level>`` (e.g. clearance-secret), or None.
    Roles avoid custom user attributes, which Keycloak's user profile drops unless declared."""
    best = None
    for r in roles:
        if r.startswith(CLEARANCE_ROLE):
            code = cls.normalize(r[len(CLEARANCE_ROLE):])
            if code not in cls.LEVEL_NAMES:
                continue  # an unknown level must never count (unknown labels rank above everything)
            if best is None or cls.level(code).rank > cls.level(best).rank:
                best = code
    return best
