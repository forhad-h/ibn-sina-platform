# Phase 2: the research assistant (tool use over documents, the entity graph and position feeds)

Phase 2 answers questions that a single document search can't: "Which vessels went dark on 1 March 2026?",
"When did the Kestrel Dawn go dark?", "Who owns the Kestrel Dawn?", "How is Anton Brask connected to the
Kestrel Dawn?". The assistant picks tools, runs them, writes an answer in which every statement cites a
numbered source, and then checks that answer against what the tools returned before anyone sees it. The
steps stream to the UI as they happen.

The spec's tools query al-Idrisi's PostGIS store and Ibn Majid's TimescaleDB telemetry. Those stores aren't
reachable yet, so Phase 2 stands alone. Upstream platforms (or any AIS or ADS-B source) **push position
events** to Ibn Sina in the shared `position-event.v1` format from bayt-al-hikma. The track and dark-vessel
tools read those events. Fictional sample tracks in `samples/tracks/` match the sample corpus.

## Flow

```
question ──► runner (offline planner, or Claude tool use)
               │  emits: start, plan, tool_call, tool_result
               ▼
             Toolbox ── search_documents     (Phase 1 hybrid retrieval, graph retriever included)
               │      ── find_entities, entity_profile, entity_connection   (Phase 3 entity graph)
               │      ── track_positions, find_reporting_gaps           (position events v1)
               │      ── find_anomalies                                 (Phase 5 detectors)
               │   every result adds numbered sources: passages, entity facts, relation evidence,
               │   position reports, computed reporting gaps
               ▼
             answer with [n] ──► verify() ──► stored turn (tool calls + cited sources) ──► answer event
```

## Runners

* **Offline planner** (`planner-v1`, the default unless `IBN_SINA_LLM_PROVIDER=anthropic`). It reads the
  question's intent (fleet-wide dark vessels, one asset's track, a connection between two entities, one
  relation such as owner or flag, a profile, or a plain document question). It finds the entities named in the
  question with the entity graph's name index and calls one structured tool. It writes the answer from the
  tool's structured output with fixed sentence patterns. It falls back to `search_documents`, and then to the
  configured answer model, when the structured tool has nothing. It needs no model and gives the same answer
  every time. This runner is the one that CI evaluates.
* **Claude** (`ClaudeRunner`, `IBN_SINA_AGENT_RUNNER=anthropic`, or `auto` with the anthropic provider). This
  is a manual tool-use loop with the same tool definitions. Details:
  * `eager_input_streaming` on each tool;
  * tool inputs validated against their JSON Schemas before running (an invalid input goes back as an
    `INVALID_INPUT` error result, which the model can correct);
  * `output_config.effort`, plus the server-side fallback beta, so an overloaded model falls back rather
    than failing;
  * `refusal` and `max_tokens` stop reasons handled;
  * no forced `tool_choice`;
  * at most `IBN_SINA_AGENT_MAX_STEPS` model turns.

  Earlier turns go back as plain text with their `[n]` markers stripped, because those numbers belonged to
  earlier runs.

## Tools

| Tool | Reads | Sources it adds |
|---|---|---|
| `search_documents` | hybrid retrieval (vector + BM25 + graph retriever) | passages, with page numbers |
| `find_entities` | entity search by name, alias, acronym, IMO or MMSI | (none; ids for other tools) |
| `entity_profile` | the dossier | the sentence (or feed record) behind each fact and relation |
| `entity_connection` | shortest relation path | the evidence sentence for each hop |
| `track_positions` | one vessel's or aircraft's fixes, matched by MMSI, ICAO24, registration or the IMO in `asset_metadata` | last fix, earliest fix, each gap of an hour or more |
| `find_reporting_gaps` | every asset's fixes in a window and an optional bounding box | one computed gap per asset |
| `find_anomalies` | the Phase 5 detectors (see `docs/phase-5.md`) | one explained anomaly each |

Sources are numbered across the whole run and de-duplicated, so the same sentence keeps its number however
many tools return it.

A computed gap is its own source ("No position report for Kestrel Dawn for 5 hours 40 minutes, from 22:40 to
04:20 UTC"). That way the duration a sentence states can be checked against the source it cites.

**Dark relative to a live feed.** An asset counts as *still* silent only when the same feed has a later fix
from another asset, at least the threshold after the asset's last fix. The silence is measured up to that
fix, not up to "now". A feed that simply stops, or a window with no data at all, says nothing about who went
dark. In that case the assistant says the feed holds no reports for the window. It never lists every asset
as dark.

## Verification

`verify()` runs on every answer, from either runner:

* it removes `[n]` markers that name no source a tool returned, and records them as `invalid_citations`;
* it moves a marker that sits after a full stop back into the sentence it supports;
* it lists `uncited_sentences`: statements of four words or more without a citation (abstentions such as
  "no reports" and "couldn't find" are exempt);
* it lists `unsupported_values`: numbers, dates, times and identifiers in a cited sentence that appear in
  none of the sources that sentence cites;
* it lists the tools that failed or found nothing.

`verified` is true only with at least one valid citation and nothing flagged. The UI shows a warning
otherwise. The API returns the whole report, and the stored turn keeps the tool calls in `messages.tool_calls`.

## Interfaces

* `POST /api/agent` `{"question", "conversation_id"?}` returns `answer`, `sources` (numbered, with kind,
  title, text and chunk, document, entity or event ids), `cited`, `steps` (every tool call with inputs, sources
  and errors), `verification`, `model_id`, `latency_ms` and `conversation_id`.
* `POST /api/agent/stream`: the same as server-sent events (`start`, `plan`, `tool_call`, `tool_result`,
  `thinking_aloud`, `answer`, or `error`).
* `GET /api/agent/tools`: the tool definitions.
* `POST /api/positions`: a JSON array, `{"events": [...]}`, one event, or JSON Lines
  (`Content-Type: application/x-ndjson`), up to 50,000 per request. Each event is validated against
  `position-event.v1`. The answer counts accepted, duplicate (same `event_id`) and rejected events, with the
  errors for each.
* `GET /api/positions?entity=|external_id=&since=&until=&bbox=&limit=` and `GET /api/positions/stats`.
* CLI:
  * `ibn-sina agent "question" [--json]`;
  * `ibn-sina positions import --file samples/tracks`, `positions show "Kestrel Dawn"`, `positions stats`;
  * `ibn-sina eval-agent`.
* UI: tick **Research** beside the Ask button. Tool steps appear live. Citations open the source (document
  passage, entity fact, relation evidence or position report) in the right-hand panel.

Positions are stored in `position_events` (Postgres; a TimescaleDB hypertable later). The table has indexes on
the asset id and time, and on the IMO in the event's `asset_metadata`. Fleet-wide gaps are found in SQL with
`LAG()` over each asset's fixes, so only the gaps leave the database.

## Evaluation

`ibn-sina eval-agent` runs a question set against the sample corpus and sample tracks in a fresh in-memory
store. Metrics:

* tool accuracy (every expected tool was called);
* fact recall;
* source accuracy (the expected documents, or a position report, are among the cited sources);
* citation validity;
* verified rate;
* abstention accuracy (questions that can't be answered, and "negative" questions whose honest answer is
  that nothing matched).

| Set | Questions | Result |
|---|---|---|
| `eval/datasets/msma-agent.jsonl` (written alongside the planner) | 22 | 1.0 on every metric |
| `eval/datasets/msma-agent-rephrased.jsonl` (written afterwards, run once before any change) | 17 | untuned: tool accuracy 0.923, source accuracy 0.80, the rest 1.0; 1.0 after one generic fix |

The fix: when a question asks for a track ("the track for IMO 9372212"), an identifier names the asset; it
doesn't ask for the identifier. Fleet and anomaly questions were added to the rephrased set later (the anomaly ones passed on their first run). One exposed a gap
in the eval (a negative answer can't cite a source), now scored as a "negative" question.

CI gates both sets: the first at 0.95 and above (citation validity and abstention at 1.0), the rephrased set
at 0.9 (source accuracy 0.8). Both sets use one small fictional corpus, so they show that the parts work
together, not how well the planner reads real analysts' questions. The planner's patterns are English-only.

## Shared package

`spec/position-event.v1.schema.json` is copied from bayt-al-hikma `v0.1.0`, like the classification levels.
`scripts/check_shared_spec.py` checks every file in `spec/` against the pinned release in CI. Upstream
platforms that already emit position events v1 (the reuse guide names al-Idrisi's ingest and Ibn Majid's
tracking) can `POST` them unchanged.

## Deferred until upstream data or infrastructure exists

* **Live queries against al-Idrisi's PostGIS and Ibn Majid's TimescaleDB** (`query_postgis`,
  `query_timescale`). Today upstream pushes events to Ibn Sina. When those stores are reachable, the same tool
  names can read them directly. The reuse guide asks al-Idrisi's Plan 15 (natural-language query) and Ibn
  Sina to agree on one query API before either builds it. That agreement is still open.
* **LangGraph.** The loop is small enough to keep in plain Python. Multi-agent workflows are Phase 6.
* **Per-tenant memory in Redis, and auth.** Conversations are stored in Postgres per conversation. There are
  no tenants or users yet.
* **Neo4j as a live tool.** The entity tools read Postgres, which is the system of record. Neo4j is loaded from
  the Cypher export (Phase 3).

## Not tested here

* **The Claude runner against the real API.** There is no key in this environment. It is tested with a mocked
  client that checks the request shape (betas, fallbacks, effort, eager input streaming, no forced tool
  choice), tool results, invalid-input errors, refusals, the step limit and citation checks.
* **The research UI on real devices.** CI drives it in Chromium, Firefox and WebKit, Safari's engine
  (e2e/test_browser.py: streamed steps, a cited answer and the tool-call summary); Safari itself on macOS or iOS,
  and phones and tablets, have not been tried.
