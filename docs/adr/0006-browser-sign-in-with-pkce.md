# 0006: The web page signs in as a public client with PKCE

**Context.** The built-in web page needs organisational sign-in. Options were a server-side session (the API as
a confidential client with cookies) or the browser as a public client.

**Decision.** The page runs the OAuth 2.0 Authorization Code flow with PKCE against Keycloak and sends the access
token as a bearer token, exactly like any other client. The API stays stateless and validates tokens only. Tokens
live in the tab's session storage and refresh before they expire; sign-out revokes the token through the API's
revocation list and ends the Keycloak session.

**Consequences.** No session store or cookie handling in the API, and scripts and the page authenticate the same
way. A script running in the page (an XSS) could read the token, so the page keeps no third-party scripts and the
proxy sets strict headers; access tokens are short-lived (15 minutes in the development realm) and revocable.
