# Signing in

Ibn Sina has three sign-in modes (`IBN_SINA_AUTH`):

| mode | who uses it | how the web page signs in |
|---|---|---|
| `none` | one person on a laptop | no sign-in; everything belongs to one anonymous user |
| `token` | scripts, small teams, tests | paste an API token (configured by its SHA-256 in `IBN_SINA_API_TOKENS`) |
| `oidc` | an organisation with Keycloak (or another OpenID Connect provider) | a **Sign in** button that goes to the provider's login page |

## OIDC with Keycloak

The web page uses the Authorization Code flow with PKCE as a public client, which is the standard way for a
browser application: the browser goes to Keycloak's login page, Keycloak sends it back with a one-time code, and
the page exchanges the code (with its PKCE verifier) for an access token. The API never sees a password; it
checks each access token's signature against Keycloak's keys, its issuer, audience and expiry.

* The access token lives in the tab's session storage and is refreshed a minute before it expires (the
  development realm issues 15-minute tokens). Closing the tab forgets it.
* **Sign out** clears the tokens and ends the Keycloak session, then returns to the page.
* The code is removed from the address bar as soon as it is used, and a callback whose `state` doesn't match
  the one this tab started is refused.

### Settings

```
IBN_SINA_AUTH=oidc
IBN_SINA_OIDC_ISSUER=https://keycloak.example/realms/ibn-sina   # exactly the "iss" in tokens
IBN_SINA_OIDC_AUDIENCE=ibn-sina-api                             # tokens must name the API as audience
IBN_SINA_OIDC_CLIENT_ID=ibn-sina-web                            # the public client the web page signs in with
# optional
IBN_SINA_OIDC_JWKS_URL=http://keycloak:8080/realms/ibn-sina/protocol/openid-connect/certs  # default: found through OIDC discovery; set it if the API reaches Keycloak by another name
IBN_SINA_OIDC_SCOPE=openid profile
IBN_SINA_OIDC_AUTHORIZATION_URL= / IBN_SINA_OIDC_TOKEN_URL= / IBN_SINA_OIDC_LOGOUT_URL=   # non-Keycloak providers
```

Without `IBN_SINA_OIDC_CLIENT_ID` the API still accepts OIDC bearer tokens (for other services and scripts),
and the web page falls back to pasting a token.

### How a token is checked

The same way as bayt-al-hikma's shared `/auth` module (0.15.0, from Nizam al-Mulk), so all five platforms accept
and refuse the same tokens. Ibn Sina is Python, so it follows the module's rules rather than importing it, and CI
checks the two agree: `scripts/bayt_auth_vectors.mjs` mints tokens with the module's own test issuer and records
its verdicts, and `tests/test_bayt_auth.py` checks Ibn Sina reaches the same one for each (accepted with the same
user and roles, or refused for the same reason). The rules:

* signature RS256, PS256 or ES256, from the provider's keys (found through OIDC discovery,
  `<issuer>/.well-known/openid-configuration`, unless `IBN_SINA_OIDC_JWKS_URL` is set);
* issuer and audience exactly as configured; expiry and subject required; 5 seconds of clock tolerance;
* an access token only: an ID or refresh token (`typ` other than `Bearer`) is refused;
* an expired, revoked or otherwise refused token is 401; if the provider's keys can't be fetched the API answers
  503 (the check is unavailable, the token may be fine).

### Roles and clearance

Roles are Keycloak realm roles (`realm_access.roles`) and this client's roles (`resource_access`), the same claim
names Nizam and Ibn al-Haytham use, so one realm can serve all three, and a plain `roles` or `groups` claim for
Auth0, Entra ID or Cognito: `viewer`, `analyst`, `reviewer`, `ingest`, `auditor`, `admin` (see
`security/policy.py` for what each may do).

Clearance comes from a `clearance` claim if the token has one, otherwise from realm roles named
`clearance-unclassified`, `clearance-confidential`, `clearance-secret` or `clearance-top_secret` (the highest
wins). Roles are the default because Keycloak 24 and later drop custom user attributes unless the realm's user
profile declares them. A user with neither gets `IBN_SINA_AUTH_DEFAULT_CLEARANCE` (UNCLASSIFIED).

### The development realm

`deploy/keycloak/ibn-sina-realm.json` sets up all of the above for local use:

* client `ibn-sina-web`: public, PKCE (S256) required, redirects to `http://localhost:8000/*`, with an audience
  mapper that puts `ibn-sina-api` in access tokens;
* the six roles and four clearance roles;
* three users with **development-only passwords**: `ana` (analyst, SECRET), `vic` (viewer, UNCLASSIFIED) and
  `rev` (reviewer, SECRET).

Start it with `docker compose --profile keycloak up` and the settings in `docker-compose.yml`. For a real
deployment, create the realm from this file, delete the three users, add your own redirect URIs, and run
Keycloak in production mode behind TLS.

### Revoking tokens

A signed token stays valid until it expires, even after Keycloak ends the session; the revocation list refuses it
earlier. It is checked on every request (with a five-second cache per process, so another API process notices a
revocation within five seconds).

* **Signing out** of the web page revokes the access token it was using (`POST /api/auth/logout`, by the token's
  `jti`), so a copied token stops working at once, not 15 minutes later. API tokens are shared secrets, so signing
  out with one doesn't revoke it.
* **An admin** (permission `auth:revoke`) can revoke, through `POST /api/auth/revocations`:
  * `{"user": "ana"}`: every token issued to that user until now, by user name or OIDC subject ("sign out
    everywhere", a stolen laptop, someone who left). A new sign-in afterwards works. API tokens have no issue time,
    so all of the user's API tokens stay refused until the entry is removed;
  * `{"jti": "..."}`: one OIDC token;
  * `{"token_sha256": "..."}`: one API token, by the hash it is configured with.
* `GET /api/auth/revocations` lists them (an API token's hash is shortened), and
  `DELETE /api/auth/revocations/<key>` removes one. Each revocation is written to the audit log, and a refused
  token shows there as `auth.denied` with reason `token revoked`.

Entries for single OIDC tokens are deleted once the token would have expired anyway; user cut-offs stay until
removed. Token issue times are whole seconds, so a token issued in the same second as a cut-off is refused too.

### What is tested

CI starts Keycloak 26 with this realm and runs `tests/test_keycloak.py`: it signs in through Keycloak's login
form with PKCE, calls the API as `ana` and `vic` (roles, clearance, documents hidden by clearance, a viewer
refused the assistant), uses a refresh token, and checks that a wrong password, a missing PKCE verifier, a
tampered token and an ID token (wrong audience) are all refused, and that signing out revokes a real Keycloak
token while a new sign-in still works. The same job then clicks through the web page's flow in Chromium
(`e2e/test_signin.py`): Sign in, Keycloak's own login form, back on the page as `ana` (analyst, cleared SECRET)
with the code gone from the address bar, an upload and a cited answer, Sign out ending Keycloak's session and
revoking the token (a request with it is refused, and signing in again asks for the password); and `vic`
(viewer) refused an upload. It also revokes the page's token behind its back (as signing out in another tab would) and checks that the
next request tells the analyst their sign-in has ended and offers Sign in, rather than carrying on as anonymous:
`/api/whoami` answers 401 to a token that was sent and refused, where it used to answer as anonymous. A forged callback is still checked only in the simulated browser.
