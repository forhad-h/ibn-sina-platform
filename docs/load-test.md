# Load testing

`ibn-sina loadtest` plays many analysts at once against a running Ibn Sina. Each virtual analyst opens a
conversation with a question, asks one to three follow-ups in it (10% of them to the research assistant), lists
their conversations and reads one back, pausing about three seconds between steps as a person would while reading.
`--users` is the number of conversations in progress at the same time.

```
ibn-sina loadtest --url https://ibn-sina.example.org --token "$TOKEN" \
  --users 1000 --duration 120 --ramp 60 --think 3 --processes 4 \
  --output load.json --min-success 0.995 --max-p95-ms 2000
```

The report gives requests per second, the error rate and p50/p95/p99/max latency overall and per kind of request,
and the command fails when a threshold is not met. One load-generator process drives about 250 analysts before the
generator itself becomes the limit, so use `--processes` (and, for 1,000 analysts, a separate machine) to keep the
measurement about the service.

The test measures the platform: sign-in, retrieval, the entity graph, storage, the audit log and citations. Run it
against a deployment with your model configured to include model time; a model's own latency and rate limits
usually dominate then.

## Results

Measured on the development sandbox: one 4-core machine running the API (4 worker processes), Postgres and the load
generator together, extractive answers, the sample corpus.

| analysts at once | requests/s | p50 | p95 | p99 | errors |
|---|---|---|---|---|---|
| 100 | 50 | 14 ms | 28 ms | 55 ms | 0 |
| 250 | 83 | 39 ms | 192 ms | 271 ms | 0 |
| 500 | 142 | 110 ms | 2.4 s | 4.3 s | 0.04% |
| 1,000 | 128 | 2.8 s | 10.6 s | 15.9 s | 0.03% |

The machine saturates at about 140 requests a second, which is about 500 analysts at this pace. At 1,000 the work
queues: nothing fails, but answers wait seconds. 1,000 analysts need roughly 280 requests a second, so about twice
the CPU of this box for the API alone: for example 8 vCPUs for the API processes, Postgres on its own machine, and
the load generator elsewhere. That configuration has not been measured; run the command above on it before relying
on the estimate.

## What the load test found and fixed

Profiling the API workers under load (py-spy) showed three problems, now fixed:

* **Audit writes blocked the request loop.** The middleware wrote its audit record synchronously inside the async
  request handler, and so did the sign-in check (token revocations can hit the database). While one request waited
  for the database, every other request on that worker waited too. Both now run in the thread pool.
* **Every audit record took the chain lock on its own.** The hash chain needs one writer at a time across
  processes. Appends are now group-committed: records that arrive while one append holds the lock go in together,
  in one transaction, and each caller still returns only after its own record is committed.
* **Chat and assistant requests were audited twice** (the endpoint's `ai.chat` / `ai.agent` record plus a generic
  `api.request` record). The generic one is now skipped for those endpoints.

Also: the database pool is a setting (`IBN_SINA_DB_POOL_SIZE`, default 20 per process, up from 10), the compose
file runs two API processes (`WEB_CONCURRENCY`), and conversations have an index on owner and last update for the
conversation list.

What still limits throughput on this box is CPU, shared three ways, and the audit chain lock under heavy write load
(the cost of a tamper-evident log with one order).

## In CI

The docker job runs 150 analysts against the compose stack (two API processes, Postgres) for 45 seconds after the
ramp-up and fails if fewer than 99.5% of requests succeed or p95 latency exceeds 2.5 seconds. It catches
regressions that make the service fall over under concurrency; it is not a capacity measurement.
