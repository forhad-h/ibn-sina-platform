# Observability

Ibn Sina sends OpenTelemetry traces and metrics over OTLP/HTTP to a Collector, following the shared telemetry
conventions in bayt-al-hikma (`/telemetry`, 0.5.0). The TypeScript package can't be imported from Python, so
`ibn_sina/telemetry.py` is a port of its contract, kept in step field for field: the same settings, the same
resource attributes, OTLP/HTTP only, no automatic instrumentation.

## Settings

Only the standard OpenTelemetry variables:

| variable | effect |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | the Collector's OTLP/HTTP base URL, e.g. `http://otel-collector:4318`; setting it turns export on |
| `OTEL_TRACES_EXPORTER` | `otlp`, `console` (stdout) or `none` |
| `OTEL_SDK_DISABLED=true` | export nothing |
| `OTEL_SERVICE_NAME` | default `ibn-sina-api` |
| `OTEL_RESOURCE_ATTRIBUTES` | e.g. `deployment.environment.name=production` |
| `OTEL_METRIC_EXPORT_INTERVAL` | milliseconds, default 15000 |

With none of them set, nothing is exported and the instrumentation costs next to nothing. Every span and metric
carries `service.name`, `service.version`, `service.namespace=ibn-sina` and `deployment.environment.name` (and
the older `deployment.environment`), the same attributes the other four platforms report, so one Collector and
one set of dashboards serve all five. The shared Collector stack ships in bayt-al-hikma (`infra/observability/`,
0.11.0; first built in al-Idrisi Plan 07): the OpenTelemetry Collector forwarding to OpenObserve. Ibn Sina takes it
from the pinned release rather than copying it:

```sh
scripts/fetch_bayt.sh            # bayt-al-hikma 0.12.0 into vendor/ (BAYT_AL_HIKMA_VERSION to change)
OBS_PLATFORM=ibn-sina docker compose -f docker-compose.yml -f deploy/compose.observability.yml up -d
```

`deploy/compose.observability.yml` includes the shared compose file and points the API at its Collector;
OpenObserve's UI is on http://localhost:5080 (dev login `admin@platform.local` / `Platform-dev-2026!`, or set
`OPENOBSERVE_USER` / `OPENOBSERVE_PASSWORD`). Elsewhere, point `OTEL_EXPORTER_OTLP_ENDPOINT` at any Collector
(`http://<host>:4318`); Ibn Sina needs nothing else from it.

In air-gap mode the Collector must be on a private address; a public endpoint is refused at start-up.
`/api/health` shows the exporter in use.

## What is measured

Spans:

* `METHOD /route` for every request (server span), named by the route template, never the raw path;
* `rag.ask` with `rag.retrieve` and `chat <model>` (GenAI conventions: `gen_ai.system`, `gen_ai.request.model`,
  `gen_ai.usage.input_tokens`/`output_tokens`), with hit count, citation count and whether the answer was grounded;
* `agent.run` with one `execute_tool <name>` per tool call (outcome ok, empty or error; number of sources) and
  whether the answer passed verification;
* `workflow.run` with an event per step (plan, research, assess, ...);
* `briefing.generate` with the number of sections.

Metrics:

| name | kind | attributes |
|---|---|---|
| `http.server.request.duration` | histogram (s) | method, route, status |
| `gen_ai.client.token.usage` | histogram | system, model, operation, input/output |
| `ibn_sina.answers` | counter | surface (chat, agent), grounded |
| `ibn_sina.agent.tool_calls` | counter | tool, outcome |
| `ibn_sina.workflow.runs` | counter | outcome |
| `ibn_sina.briefings` | counter | scheduled |
| `ibn_sina.auth.denied` | counter | status (401, 403) |

## Logs

With an OTLP endpoint set, the API also sends its logs to the Collector (`OTEL_LOGS_EXPORTER=none` turns that
off and leaves traces and metrics on). They come from Ibn Sina's own loggers and uvicorn's error log at INFO and
above; libraries' loggers are left out because they log URLs and request details. Each record carries:

* the message template as written in the code (`"entity linking failed for %s: %s"`), never the values filled
  into it, which can be entity names, schedule names or ids;
* the severity, with OpenTelemetry's short names (`INFO`, `WARN`, `ERROR`, `FATAL`), the ones bayt-al-hikma's
  `OtlpLogStream` (0.19.0) sends for the Node services, so one OpenObserve query finds every platform's warnings and
  failures (Python's own `WARNING` and `CRITICAL` would be missed by it);
* the logger, the code location (`code.function.name`, `code.file.path`, `code.line.number`);
* `exception.type` when an exception was logged, never its message or traceback text;
* the trace and span it happened in, so OpenObserve links a log line to its request.

The full text stays in the process's own output (stdout), which stays inside the deployment. A test logs entity
names, ids and an exception with classified text and checks that none of it reaches the exporter; another fails if
any log call in the code formats its message itself (an f-string or `%` before the call), because that would put
values into the template.

## What is never in telemetry

Telemetry usually goes to a monitoring system with wider access than the data itself, so spans and metrics carry
no question text, answers, document content, entity names, conversation ids or user ids: only sizes, counts,
model and tool names, outcomes and timings. A test sends real questions about named vessels through chat and the
assistant and checks that none of their words, names or ids appear in any span attribute or event. The audit log
(docs/phase-7.md) is the record of who asked what.

## Checked against the shared stack

`scripts/telemetry_smoke.py` runs against a live Ibn Sina and the shared stack. It uploads the sample documents,
asks questions through chat and the research assistant, and then checks in OpenObserve that the spans arrived
(request, `rag.ask`, `rag.retrieve`, `agent.run`, `execute_tool ...`) with `service.namespace=ibn-sina`, that the
metrics arrived (`http_server_request_duration`, `ibn_sina_answers`, `ibn_sina_agent_tool_calls`), and that none
of the questions' words, entity names or conversation ids are stored in any span. It also checks that the API's
start-up log record arrived as its template ("Ibn Sina %s started: ...") and that no log record holds any of those
words. The CI job `telemetry` fetches
bayt-al-hikma's release, starts Ibn Sina in its container with `deploy/compose.observability.yml`, and runs the
check on every change; bump the version in `scripts/fetch_bayt.sh` to follow the shared stack. Until bayt-al-hikma
0.11.0 the job used al-Idrisi's copy of the same stack from a pinned commit.

## Dashboard

`infra/observability/dashboards/ibn-sina-overview.json` is a saved OpenObserve dashboard, "Ibn Sina overview",
built from the spans above so it needs no extra instrumentation:

| Panel | From |
|---|---|
| API requests per minute, API latency p95 | SERVER spans of `ibn-sina-api` |
| Answers per minute (chat, assistant) | `rag.ask` and `agent.run` spans |
| Answers without sources per minute | `rag.ask` with `ibn_sina.answer.grounded=false`, `agent.run` with `ibn_sina.answer.verified=false` |
| Model call latency p95 | the GenAI `chat <model>` spans |
| API errors and refusals per minute | SERVER spans with a 5xx or error status; 401, 403 and 429 |
| Research assistant tool calls | `execute_tool <tool>` spans, by tool |
| Slowest requests | the 20 slowest SERVER spans (route, duration, status: no request content) |
| Log records per minute | the API's log records by severity |
| Latest warnings and errors | the newest 50, with template, logger, code location, exception type and trace |

`scripts/import_dashboards.sh` imports it with bayt-al-hikma's importer (`infra/observability/dashboards.mjs`,
0.15.0, the same one al-Idrisi uses), replacing any dashboard with the same title; `--verify` also runs every
panel's query and fails if one errors or, for the panels that traffic always fills, returns nothing. The CI job
`telemetry` imports and verifies it after the smoke test, against the data the smoke test just sent. To change the
dashboard, edit it in OpenObserve, export it as JSON and replace the file.

## Alerts

`infra/observability/alerts/` holds Ibn Sina's alert rules, one OpenObserve alert per file:

| Alert | Fires when |
|---|---|
| `ibn-sina-api-server-errors` | 5 or more requests answered with a server error (5xx) in 5 minutes |
| `ibn-sina-api-slow` | p95 request time above 5 seconds over 10 minutes, with at least 20 requests (streamed answers left out) |
| `ibn-sina-citation-check-failures` | the research assistant's citation check failed 3 or more times in 15 minutes (honest "not in the documents" answers don't count) |
| `ibn-sina-sign-in-refusals` | 50 or more requests refused for sign-in or access (401, 403) in 5 minutes: broken sign-in or probing |
| `ibn-sina-error-logs` | any error log line in 5 minutes, one notification row per message template |

Each is silenced for 30 minutes after it fires. `scripts/import_alerts.sh` imports them with bayt-al-hikma's
importer (`infra/observability/alerts.mjs`, from Ibn Majid), replacing any alert with the same name, all notifying
one webhook (`OBS_ALERT_DESTINATION`, default `ibn-sina-alerts`). Set `OBS_ALERT_WEBHOOK_URL` to your paging or
chat webhook; by default notifications go to a development receiver on the host
(`scripts/import_alerts.sh listen` prints them). OpenObserve refuses webhooks to private addresses unless their host
is allowed (`OBS_ALERT_HOSTS` in the shared compose file). The CI job `telemetry` imports them after the smoke test,
runs each alert's query (`--verify`) and sends each once through OpenObserve to the receiver (`--fire`), so a bad
rule or a broken path from OpenObserve to the webhook fails the build. An alert renamed or removed here stays in
OpenObserve until it is deleted there.

## What is tested

The settings against the shared contract's cases, the spans and metrics for chat, the assistant, briefings and
refused requests with an in-memory exporter, and a real OTLP/HTTP export to a small receiver that decodes the
protobuf payloads. It has not been run against Grafana, Jaeger or Tempo; the shared stack uses OpenObserve.
