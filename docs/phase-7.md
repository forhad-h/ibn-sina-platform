# Phase 7 (first part): sign-in, permissions, clearance and an audit log

Before this change, anyone who could reach the API could read every document, ask anything and run every tool.
Now each request has a **principal**: a user with roles and a clearance. Roles decide what the user may do.
Clearance decides what the user may see. Every AI action and every change is written to a hash-chained audit
log, which anyone holding the `auditor` role can verify.

## Sign-in (`IBN_SINA_AUTH`)

| Mode | For | How |
|---|---|---|
| `none` (default) | development, the demo | every request acts as an unrestricted local user, as before |
| `token` | small deployments, services, CI | `Authorization: Bearer <token>`; tokens are configured by SHA-256 only, with user, roles and clearance (`ibn-sina token --user ana --role analyst --clearance SECRET` prints an entry) |
| `oidc` | production | a signed JWT from the identity provider, checked against its keys (JWKS), issuer, audience and expiry |

With OIDC:

* roles come from `realm_access.roles` plus this client's `resource_access` roles. These are the claim names
  Nizam and Ibn al-Haytham use, so one Keycloak realm can serve all three, as the reuse guide asks;
* clearance comes from a claim (`IBN_SINA_OIDC_CLEARANCE_CLAIM`, default `clearance`, using the shared
  classification codes);
* a token without a clearance gets `IBN_SINA_AUTH_DEFAULT_CLEARANCE` (UNCLASSIFIED).

The built-in UI has a token box for `token` mode. An OIDC login page belongs to the identity provider and is
not built here.

## Permissions

Every API route maps to one permission (`security/policy.py`), and a test checks that no route is left
unmapped. Roles grant permissions:

| Role | Grants |
|---|---|
| `viewer` | read documents, chat, read briefings, entities, positions, anomalies and workflows |
| `analyst` | viewer + the research assistant and all its tools, start workflows, write briefings, upload documents, merge and split entities, mark anomalies |
| `reviewer` | analyst + review workflows (the human checkpoint) |
| `ingest` | upload documents, push positions, entity feeds (for upstream services) |
| `auditor` | viewer + read and verify the audit log |
| `admin` | everything, including rebuilding the entity graph |

Assistant tools are permissions too (`tool:track_positions`, `tool:*`), so a role can chat without reading
tracks. A tool the role lacks returns an error that the assistant reports as a gap. `IBN_SINA_POLICY_FILE`
replaces the role grants with a JSON file. The spec names OPA, and the reuse guide notes that Nizam runs
Cerbos. This table is the same decision (role, then permission) kept in-process. An external policy engine can
replace `Policy` later.

## Clearance

Documents carry the shared classification codes. A principal sees material at or below their clearance, and
never anything above it:

* **Retrieval**: chat, research and briefings only ever search the documents the caller may read. The
  restriction is applied as a document scope inside the retriever, so nothing hidden can be cited.
* **Documents and chunks**: hidden documents are left out of lists and return 404 by id, so their existence
  doesn't leak.
* **The entity graph**: a fact, relation, timeline entry, name or identifier that only a hidden document states
  is removed. An entity that only hidden documents name is not found at all, including by searching its IMO.
  Dossiers, graphs, paths and relation evidence are filtered the same way. In the tests, an UNCLASSIFIED viewer
  doesn't see that a SECRET report names the Kestrel Dawn's operator, while a SECRET analyst does.
* **Briefings**: a briefing is classified at its highest-cited source and is hidden from anyone cleared below
  that.
* **Workflows**: a run researches with its starter's clearance. Anyone cleared below that can't see it.
* **Positions and anomalies** carry no marking and are visible to anyone with the read permission.

Streaming answers and background workflows carry the caller's principal into their threads.

## Audit log

Every AI action and every change is recorded:

* `ai.chat`, `ai.agent` (with tool calls and inputs);
* `ai.briefing`, `ai.workflow.start`, `ai.workflow.analysis`, `workflow.review`;
* every mutating request and every briefing download (`api.request`);
* every rejected sign-in and policy denial (`auth.denied`, `policy.denied`).

Questions and answers are stored as SHA-256 digests. The log proves what was asked and answered without
becoming a second copy of classified text.

Record format (a candidate shared format for bayt-al-hikma, where the reuse guide places the audit log that
al-Idrisi Plan 16 and Nizam Plan 15 will build):

```json
{"seq": 42, "at": "2026-12-23T04:05:06.789+00:00",
 "actor": {"user": "ana", "roles": ["analyst"], "method": "token", "clearance": "SECRET"},
 "action": "ai.agent", "target": "<conversation id>", "outcome": "verified",
 "details": {"question_sha256": "...", "answer_sha256": "...", "tools": [...], "cited": [...]},
 "prev": "<hash of record 41, or 64 zeros for the first>",
 "hash": "<sha256 of the canonical JSON of every field except hash>"}
```

Canonical JSON means keys sorted, no spaces, UTF-8 (`json.dumps(..., sort_keys=True, separators=(",", ":"),
ensure_ascii=False)`). Records are appended under a Postgres advisory lock, so the chain has one order across
processes. A trigger refuses any `UPDATE` or `DELETE` on `audit_log`. `GET /api/audit/verify` (or
`ibn-sina audit verify`) walks the chain and names the first record that was changed, removed or relinked, and
it returns the latest hash so that hash can be anchored elsewhere. The tests tamper with records in memory and
in Postgres (with the trigger switched off), and verification catches both.

## Not covered yet

* **Ownership of conversations and runs.** These have unguessable ids, and runs are filtered by clearance, but
  a principal with the right clearance who learns another user's conversation id can read it.
* **An OIDC login flow in the built-in UI** (paste a token for now), and token revocation lists. JWT expiry is
  enforced.
* **The rest of Phase 7:** air-gap mode, input and output filtering, PII redaction, a red-team harness,
  observability, load tests and a deploy guide.
* **Keycloak itself** is not run in CI. OIDC is tested with tokens signed by a test key, covering expired, wrong
  audience, wrong issuer and wrong key.
