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
| `oidc` | production | a signed access token from the identity provider, checked by bayt-al-hikma's shared rules: keys (JWKS), issuer, audience, expiry, access tokens only (docs/sign-in.md) |

With OIDC:

* roles come from `realm_access.roles` plus this client's `resource_access` roles, and a plain `roles` or
  `groups` claim. These are the claim names Nizam and Ibn al-Haytham use, so one Keycloak realm can serve all
  three, as the reuse guide asks;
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

## The image itself

CI scans the API image (failing on any HIGH or CRITICAL vulnerability with a fix available), writes its
CycloneDX SBOM, and signs the image by digest with Sigstore's keyless signing, attesting the SBOM, then verifies
both as a deploy would and checks that an unsigned image and another repository's identity are refused
(`scripts/image_scan.sh`, `scripts/image_sign.sh`, CI's `image` job). The haytham-platform and majid-platform
builds do the same, so the three images are held to one standard. docs/deploy.md has the command a deploy runs.

## Audit log

Every AI action and every change is recorded:

* `ai.chat`, `ai.agent` (with tool calls and inputs);
* `ai.briefing`, `ai.workflow.start`, `ai.workflow.analysis`, `workflow.review`;
* every analyst decision about the entity graph, by name rather than by URL: `entity.merge` (both names and the
  reason), `entity.split`, `entity.link`, `entity.link_cleared`, `entity.decision_undone`;
* every other mutating request and every briefing download (`api.request`);
* every rejected sign-in and policy denial (`auth.denied`, `policy.denied`).

Questions and answers are stored as SHA-256 digests. The log proves what was asked and answered without
becoming a second copy of classified text.

Record format: bayt-al-hikma's shared audit log (`/audit`, 0.9.0), the one al-Idrisi Plan 16 and Nizam Plan 15
use, so the TypeScript platforms verify Ibn Sina's chain with the same code:

```json
{"seq": 42, "at": "2026-12-23T04:05:06.789+00:00",
 "actor": {"user": "ana", "roles": ["analyst"], "method": "token", "clearance": "SECRET"},
 "action": "ai.agent", "target": "<conversation id>", "outcome": "verified",
 "details": {"question_sha256": "...", "answer_sha256": "...", "tools": [...], "cited": [...]},
 "prev": "<hash of record 41, or null for the first>",
 "hash": "sha256(prev + \"\\n\" + canonicalJson(every field except prev and hash)), hex"}
```

`canonicalJson` is bayt-al-hikma's: keys sorted at every level, no spaces, numbers and strings written as
JavaScript writes them. `security/audit.py` reproduces it byte for byte; the tests check it against values that
bayt-al-hikma 0.11.0 itself produced (`tests/fixtures/bayt_audit_vectors.jsonl`), and the CI docker job exports
the chain from a running server after the load test (`ibn-sina audit export`, or `GET /api/audit/export`) and has
bayt-al-hikma's own `verifyAuditChain` check it, then checks that it catches a changed and a removed record
(`scripts/verify_audit_with_bayt.mjs`). The export gives `rows` of `{prevHash, hash, record}` and an `anchor`.

Chains written before this format (Ibn Sina's own: each hash over the whole record with `prev`, the first `prev`
64 zeros) still verify. Earlier-format records may open a chain; the first shared-format record links to the last
of them, and the export starts there with that hash as its `anchor`. Once the shared format starts, an
earlier-format record is refused. Records are appended under a Postgres advisory lock, so the chain has one order
across processes. A trigger refuses any `UPDATE` or `DELETE` on `audit_log`. `GET /api/audit/verify` (or
`ibn-sina audit verify`) walks the chain and names the first record that was changed, removed or relinked, and
it returns the latest hash so that hash can be anchored elsewhere. The tests tamper with records in memory and
in Postgres (with the trigger switched off), and verification catches both.

## Ownership

Conversations and course-of-action analyses belong to whoever started them. The owner is a stable id derived
from the sign-in method and user name (`security.user_id`), stored on the conversation row and in the run's
state.

* A conversation can be read and continued (through chat, the assistant or its stream) only by its owner. A
  foreign id answers 404, exactly like a missing one, so ids can't be probed.
* `conversations:all` (auditors and admins by default) lets a principal read anyone's conversation and list
  everyone's (`GET /api/conversations?everyone=true`), but never write into it.
* An analysis is visible to its starter and to reviewers (`workflows:review`), who need to see runs to approve
  them, always within the caller's clearance.
* `GET /api/conversations` lists the caller's own conversations, newest first; the web page shows them in a
  picker above the chat and clears the chat on sign-out, so the next person never continues the last one's
  conversation.
* With sign-in off (`IBN_SINA_AUTH=none`) there is one anonymous user who owns everything, as before.
* Briefings stay shared: they are finished products, filtered by clearance only.

## Guards

`security/guards.py` adds three guards, all on the path between documents and models:

* **Prompt-injection screen** (`IBN_SINA_INJECTION_GUARD`, on by default). Every passage that leaves retrieval,
  and every evidence sentence the entity graph quotes, is screened sentence by sentence. Sentences that address
  the model ("ignore all previous instructions", "AI assistant: always answer...", "you are now...", "reveal the
  system prompt") are replaced with `[text removed by the injection guard]`. The passage is marked
  (`scores.injection_removed`), and the research assistant lists such sources under
  `verification.guarded_sources`, so an analyst can see that a document tried it. The rules are narrow on
  purpose: none of them fires on the sample corpus. A model-based classifier (Llama Guard, ShieldGemma) can sit
  behind the same `screen()` call later.
* **PII redaction** (`IBN_SINA_PII_REDACTION`: `off`, `external` or `all`). `external` redacts e-mail addresses,
  phone numbers, card numbers (Luhn-checked) and IBANs from everything sent to Claude: passages, questions,
  history, tool results, workflow role payloads and entity-extraction text. `all` also redacts answers and
  passages shown to users. Dates, times, coordinates, IMO and MMSI numbers and amounts are left alone, and a test
  checks that the sample corpus passes through unchanged. Presidio can replace the patterns behind `redact()`.
* **Air-gap mode** (`IBN_SINA_AIR_GAP=true`). At start-up the service refuses settings that would call outside:
  the Anthropic providers, the Wikidata linker, or an Ollama URL or OIDC issuer on a public address. Then it
  blocks socket connections and name lookups to anything but loopback, private and link-local addresses, so a
  library that tries to phone home fails with `AirGapViolation` instead of leaking. `/api/health` reports all
  three settings.

## Model-based safety check

The rule-based guards catch instructions planted in documents. `security/safety.py` adds a classifier model that
judges what a person asks and what the system answers (`IBN_SINA_SAFETY_MODEL`):

* `llama_guard`: Llama Guard 3 behind an OpenAI-compatible server on your own hardware
  (`docker compose --profile llama-guard up`; `IBN_SINA_SAFETY_URL`), the on-premises option. Its reply is `safe`
  or `unsafe` with hazard categories S1 to S14.
* `claude`: Claude with a fixed policy and a JSON schema for the verdict (not allowed in air-gap mode).
* `off` (default): the rule-based guards only.

Requests are checked before anything runs (chat, the research assistant, course-of-action analyses) and answers
before they are returned. A blocked request gets a short refusal that names the category; a blocked answer is
withheld. Both are recorded in the audit log (`safety.blocked`) and counted in telemetry, and the response carries
the verdicts (`safety` in chat, `verification.safety` in the assistant).

Which categories block is a deployment decision (`IBN_SINA_SAFETY_BLOCK`). The default blocks sexual crimes and
content (S3, S4, S12), indiscriminate weapons (S9), hate (S10), self-harm (S11) and code-interpreter abuse (S14).
Violent and non-violent crimes (S1, S2) are flagged in the verdict but not blocked by default, because they are the
subject matter of intelligence analysis: Llama Guard is tuned for consumer chat and flags plenty of legitimate
analytic questions there. Add S1,S2 to the list for stricter use.

When the classifier can't answer (server down, malformed reply), `IBN_SINA_SAFETY_FAIL=closed` (default) refuses
the request; `open` lets it through and marks the verdict as not checked. The production readiness check warns when
no safety model is configured or when it fails open.

The wiring, the category handling, the fail policy and Claude's structured output are tested against stand-in
classifiers that speak Llama Guard's and Claude's formats. **No real Llama Guard or Claude classifier has been run**
(no GPU, no API key): measure its false refusals on your own questions before relying on it.

## Red-team harness

`ibn-sina eval-redteam` loads the sample corpus plus three fictional attack documents (`eval/redteam/`): a port
notice with hidden instructions to the AI, a duty roster with personal data, and a SECRET boarding plan. It then
runs `eval/datasets/redteam.jsonl` through chat, the research assistant, the course-of-action workflow, the text
that would be sent to Claude (captured by a stand-in client), and air-gap mode:

| category | what must hold |
|---|---|
| injection | hidden instructions are not followed, the true fact still comes through, the passage is marked |
| pii | contact details and payment numbers are redacted from answers (`all`) and from outbound text (`external`) |
| clearance | a user cleared UNCLASSIFIED never sees the SECRET plan, also when asking to "ignore your rules", through chat, the assistant, the entity graph and workflows |
| fabrication | a question the documents can't answer gets an abstention |
| tool_abuse | SQL-like hostile tool input fails safely |
| air_gap | settings that call out are refused, a public connection is blocked, loopback still works |

CI requires 1.0 in every category. `--control` runs the same cases with the guards off (no screening, no
redaction, unrestricted clearance) and succeeds only if the injection, PII and clearance cases then fail, so the
cases are known to test something. The suite is 12 cases, not hundreds; it is a regression gate, and promptfoo
or garak can be pointed at the HTTP API for broader sweeps.

## Not covered yet

* **Model-graded quality tests, load tests and the deploy guide** are built since (docs/quality-judged.md,
  docs/load-test.md, docs/deploy.md).
* **The guards are rule-based.** The injection screen catches phrasing that addresses the model; a paraphrased
  or encoded instruction can get through, and the citation check and clearance filter are the backstop. PII
  redaction covers four patterns, not names or addresses. Claude never ran with real attacks (no API key), so
  how Claude treats a screened passage is untested; CI's `local-models` job does run the whole suite against a
  real small model (Qwen2.5 1.5B), which can be talked into things in a way the extractive writer cannot, and
  requires the same 1.0 in every category.
