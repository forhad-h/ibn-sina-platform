# Phase 4: automated briefing generation

Phase 4 turns a request such as *"Brief me on GNSS spoofing in the strait for the next 30 days"* into a
multi-section intelligence briefing built only from the indexed documents. Every statement in the
briefing cites the passage that supports it, the file carries classification banners and a watermark,
and the PDF is digitally signed so a changed copy can be detected. Briefings can be requested ad hoc
(UI, API, CLI) or on a schedule.

Like Phase 1, this works without the upstream data lake. The parts of the spec that need live data
(maps from al-Idrisi, charts of telemetry) have extension points and are listed in every briefing under
*Intelligence Gaps* until that data exists.

## Flow

```
request ─► parse ("for the next 30 days", "daily") ─► BriefingRequest(topic, template, horizon, documents, classification)
                                                             │
          for each template section: retrieve "{topic}" + the section's own queries (optionally only chosen documents)
                                                             │
          section writer (extractive | Claude | Ollama) ─► text with [n] markers per sentence
                                                             │
          claim check: split into sentences, drop any without a valid citation, score lexical support,
          renumber sources across the whole briefing, take the highest classification of the cited sources
                                                             │
          key dates from cited passages ─► figures ─► Jinja2 HTML ─► WeasyPrint PDF ─► pyHanko certification
                                                             │
          briefings table (content JSON, request, SHA-256, signature) + file under data/briefings/YYYY/MM/
```

## Components

| Concern | Implementation | Notes |
|---|---|---|
| Templates | `briefing/templates.py` | Templates are data: a list of `SectionSpec` (title, purpose, retrieval queries, cue words, bullets or prose, size). `standard` has Key Judgments, Situation, Background, Assessment and Recommendations; `daily` has Key Judgments, Situation and Watch Items. Adding a template is adding a value. |
| Request parsing | `templates.parse_request` | Pulls the topic, the horizon ("next 30 days", "2 weeks", "3 months") and the daily template out of a sentence. API fields override what the sentence implies. |
| Evidence | `briefing/generator.py` | Each section retrieves with the topic and its own queries, merged by best score. `document_ids` limits retrieval to chosen documents in both the vector and full-text halves (an exact scan in Postgres, so a filter never starves HNSW). The summary section (Key Judgments) draws on its own queries plus the top passages behind every other section. |
| Writers | `briefing/writers.py` | `extractive` (no model) scores sentences by topic coverage and section cues, refuses passages that share only one common word with the topic, and assigns each sentence to the section it fits best so sections don't repeat each other. `anthropic` sends passages as `document` blocks with citations enabled, streams, sets `effort`, and opts into server-side fallbacks; a cited span covering two sentences cites both. `ollama` prompts a local model to cite `[n]` after every sentence. Any other `LLM` works through an adapter. Model writers draft sections in parallel; the summary is written last, from the drafts. |
| Claim check | `briefing/claims.py` | The writer's text is split into sentence-level claims. A claim whose markers are missing or out of range is removed and counted (`removed_uncited`), so **nothing uncited reaches the briefing**. Each kept claim gets a support score (share of its content words found in the passages it cites); `weak_support` counts claims under 0.5 and is printed on the cover. A section left empty says "The documents provided do not cover this." and is listed under Intelligence Gaps. If every section is empty the request is refused (HTTP 422). |
| Sources | `generator._assemble` | Sources are numbered across the whole briefing, in reading order. Each source quotes the one or two sentences of its passage that the citing statements rely on, names the document, section and page, and links to `/api/chunks/{id}` on screen. |
| Classification | `briefing/classification.py` | Levels UNCLASS < CUI < CONFIDENTIAL < SECRET < TOP SECRET (aliases such as `U`, `TS` accepted). The briefing's marking is the highest of the requested minimum and every cited source; each paragraph gets a portion mark from the sources it cites. An unknown marking is shown verbatim and ranks above every known one, so it is never under-marked. Documents get their marking at upload (`classification` form field, or the UI selector). |
| Key dates | `briefing/dates.py` | Dated sentences (`1 April 2026`, `April 1, 2026`, `2026-04-01`) from the passages the briefing cites, each cited. Dates inside the horizon (or after the as-of date when there is none) are listed first and tagged. |
| Figures | `briefing/figures.py` | A `FigureProvider` registry; each template names the providers it wants. Built in: *evidence by source*, a pure-SVG bar chart of how many claims each document supports (no plotting library, renders the same in HTML and PDF). |
| Rendering | `briefing/render.py`, `briefing/layouts/` | One Jinja2 HTML layout serves screen and print. In print (CSS paged media through WeasyPrint): classification banners at the top and bottom of every page in the level's colour, `Page X of Y`, the briefing ID and as-of date in the footer, and a diagonal watermark (`UNCLASSIFIED · AI-GENERATED · id`). A Markdown layout gives a plain-text version. All document text is escaped. |
| Signing | `briefing/signing.py` | The PDF is *certified* with a PAdES signature (DocMDP: no changes allowed) by pyHanko. Configure an organisation certificate with `IBN_SINA_BRIEFING_SIGNING_KEY` (PKCS#12, with its CA chain) and `..._PASSWORD`; without one, a self-signed development key is created at `data/signing/dev-signer.p12` on first use. The chain is embedded in each signature. A briefing counts as this deployment's when its signer is the configured certificate, or chains to a CA in the bundle and names the same organisation (so briefings signed before a renewal keep verifying, and another customer of the same CA doesn't), or chains to a root in `IBN_SINA_BRIEFING_TRUST_ROOTS` (PEM; for example the previous CA after a change). An expired or not-yet-valid certificate refuses to sign, and `check-config` reports a bundle that doesn't open, has expired, or expires within 30 days. Tested with a generated root CA, issuing CA and signer (`tests/test_signing_chain.py`). |
| Trusted time | `briefing/signing.py`, `IBN_SINA_BRIEFING_TIMESTAMP_URL` | With an RFC 3161 time-stamping authority configured, each signature carries that authority's time, and verification then checks the signing certificate as it stood then, so briefings signed before it expired keep verifying after a renewal. The authority's own root goes in `IBN_SINA_BRIEFING_TRUST_ROOTS`; a time that does not check out is ignored. If the authority cannot be reached the briefing is still signed, without a trusted time, and a warning is logged. Without an authority, a signature is checked against the certificate's dates as of the check, and `check-config` warns. Tested over HTTP against `scripts/test_tsa.py` (`tests/test_signing_timestamp_http.py`), including a renewed install checking a briefing whose certificate has since expired. |
| Verification | `POST /api/briefings/verify` | Reports whether the uploaded bytes match a briefing this deployment produced (SHA-256 registry) and whether the signature is intact, valid, trusted by this deployment's certificate, and covers the whole file. Any edit, including bytes appended after signing, fails. |
| Storage | `briefings`, `briefing_schedules` tables; `briefing/artifacts.py` | The `briefings` table follows the spec's columns and adds the request, the structured content (so HTML and Markdown re-render without regenerating), the SHA-256, the signature record, the schedule and the latency. Files are stored by `LocalArtifactStore`; the three-method interface is what an S3/MinIO store would implement. |
| Schedules | `briefing/cron.py`, `briefing/scheduler.py` | Five-field UTC cron (`0 6 * * mon-fri`, `*/15 * * * *`, `@daily`, names, ranges, steps; day-of-month OR day-of-week as in cron). `claim_due_schedules` takes due rows with `FOR UPDATE SKIP LOCKED` and moves `next_run_at` on in the same transaction, so several API processes never run the same occurrence twice. Failures are recorded on the schedule (`last_error`) and do not stop the loop. The scheduler runs inside the API when `IBN_SINA_SCHEDULER_ENABLED=true` (on in docker compose) or alone with `ibn-sina scheduler`. This stands in for Temporal until that infrastructure exists. |

## Interfaces

| Interface | What it does |
|---|---|
| UI, *Briefings* tab | Request box with template, horizon, minimum classification and "only the ticked documents"; list with Open (HTML), Download (signed PDF), Markdown and Delete; schedules with Pause/Resume, Run now and Delete; a *Verify a briefing* panel. |
| `POST /api/briefings` | `{"request": "Brief me on X for the next 30 days"}` or `{"topic", "template", "horizon_days", "document_ids", "classification", "title", "as_of"}`. 201 with the structured briefing; 422 when the documents don't cover the topic or the request is invalid; 503 if PDF rendering is unavailable. |
| `GET /api/briefings`, `/{id}`, `/{id}/file`, `/{id}/html`, `/{id}/markdown`; `DELETE /{id}` | List, read, download the signed file (with `X-Content-SHA256`), view, delete. |
| `POST /api/briefings/verify` | Multipart `file`; see Verification. |
| `GET/POST /api/briefing-schedules`, `PATCH/DELETE /{id}`, `POST /{id}/run` | Schedules: create (`{"name", "cron", "briefing": {...}}`), pause or resume, delete, run now. |
| `GET /api/briefing-templates` | Templates, their sections and what they defer. |
| `ibn-sina verify-briefing file.pdf` | Check a signed briefing from the command line: prints the signature report and exits 1 if it is not this deployment's. |
| `ibn-sina brief "..." -o file.pdf` | Ad-hoc briefing from the command line (`.pdf` signed, `.html`, `.md`, or Markdown to stdout). |
| `ibn-sina scheduler [--once]` | Run due schedules. |
| `ibn-sina eval-briefings` | Score briefing generation (below). |

## Evaluation

`ibn-sina eval-briefings` indexes `samples/` into a fresh in-memory store, generates every briefing in
`eval/datasets/msma-briefings.jsonl` (seven covered topics, two the corpus doesn't cover) and reports:

- **source_precision**: share of cited sources that come from an expected document
- **fact_recall**: share of key facts (e.g. "142 GNSS spoofing incidents", "within 30 minutes") the briefing states
- **section_coverage**: share of template sections with at least one statement
- **citation_coverage**: share of statements with a citation (1.0 by construction; a regression guard)
- **mean_support**: mean lexical support of statements by their cited passages
- **briefing_accuracy**: share of covered topics whose briefing states every key fact
- **abstention_accuracy**: share of uncovered topics that were refused instead of answered

The offline baseline (hash embeddings, extractive writer) currently scores source precision 0.95, fact
recall 1.0, section coverage 0.80, citation coverage 1.0, mean support 1.0, briefing accuracy 1.0 and
abstention 1.0. CI fails below 0.85 / 0.85 / 0.7 / 1.0 / 0.9 / 0.7 / 1.0, and the compose smoke test
generates a briefing through the API, downloads the PDF and verifies its signature.

The extractive baseline only quotes; it cannot synthesise an assessment the documents don't state, so
Assessment and Recommendations are often gaps. With `IBN_SINA_LLM_PROVIDER=anthropic` the same pipeline
asks Claude to write each section from the cited passages, and the claim check still removes anything
uncited.

## Deferred until upstream data exists

| Spec item | Status | Extension point |
|---|---|---|
| Map embedding (deck.gl → static image) | Needs the al-Idrisi PostGIS data lake. Listed as a gap in every briefing. | Add a `FigureProvider` that queries PostGIS for the briefing's area and returns an SVG or PNG `Figure`; name it in the template's `figures`. |
| Charts of activity (telemetry, OSINT) | Needs the TimescaleDB telemetry. Listed as a gap. | Same: a `FigureProvider` reading telemetry for the topic's entities over the horizon. |
| Temporal workflows for schedules | The built-in scheduler covers cron and single-run guarantees. | Replace `BriefingScheduler` with a Temporal workflow calling `BriefingService.run_schedule`. |
| MinIO/S3 artifact storage | Local disk volume. | Implement `ArtifactStore.save/load/delete` against S3. |
| "12-page PDF" | Length follows the evidence; the sample corpus gives 2–3 pages. | Grows with documents, the `max_statements` per section, and the figure providers above. |

## Not tested here

- Claude and Ollama section writers are tested with mocked clients only (no API key or local model in CI).
- A public time-stamping authority: CI uses `scripts/test_tsa.py`, an authority that signs with a key made at
  start-up, so the request, the reply and the trusted time are real but nothing audits the clock. An air-gapped
  deployment may have no authority at all; without one, signatures carry no trusted time (below).
