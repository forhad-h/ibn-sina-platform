# Deploying Ibn Sina

This guide takes Ibn Sina from `docker compose up` on a laptop to a deployment an organisation can run. It
assumes one host; the same pieces scale out as described under *More than one API process*.

## What runs

| piece | purpose | notes |
|---|---|---|
| `api` | FastAPI service: web page, chat, research assistant, briefings, analyses, entity graph | stateless apart from `/data` (briefing files) |
| `db` | Postgres 16 with pgvector | every piece of state: documents, embeddings, conversations, graph, tracks, audit log, revocations |
| identity provider | Keycloak (or any OpenID Connect provider) | yours; `deploy/keycloak/ibn-sina-realm.json` is a starting point |
| model | Claude (Anthropic API) or a model on your own GPUs through vLLM | optional; without one, answers are extractive |
| proxy | TLS in front of the API | `deploy/Caddyfile` |
| OpenTelemetry Collector | receives traces and metrics | optional; bayt-al-hikma's shared stack (Collector + OpenObserve, `deploy/compose.observability.yml`), see docs/observability.md |

## Production checklist

Set `IBN_SINA_ENVIRONMENT=production`. The API then refuses to start while any of these still holds, and
`ibn-sina check-config` prints the list (errors and warnings) for any environment:

* **Sign-in**: `IBN_SINA_AUTH=oidc` (people) or `token` (services only). Never `none`.
* **Database**: `IBN_SINA_STORE=postgres` with its own password, not the one in `docker-compose.yml`.
* **Briefing signatures**: `IBN_SINA_BRIEFING_SIGNING_KEY` pointing at your organisation's PKCS#12 certificate,
  so recipients can verify briefings came from you (the development key is self-signed). Export it with its CA
  chain (`openssl pkcs12 -export -inkey key.pem -in cert.pem -certfile chain.pem`): then a renewed certificate
  from the same CA keeps older briefings verifying. After moving to a different CA, add the old root to a PEM
  file named by `IBN_SINA_BRIEFING_TRUST_ROOTS`. `check-config` warns 30 days before the certificate expires. Set `IBN_SINA_BRIEFING_TIMESTAMP_URL` to an
  RFC 3161 time-stamping authority (and add its root to the trust roots) so signatures carry a trusted time and
  older briefings keep verifying after the certificate expires; `check-config` warns when none is set.
* **Identity provider**: not `localhost`; https, so logins and tokens travel encrypted.
* **Prompt-injection screen** left on.
* Warnings (start anyway): static API tokens for people, Claude without PII redaction, no model configured, no
  telemetry.

## One host with docker compose

```
cp deploy/prod.env.example deploy/prod.env     # fill in; never commit it
docker compose -f docker-compose.yml -f deploy/compose.prod.yml --env-file deploy/prod.env run --rm api ibn-sina check-config
docker compose -f docker-compose.yml -f deploy/compose.prod.yml --env-file deploy/prod.env up -d
```

`deploy/compose.prod.yml` on top of the base file:

* sets the production environment, OIDC sign-in and the scheduler;
* hands the signing certificate to the API as a Docker secret (`/run/secrets/briefing_signing_key`);
* publishes no database or API port: only Caddy on 443 (and 80, which redirects), with HSTS and other security
  headers, and no buffering for the streamed answers;
* runs the API container read-only (with `/data`, `/models` and a `/tmp` tmpfs writable) under a memory limit,
  restarting it if it stops.

Caddy gets a certificate for `IBN_SINA_HOSTNAME` automatically. On an internal network, mount your certificate
and add `tls /certs/cert.pem /certs/key.pem` to the site block. CI starts this overlay on every change and checks
the health endpoint, that sign-in is required, that the database and API ports are closed and that HSTS is set.

### Keycloak

Import `deploy/keycloak/ibn-sina-realm.json` into your Keycloak (or create the same pieces in an existing realm):
the public client `ibn-sina-web` with PKCE and an audience mapper for `ibn-sina-api`, the six roles and the
`clearance-<level>` roles. Then:

1. delete the three development users and assign roles to real people (or map them from your directory);
2. set the client's redirect URI and post-logout redirect URI to `https://<your hostname>/*`;
3. set `IBN_SINA_OIDC_ISSUER` to the realm URL exactly as it appears in tokens (`iss`).

See docs/sign-in.md for how sign-in, clearance and token revocation work.

### Models

* **Claude**: `IBN_SINA_LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`. Set `IBN_SINA_PII_REDACTION=external`
  to strip e-mail addresses, phone numbers, card numbers and IBANs from text sent to the API.
* **Your own GPUs**: `IBN_SINA_LLM_PROVIDER=vllm` and the vLLM profile; see docs/local-models.md for sizing.
* Run the evaluation suites against the model you choose before going live
  (`ibn-sina eval`, `eval-agent`, `eval-workflows`, `eval-briefings`, `eval-redteam`).

### Air-gapped networks

1. On a connected machine, build or pull the images (`ibn-sina-api`, `pgvector/pgvector:pg16`, `caddy:2`,
   `quay.io/keycloak/keycloak:26.0`, `vllm/vllm-openai` and your model weights) and `docker save` them.
2. Carry them across and `docker load` them; keep the model weights in `models/hf` with `HF_HUB_OFFLINE=1`.
3. Set `IBN_SINA_AIR_GAP=true`. The service then refuses any setting that would call outside (the Anthropic
   API, Wikidata, a public identity provider, model server or Collector) and blocks connections to public
   addresses at runtime. Use your own certificates in Caddy (no ACME).

### Checking the image you are about to run

Every image CI builds is scanned, its parts listed in a CycloneDX SBOM, and signed by digest with Sigstore's
keyless signing: a short-lived certificate minted for that workflow run through GitHub's OIDC, recorded in the
public Fulcio and Rekor, so there is no signing key to keep. Before you run an image, check that it is the one
this repository built:

```
cosign verify --certificate-identity-regexp '^https://github\.com/forhad-h/ibn-sina-platform/\.github/workflows/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com <registry>/ibn-sina-api@sha256:<digest>
cosign verify-attestation --type cyclonedx --certificate-identity-regexp \
  '^https://github\.com/forhad-h/ibn-sina-platform/\.github/workflows/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com <registry>/ibn-sina-api@sha256:<digest>
```

On Kubernetes, `deploy/helm/image-policy` makes the cluster do this check itself at admission
(docs/kubernetes.md). Verify the digest, never a tag: a tag can be moved to another image. `scripts/image_scan.sh` runs the same scan
locally (it needs Docker), and fails on any HIGH or CRITICAL vulnerability a fixed package exists for. An
air-gapped site should verify on the connected machine, before `docker save`, because Fulcio and Rekor are
public services.

## Operating it

* **Health**: `GET /api/health` (no sign-in) reports the version, environment, store, model, sign-in mode,
  guards and telemetry exporter. The container's health check uses it.
* **Logs**: the API logs to stdout; refused production settings and failed workflows are logged there.
* **Traces and metrics**: set `OTEL_EXPORTER_OTLP_ENDPOINT` to your Collector (docs/observability.md).
* **Audit**: `GET /api/audit/verify` (or `ibn-sina audit verify`) checks the hash chain; anchor the returned
  latest hash somewhere outside the database, for example in a daily ticket, so a rewritten database can be
  noticed.
* **Revoking access**: `POST /api/auth/revocations` with `{"user": "<name>"}` for someone who left or lost a
  device; disable them in Keycloak too.

### Backups

All state is in Postgres, plus briefing files in the `briefings` volume (`/data`). Back both up:

```
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB" > ibn-sina-$(date +%F).dump
docker run --rm -v <project>_briefings:/data -v "$PWD":/out alpine tar czf /out/briefings-$(date +%F).tgz -C /data .
```

Restore with `pg_restore --clean -d <db>` and by unpacking the archive into the volume. The audit log's
append-only trigger is part of the schema, so a restore keeps it.

### Upgrades

The schema is created and extended at start-up (`CREATE ... IF NOT EXISTS`), and the API refuses to start if the
embedding model changed since documents were indexed (run `ibn-sina reindex` then). To upgrade: back up, pull
or build the new image, `docker compose ... up -d`, and check `/api/health`.

## More than one API process

Several API containers can share one database behind a load balancer:

* the briefing scheduler may run in all of them: the store hands each due occurrence to one process;
* `WEB_CONCURRENCY` sets the worker processes per container (two in the compose file), and each keeps
  `IBN_SINA_DB_POOL_SIZE` database connections (20 by default): keep the total under Postgres' `max_connections`;
* the audit log takes a Postgres advisory lock for each record, so the chain stays in one order;
* a token revocation reaches the other processes within five seconds (their cache);
* streamed answers and analyses keep their connection to the process that started them, so the load balancer
  must not buffer responses; analyses survive in the database, but one interrupted by a restart stays
  "running" and has to be started again.

## Backups

Everything except the signing key lives in Postgres; back it up with `pg_dump` from cron (the commands are in
docs/backup.md, with the restore steps and the audit-chain check afterwards). The Helm chart has a nightly backup
job.

## Not covered yet

* A measured load test at 1,000 concurrent conversations on production-sized hardware: docs/load-test.md has the
  tool, results up to 1,000 on a 4-core sandbox, and a sizing estimate.
* Nothing for Kubernetes beyond what docs/kubernetes.md covers (kustomize overlays and a Helm chart, checked on
  kind in CI); the compose overlay stays the single-host reference.
