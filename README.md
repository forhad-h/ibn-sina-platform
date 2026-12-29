<div align="center">

# Ibn Sina — AI-Augmented Intelligence Analysis & Decision Support

**LLM-native reasoning over the full intelligence data lake.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Status: Phases 1 to 6](https://img.shields.io/badge/Status-Phases%201%E2%80%936%20(RAG%2C%20research%20assistant%2C%20entity%20graph%2C%20briefings%2C%20anomalies%2C%20COA%20workflow)-blueviolet)](#repository-status)
[![CI](https://github.com/forhad-h/ibn-sina-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/forhad-h/ibn-sina-platform/actions/workflows/ci.yml)
[![Stack: Claude · LangGraph · Qdrant · Neo4j](https://img.shields.io/badge/Stack-Claude%20%C2%B7%20LangGraph%20%C2%B7%20Qdrant%20%C2%B7%20Neo4j-0078D4)](#-technology-stack)
[![Defense + Commercial](https://img.shields.io/badge/Domain-Defense%20%2B%20Commercial-success)](#-use-cases)

> *"An AI partner that turns the data lake from sister projects into actionable intelligence."*

**Part of a 5-project intelligence-platform portfolio.** See [idrisi-platform](https://github.com/forhad-h/idrisi-platform) (sense), [majid-platform](https://github.com/forhad-h/majid-platform) (track), [haytham-platform](https://github.com/forhad-h/haytham-platform) (test), and [nizam-platform](https://github.com/forhad-h/nizam-platform) (decide).

</div>

---

## Repository Status

**Phase 1 (document ingestion + RAG with citations), Phase 2 (a tool-using research assistant), Phase 3
(entity resolution and the entity graph), Phase 4 (automated briefings), a first slice of Phase 5 (anomaly
detection over position tracks) and Phase 6 (a multi-agent course-of-action workflow with an analyst review
step) are built and run locally, with sign-in, role permissions, clearance filtering and a hash-chained audit
log from Phase 7.** Upload PDF, Markdown, HTML or text files, ask questions in a chat UI, and get answers whose
`[n]` markers link to the exact passages (and PDF pages) that support them. Ask for a briefing ("Brief me
on X for the next 30 days", or on a schedule) and get a multi-section PDF in which every statement cites
its source, with classification banners, a watermark and a tamper-evident signature. Look up a ship, person,
organisation or place ("MV Kestrel Dawn", "IMO 9481738") and get one entity resolved across every document,
with its owner, master, flag, watchlist status, timeline and graph, each fact linked to the sentence that
states it. Ask "Which vessels went dark on 1 March 2026?" in research mode and the assistant searches
position reports, the entity graph and the documents, streams its steps, and checks every number in its
answer against the sources it cites. Anomaly detection flags dark periods, spoofed positions, ships going
dark together and meetings at sea, each explained and tied to the position reports behind it. Ask for a
course-of-action analysis and a Planner, Researcher, Analyst, Critic and Editor work it through, then wait for
an analyst to approve, edit or reject each option before a signed briefing is published. Learned anomaly
models, the rest of Phase 7, live queries against the sister platforms' stores, the maps
and telemetry charts in Phase 4, and the sanctions feeds in Phase 3 depend on the upstream data lake.
Upstream platforms can already push positions in the shared format.

| Path | What it is |
|---|---|
| `services/api/` | FastAPI service: ingestion, hybrid retrieval, answer generation, chat API, built-in chat UI, CLI |
| `samples/` | Ten fictional documents (a made-up maritime authority, an incident report, a watchlist, port records and a news story) used for the demo, tests and eval |
| `eval/datasets/` | Question and briefing sets with expected sources and key facts, including topics the corpus doesn't cover |
| `samples/tracks/` | Fictional AIS tracks (position events v1) that match the sample incident, for the research assistant |
| `docs/phase-1.md` | How the Q&A pipeline works and the design decisions behind it |
| `docs/phase-2.md` | The research assistant: runners, tools, position events, verification, evals and what is deferred |
| `docs/phase-7.md` | Sign-in (tokens or OIDC), role permissions, clearance filtering and the hash-chained audit log |
| `e2e/test_browser.py` | The web UI driven in Chromium, Firefox and WebKit (Playwright) in CI: upload, cited answers, research mode, briefing download and verification, dossiers, analyses |
| `e2e/test_accessibility.py` | Accessibility of every view with real content, light and dark, checked with axe-core (WCAG 2.1 A and AA) in Chromium, Firefox and WebKit in CI |
| `e2e/test_phone.py` | The web UI at phone size in CI (Chromium as a Pixel 7, WebKit as an iPhone 13, Firefox at 390 px): every view fits the screen, a tapped citation brings its source into view, dossiers open, axe-core clean including WCAG 2.2 tap targets |
| `e2e/test_signin.py` | Sign-in clicked through in Chromium and Firefox against a real Keycloak in CI: login form, roles and clearance on the page, sign-out revoking the token |
| `docs/backup.md` | Backups and restore: nightly pg_dump job in the Helm chart, restore steps, a restore drill in CI, and `scripts/backup-pull.sh` to copy dumps off the cluster with no storage account |
| `docs/kubernetes.md` | Kubernetes: kustomize overlays (dev, production, air-gapped GPU), replicas, probes, CI on kind |
| `docs/quality-judged.md` | Model-graded quality tests: judges, calibration against labelled answers, CI gates |
| `docs/phase-6.md` | The course-of-action workflow: roles, the Critic's checks, the review checkpoint, evals and what is deferred |
| `docs/phase-5.md` | Anomaly detectors, feedback, the backtest (with held-out tracks in `eval/holdout/tracks`) and what is deferred |
| `docs/phase-3.md` | How entities are extracted, resolved and linked; the dossier, graph retrieval, evals and what is deferred |
| `docs/phase-4.md` | How briefings are generated, checked, rendered, signed and scheduled; what is deferred |
| `eval/holdout/` | Documents the entity rules were not written against, for a more honest entity eval |
| `services/api/src/ibn_sina/spec/` | Contracts shared with the other platforms, copied from [bayt-al-hikma](https://github.com/forhad-h/bayt-al-hikma) at a pinned tag |
| `docker-compose.yml` | Postgres 16 with pgvector, the API, and an optional Ollama profile |

## Getting Started

You need Docker (for the full stack) or Python 3.11+ (for local development).

```bash
docker compose up --build -d        # Postgres + pgvector and the API
docker compose exec api ibn-sina ingest samples   # load the sample documents (or upload in the UI)
docker compose exec api ibn-sina positions import --file samples/tracks   # sample AIS tracks (or: make demo)
# then open http://localhost:8000 for the chat UI (API docs at /docs)
```

The defaults run fully offline: keyword-style hash embeddings plus BM25, and an **extractive** answerer
that quotes the best supporting sentences with citations (no model needed). To get better retrieval and
written answers, copy `.env.example` to `.env` and set:

| Setting | Options |
|---|---|
| `IBN_SINA_EMBEDDINGS_PROVIDER` | `hash` (default), `fastembed` (local `BAAI/bge-small-en-v1.5`, downloaded once), `ollama` |
| `IBN_SINA_LLM_PROVIDER` | `extractive` (default), `anthropic` (Claude, needs `ANTHROPIC_API_KEY`), `ollama` (local Llama etc.) |
| `IBN_SINA_RERANKER` | `none` (default) or `cross-encoder` (local, via fastembed) |

After changing the embedding provider on a database that already has documents, run
`docker compose exec api ibn-sina reindex`. For a local model, start Ollama with
`docker compose --profile ollama up -d` and pull a model (`docker compose exec ollama ollama pull llama3.2`).

**Local development without Docker:**

```bash
make install          # .venv with the API and dev tools
make dev              # API + UI on http://localhost:8000 with an in-memory store
make test             # unit + API tests (set IBN_SINA_TEST_DATABASE_URL to include Postgres tests)
make eval             # score retrieval, citations and answers on eval/datasets/msma-qa.jsonl
make eval-briefings   # score briefings on eval/datasets/msma-briefings.jsonl
make eval-entities    # score entity extraction, resolution and relations (and eval-entities-holdout)
make eval-agent       # score the research assistant on eval/datasets/msma-agent*.jsonl
make eval-anomalies   # backtest the anomaly detectors on labelled sample and held-out tracks
make eval-workflows   # score the course-of-action workflow on eval/datasets/msma-workflows.jsonl
```

**Research assistant:** tick *Research* beside the Ask button, or run
`docker compose exec api ibn-sina agent "When did the Kestrel Dawn go dark?"`. Without a model it uses an
offline planner; with `IBN_SINA_LLM_PROVIDER=anthropic` Claude chooses the tools. Positions come from
`POST /api/positions` (bayt-al-hikma position events v1). See [docs/phase-2.md](docs/phase-2.md).

**Anomalies:** `docker compose exec api ibn-sina anomalies` (or `GET /api/anomalies`) lists dark periods,
position jumps, coordinated dark periods and meetings at sea in the position data; analysts mark them with
`POST /api/anomalies/{id}/feedback`. See [docs/phase-5.md](docs/phase-5.md).

**Course-of-action analysis:** open the *Analysis* tab, or run
`docker compose exec api ibn-sina analyze "Analyse the Kestrel Dawn situation and recommend courses of action"`
and then `ibn-sina analyze --run <id> --approve COA-1`. See [docs/phase-6.md](docs/phase-6.md).

**Access control:** set `IBN_SINA_AUTH=token` (tokens made with `ibn-sina token --user ana --role analyst
--clearance SECRET`) or `IBN_SINA_AUTH=oidc` (Keycloak). Users then see only documents, entities and briefings
at or below their clearance, and `ibn-sina audit verify` checks the audit chain. See
[docs/phase-7.md](docs/phase-7.md).

**Entities:** open the *Entities* tab, or run `docker compose exec api ibn-sina entities show "Kestrel Dawn"`.
Entities are extracted when documents are uploaded (`ibn-sina entities rebuild` re-extracts everything, for
instance after `IBN_SINA_ENTITY_EXTRACTOR=anthropic`). `make graph-export` writes the graph as Cypher for Neo4j.
See [docs/phase-3.md](docs/phase-3.md).

**Briefings:** open the *Briefings* tab in the UI, or run
`docker compose exec api ibn-sina brief "Brief me on dark vessels in the strait" -o /tmp/b.pdf`
(`make brief Q="..."` copies it out). PDF rendering needs the Pango libraries (in the Docker image; on
Debian/Ubuntu `apt install libpango-1.0-0 libpangoft2-1.0-0`); without them briefings are stored as HTML.
Set `IBN_SINA_BRIEFING_SIGNING_KEY` to sign with your organisation's certificate instead of the
self-signed development key. See [docs/phase-4.md](docs/phase-4.md).

**API in brief:** `POST /api/documents` (multipart `files`), `GET /api/documents`,
`DELETE /api/documents/{id}`, `POST /api/chat` (`{"question", "conversation_id"?}`) returns the answer,
`grounded`, `citations` (chunk, document, page, snippet) and the retrieved `passages`;
`GET /api/chunks/{id}` opens a cited passage; `GET /api/conversations/{id}/messages` returns the history.
Briefings: `POST /api/briefings` (`{"request": "Brief me on X for the next 30 days"}` or explicit fields),
`GET /api/briefings[/{id}[/file|/html|/markdown]]`, `POST /api/briefings/verify` (multipart `file`),
and schedules under `/api/briefing-schedules`.
Entities: `GET /api/entities?q=` (name, alias or identifier), `GET /api/entities/{id}/dossier`,
`/api/entities/{id}/graph`, `/api/graph/path?from=&to=`, `/api/graph/export?format=cypher`,
`POST /api/entities/{id}/merge|split`, and upstream records under `/api/entity-feeds/{source}`.
Research assistant: `POST /api/agent` (`{"question", "conversation_id"?}`) returns the answer, numbered
`sources`, every tool call and a verification report; `POST /api/agent/stream` streams the same as
server-sent events. Positions: `POST /api/positions` (JSON or JSON Lines of position events v1),
`GET /api/positions?entity=|external_id=&since=&until=&bbox=`, `GET /api/positions/stats`.
Anomalies: `GET /api/anomalies?since=&until=&types=&bbox=&min_severity=&asset=`,
`POST /api/anomalies/{id}/feedback` (`{"verdict": "true" | "false", "note"}`).
Workflows: `POST /api/workflows` (`{"question"}`, runs in the background), `GET /api/workflows/{id}/stream`
(server-sent events), `GET /api/workflows/{id}`, `POST /api/workflows/{id}/review`
(`{"decisions": {"COA-1": "approve"}, "edits", "note", "reviewer", "action": "finalize" | "reject"}`).
Security: `GET /api/whoami`, `GET /api/audit?after=`, `GET /api/audit/verify`, `GET /api/audit/export` (bayt-al-hikma's audit format); with auth on, send
`Authorization: Bearer <token>`.

---

## Elevator Pitch

Ibn Sina is the **decision-support layer** on top of the al-Idrisi / Ibn Majid / Ibn al-Haytham / Nizam al-Mulk data lake. Natural-language queries across live OSINT, telemetry, cyber events, and operational state. Hybrid RAG (vector + BM25 + graph) with citations, multi-agent LangGraph workflows, automated PDF intelligence briefings, time-series anomaly prediction, and entity resolution across feeds. Pluggable LLM layer: Claude / GPT-4o in the cloud, Llama 3.3 70B on-premises for classified.

This is the niche of **Palantir AIP, Anduril Lattice, Scale AI Thunderforge, Booz Allen Modzy** — built as an open, evaluated, production platform.

**Dual-use**: Defense intelligence analysis (I&W, COA drafting, AAR generation, target package development) + commercial threat intel, supply-chain risk prediction, fraud detection, and competitive intelligence.

---

## 1. The Problem We're Solving

The sibling projects ([al-Idrisi](https://github.com/forhad-h/idrisi-platform), [Ibn Majid](https://github.com/forhad-h/majid-platform), [Ibn al-Haytham](https://github.com/forhad-h/haytham-platform), [Nizam al-Mulk](https://github.com/forhad-h/nizam-platform)) provide the **data substrate** — a real-time stream of OSINT feeds, telemetry, cyber events, and operational state. But there's still a critical gap:

**Humans cannot read 50,000 events per minute.**

Modern defense and intelligence analysts are drowning in data:
- A SOC analyst at a Fortune 500 sees **10,000+ alerts/day**; 95% are false positives
- An intel officer at a Combatant Command sees **thousands of OSINT reports/day**; they read maybe 20
- A supply chain risk manager monitors **millions of shipments**; they sample 0.01%
- An emergency dispatcher handles **hundreds of incidents/shift**; critical patterns are missed

Every modern defense AI initiative (Palantir AIP, Anduril Lattice, Scale AI Thunderforge, Lockheed Martin's Astris AI, Booz Allen Modzy) solves the same problem: **augment human cognition with AI that can read, correlate, summarize, and predict at machine speed**.

We build an **AI-augmented intelligence analysis platform** that:
- Accepts natural-language queries over the [al-Idrisi](https://github.com/forhad-h/idrisi-platform) / [Ibn Majid](https://github.com/forhad-h/majid-platform) / [Ibn al-Haytham](https://github.com/forhad-h/haytham-platform) / [Nizam al-Mulk](https://github.com/forhad-h/nizam-platform) data lake
- Generates **automated intelligence briefings** (PDF) from live data
- Performs **entity resolution** across multi-source feeds (link the same ship in AIS to a news article to a sanctions list)
- Predicts threats via **time-series anomaly detection** and **graph-based reasoning**
- Produces **after-action reports** from raw operational data
- Runs **on-premises** (Llama 3 / Mistral / Qwen) for classified environments OR **cloud LLMs** (Claude, GPT-4, Gemini) for unclassified

This is the **decision-support layer** that turns a data platform into a thinking partner.

---

## 2. Why This Project Wins

| Reason | Detail |
|---|---|
| **Most unique 2026 signal** | Almost no candidates have shipped an LLM-native intelligence layer. The 2024-2026 "AI for defense" hiring surge makes this resume gold. |
| **Closes the loop on the data lake** | Without AI, the upstream projects are dashboards. With Ibn Sina, they become a **system that reasons**. |
| **Maps to the hottest defense contract** | Palantir AIP, Anduril Lattice, Scale Thunderforge, Booz Allen Modzy are all in this exact niche. |
| **Maps to massive commercial market** | Palantir alone is $3B+ revenue. AI-for-X is the default narrative. |
| **Demonstrates mastery across the stack** | LLMs + RAG + vector search + time-series + graphs + real-time data + RBAC + audit. This is the hardest project technically. |
| **Real models you can run today** | Llama 3.3, Mistral, Qwen 2.5, plus GPT-4/Claude/Gemini APIs. Real embeddings, real eval benchmarks. |
| **Real benchmarks exist** | MMLU, TruthfulQA, RAGAS, plus defense-specific datasets (NotebookLlama, FlashRAG_dense). |

---

## 3. Defense Use Cases

- **Intelligence Analysis Automation**: AI co-analyst that reads SIGINT/HUMINT/OSINT and surfaces what matters
- **Course of Action (COA) Drafting**: AI generates COA options from a tactical situation; human picks
- **Threat Prediction**: Time-series ML predicts anomalous vessel/aircraft behavior before rules-based systems fire
- **After-Action Review (AAR) Generation**: AI summarizes an operation into a doctrinal AAR
- **Multi-INT Fusion**: Correlate SIGINT + GEOINT + HUMINT + OSINT + CYBINT into unified intelligence picture
- **Target Package Development**: AI assists targeteers in building strike packages
- **Indications & Warning (I&W)**: AI watches patterns, alerts commanders to emerging situations
- **Mission Planning**: AI generates route options, risk assessments, logistic plans
- **Foreign Language Document Triage**: AI translates + summarizes captured documents / intercepted comms
- **Cyber Threat Intel Synthesis**: AI reads threat reports (MITRE ATT&CK, CVE feeds, dark web) and produces defensive recommendations

**Standards Touchpoints**: DoD AI Ethical Principles (Responsible AI), NIST AI RMF, DoD 3000.09 (autonomous weapons review), JAIC/Army AI Integration Center patterns.

---

## 4. Commercial / Client Use Cases

- **Enterprise Threat Intelligence**: Same data layer as al-Idrisi, but with AI synthesis → Managed Security Service Providers (MSSPs)
- **Supply Chain Risk Prediction**: ML predicts which shipments will be delayed before they are → FedEx, Maersk, Walmart
- **Competitive Intelligence Automation**: AI reads news, SEC filings, patent databases, job postings → Strategy consultancies, PE firms
- **Fraud Detection at Scale**: Graph ML + LLM on transaction networks → Banks, payment processors
- **Insurance Risk Assessment**: Multi-source data + ML for underwriting → Munich Re, AIG
- **Newsroom Investigation**: Bellingcat-style AI co-investigator → Journalists, OSINT firms
- **Regulatory Compliance Monitoring**: AI watches regulatory changes, classifies impact → Law firms, compliance teams
- **Healthcare Surveillance**: Multi-source signals (claims, EHR, public health) for outbreak detection → CDC, WHO, hospital networks

### Rebrand-able Product Names
- **"Ibn Sina"** — Generic intelligence analysis
- **"SentryAI"** — Security operations
- **"Beacon"** — Supply chain foresight
- **"Cartographer"** — Competitive intelligence
- **"Sentinel LLM"** — Threat intel automation

### Pricing Models
- **Per-seat subscription**: $200-$2,000/month per analyst
- **Per-query API**: $0.10-$2.00 per intelligence question
- **Briefing generation**: $5-$50 per PDF briefing
- **Enterprise license**: $100K-$1M+ annual contract

---

## 5. Technology Stack

### LLM Layer (Multi-Model, Pluggable)
| Tech | Purpose |
|---|---|
| **Anthropic Claude 3.5/4** | Best-in-class reasoning, long context (200K tokens) |
| **OpenAI GPT-4o / o1** | Strong tool use, structured output |
| **Google Gemini 2.0** | Multimodal, real-time |
| **Meta Llama 3.3 70B / 405B** | Self-hosted, classified use |
| **Mistral Large 2** | Open-weight, EU data residency |
| **Qwen 2.5** | Strong multilingual, open-weight |
| **Ollama / vLLM / TGI** | Local model serving |
| **OpenRouter** | Unified API across providers |
| **LiteLLM** | Routing, fallbacks, cost tracking |

### Agent & Tool-Use Frameworks
| Tech | Purpose |
|---|---|
| **LangGraph** | Stateful multi-agent workflows |
| **CrewAI** | Role-based agent collaboration |
| **AutoGen (Microsoft)** | Multi-agent conversations |
| **Pydantic AI** | Type-safe agents with validation |
| **MCP (Model Context Protocol)** | Tool integration standard |
| **Semantic Kernel** | Microsoft .NET-friendly orchestration |

### Retrieval-Augmented Generation (RAG)
| Tech | Purpose |
|---|---|
| **Qdrant** | Vector database (Rust, fast) |
| **Weaviate** | Vector DB with built-in modules |
| **pgvector** | Postgres extension (reuse from al-Idrisi) |
| **Chroma** | Lightweight vector store |
| **LanceDB** | Embedded vector DB |
| **txtai** | All-in-one semantic search |
| **ColBERT / SPLADE** | Late-interaction retrieval |

### Document Processing
| Tech | Purpose |
|---|---|
| **Unstructured.io** | Extract text from PDFs, images, HTML |
| **Docling (IBM)** | Document parsing, table extraction |
| **Marker** | High-quality PDF → Markdown |
| **Tesseract / PaddleOCR** | OCR for scanned docs |
| **Whisper** | Audio transcription |
| **LayoutLMv3** | Document layout understanding |

### Knowledge Graph & Entity Resolution
| Tech | Purpose |
|---|---|
| **Neo4j** | Graph database (reuses Nizam al-Mulk) |
| **Memgraph** | In-memory graph, faster for real-time |
| **Apache AGE (Postgres)** | Graph as Postgres extension |
| **spaCy** | NER for entity extraction |
| **GLiNER** | Zero-shot NER |
| **Rebel / REBEL** | Relation extraction |
| **Wikidata / OpenAlex** | Entity linking reference data |

### Time-Series ML
| Tech | Purpose |
|---|---|
| **PyTorch** | Deep learning |
| **Hugging Face Transformers** | Pre-trained models |
| **Prophet / NeuralProphet** | Time-series forecasting |
| **Merlion (Salesforce)** | Anomaly detection for time series |
| **Grafana ML** | Time-series anomaly |
| **River** | Online/incremental ML |
| **Darts** | Time-series library |
| **Anomaly Transformer** | SOTA anomaly detection |

### Evaluation & Safety
| Tech | Purpose |
|---|---|
| **RAGAS** | RAG evaluation framework |
| **DeepEval** | LLM evaluation |
| **LangSmith** | LangChain tracing + eval |
| **Phoenix (Arize)** | Observability + eval |
| **TruLens** | RAG evaluation + tracing |
| **Guardrails AI** | Output validation, PII redaction |
| **NeMo Guardrails (NVIDIA)** | Safety rails |
| **promptfoo** | Prompt regression testing |

### Backend (Reuses upstream data lake)
| Tech | Purpose |
|---|---|
| **Python (FastAPI)** | Primary LLM orchestration service |
| **Node.js + Fastify** | API gateway, UI backend |
| **PostgreSQL + pgvector** | Vector storage, metadata |
| **Redis** | Caching, rate limiting, pub/sub |
| **Apache Kafka** | Event streaming from the upstream data lake |
| **MinIO / S3** | Document storage |
| **Temporal** | Long-running analysis workflows |

### Frontend
| Tech | Purpose |
|---|---|
| **Next.js 14 + TypeScript** | Web UI |
| **CopilotKit** | AI copilot UX components |
| **Assistant-UI** | Chat interfaces for AI |
| **Vercel AI SDK** | Streaming chat UIs |
| **react-pdf / pdfkit** | PDF briefing generation |
| **react-flow** | Visualize agent workflows |
| **shadcn/ui + Tailwind** | Components |

### MLOps & Observability
| Tech | Purpose |
|---|---|
| **MLflow** | Model lifecycle, experiment tracking |
| **Weights & Biases** | Experiment tracking, eval dashboards |
| **Langfuse** | LLM observability, prompt versioning |
| **Helicone** | LLM proxy + observability |
| **BentoML** | Model serving |
| **Ray** | Distributed compute |
| **vLLM** | High-throughput inference |
| **OpenLLMetry** | OpenTelemetry for LLMs |

### Security & Compliance (Defense-Grade)
| Tech | Purpose |
|---|---|
| **OPA (Open Policy Agent)** | Policy enforcement (reuse from Nizam al-Mulk) |
| **Cerbos** | RBAC for AI actions |
| **Microsoft Presidio** | PII detection + redaction |
| **Vault** | API key + model credential storage |
| **Llama Guard / ShieldGemma** | Input/output safety classification |
| **promptfoo** | Red-teaming + jailbreak testing |

---

## 6. Real Data Sources

This project is the **intelligence layer** over the upstream data lake. It consumes:
- All [al-Idrisi](https://github.com/forhad-h/idrisi-platform) OSINT feeds (OpenSky, AISStream, NASA FIRMS, USGS, GDELT)
- All [Ibn Majid](https://github.com/forhad-h/majid-platform) telemetry streams
- All [Ibn al-Haytham](https://github.com/forhad-h/haytham-platform) cyber events
- All [Nizam al-Mulk](https://github.com/forhad-h/nizam-platform) operational state

Plus its own **document and intelligence sources**:

### Tier 1 — Free Document / Report Sources (Plug in Day 1)

| Source | URL | What It Gives |
|---|---|---|
| **arXiv** | https://arxiv.org | 2.4M+ open-access research papers (sanity test for technical RAG) |
| **PubMed Central** | https://www.ncbi.nlm.nih.gov/pmc/ | Biomedical literature (healthcare/safety RAG) |
| **SEC EDGAR** | https://www.sec.gov/edgar | 10-K, 10-Q, 8-K filings (competitive intel + fraud detection) |
| **USPTO Patents** | https://www.uspto.gov/patents | Patent grants (competitive intel) |
| **CourtListener / RECAP** | https://www.courtlistener.com | Federal court documents (legal/compliance) |
| **US GAO Reports** | https://www.gao.gov | Government accountability reports |
| **CRS Reports** | https://www.congress.gov/CRS | Congressional Research Service reports |
| **GovInfo** | https://www.govinfo.gov | US government publications |
| **CISA Advisories** | https://www.cisa.gov/news-events/cybersecurity-advisories | Cyber threat reports |
| **MITRE ATT&CK** | https://attack.mitre.org | Adversary technique descriptions |
| **NVD / CVE** | https://nvd.nist.gov | Vulnerability descriptions |
| **Hugging Face Datasets** | https://huggingface.co/datasets | Pre-built RAG/QA datasets for eval |
| **Wikipedia dumps** | https://dumps.wikimedia.org | Universal entity / context corpus |
| **OpenWebText / RedPajama** | Public datasets | Pre-training-scale corpora |
| **Common Crawl** | https://commoncrawl.org | Web-scale corpus |

### Tier 2 — Free Real-Time Intelligence Feeds

| Source | URL | What It Gives |
|---|---|---|
| **GDELT** | https://www.gdeltproject.org | News events with entities, themes, tone (reuses from al-Idrisi) |
| **ACLED** | https://acleddata.com | Armed conflict events |
| **ReliefWeb** | https://reliefweb.int | Humanitarian reports |
| **WHO Disease Outbreak News** | https://www.who.int/emergencies/diseases | Health emergencies |
| **AlienVault OTX** | https://otx.alienvault.com | Open threat intel pulses |
| **AbuseIPDB** | https://www.abuseipdb.com | IP reputation |
| **URLhaus** | https://urlhaus.abuse.ch | Malicious URL feed |
| **ThreatFox** | https://threatfox.abuse.ch | IOC feed |
| **MalwareBazaar** | https://bazaar.abuse.ch | Malware sample metadata |
| **Have I Been Pwned** | https://haveibeenpwned.com | Breach data (free API) |
| **MISP Feed** | https://www.misp-project.org | Open threat intel sharing format |
| **RSS aggregator** (configurable) | https://github.com/RSS-Bridge/rss-bridge | Pull from any RSS source |

### Tier 3 — Pre-Built Evaluation Datasets (For Testing)

| Source | URL | What It Gives |
|---|---|---|
| **MMLU** | https://github.com/hendrycks/test | 14K multi-choice Q across 57 subjects (LLM eval) |
| **TruthfulQA** | https://github.com/sylinrl/truthfulqa | LLM truthfulness benchmark |
| **HotpotQA** | https://hotpotqa.github.io | Multi-hop QA benchmark |
| **Natural Questions** | https://ai.google.com/research/NaturalQuestions | Open-domain QA |
| **BEIR** | https://github.com/beir-cellar/beir | 18 retrieval benchmarks |
| **RAGAS WikiEval** | Built-in | RAG evaluation |
| **MTEB** | https://github.com/embeddings-benchmark/mteb | Massive text embedding benchmark |
| **NotebookLlama** | https://github.com/run-llama/llama_index | Open-source NotebookLM-style |
| **FlashRAG** | https://github.com/RUC-NLPIR/FlashRAG | RAG library + benchmarks |

### Tier 4 — Sample Documents for Demo (Drop in `samples/`)
- Real public PDF reports (CRS, GAO, RAND, CSIS)
- Public CISA advisories
- Public 10-K filings
- Public arXiv papers on a chosen topic (e.g., contested-strait geopolitics)
- Public Wikipedia articles for grounding

---

## 7. Architecture Overview

```
┌──────────────────────────────────────────────────────────┐
│ User Interfaces                                          │
│   - Conversational analyst chat (Claude/GPT-like)        │
│   - Auto-briefing dashboard (scheduled PDF reports)     │
│   - Knowledge graph explorer (Neo4j Bloom-like)         │
│   - Entity dossier pages (unified view of one entity)   │
│   - Threat prediction dashboards                       │
└────────────────────────┬─────────────────────────────────┘
                         │
┌────────────────────────▼─────────────────────────────────┐
│ AI Orchestration Layer                                   │
│   - LangGraph / CrewAI (multi-agent workflows)           │
│   - MCP tool server (PostGIS queries, geofence eval,    │
│      cyber event search, briefing gen, etc.)            │
│   - Conversation memory (per-user, per-tenant)          │
│   - Streaming responses (SSE / WebSocket)               │
└────────────────────────┬─────────────────────────────────┘
                         │
┌────────────────────────▼─────────────────────────────────┐
│ Retrieval & Reasoning Layer                              │
│   - Hybrid retrieval (vector + BM25 + graph)             │
│   - Re-ranking (Cohere Rerank, ColBERT, FlashRank)      │
│   - Query understanding (NL → structured query)         │
│   - Tool selection (which APIs to call)                  │
│   - Verification layer (cite your sources)               │
└────────────────────────┬─────────────────────────────────┘
                         │
┌────────────────────────▼─────────────────────────────────┐
│ Knowledge Layer                                          │
│   - Vector DB (Qdrant / pgvector)                        │
│   - Knowledge graph (Neo4j — from Nizam al-Mulk)                  │
│   - Document store (MinIO / S3)                          │
│   - Time-series ML models (anomaly, forecast)            │
│   - Entity registry (Wikidata-linked canonical IDs)     │
└────────────────────────┬─────────────────────────────────┘
                         │
┌────────────────────────▼─────────────────────────────────┐
│ Data Sources (from upstream projects)                    │
│   - OSINT streams (al-Idrisi)                                │
│   - Telemetry (Ibn Majid)                                   │
│   - Cyber events (Ibn al-Haytham)                               │
│   - Operational state (Nizam al-Mulk)                            │
│   - Document corpus (this project)                       │
└──────────────────────────────────────────────────────────┘
```

---

## 8. Database Schema (Key Tables)

```sql
-- Documents (the knowledge corpus)
CREATE TABLE documents (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  source TEXT NOT NULL,                  -- 'sec-edgar', 'cisa', 'arxiv', 'user-upload'
  external_id TEXT,
  title TEXT,
  url TEXT,
  mime_type TEXT,
  content_hash TEXT NOT NULL,
  body TEXT,                             -- extracted text
  metadata JSONB DEFAULT '{}',
  classification TEXT DEFAULT 'UNCLASS',
  ingested_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE(source, external_id)
);

-- Document chunks (for embedding + retrieval)
CREATE TABLE document_chunks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  document_id UUID REFERENCES documents(id) ON DELETE CASCADE,
  chunk_index INTEGER NOT NULL,
  content TEXT NOT NULL,
  token_count INTEGER,
  embedding VECTOR(1024),                -- nomic-embed-text / bge-large / OpenAI
  metadata JSONB DEFAULT '{}'
);
CREATE INDEX document_chunks_embedding_hnsw ON document_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX document_chunks_doc ON document_chunks (document_id, chunk_index);

-- Entities (resolved canonical entities)
CREATE TABLE entities (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  canonical_name TEXT NOT NULL,
  entity_type TEXT NOT NULL,             -- 'person', 'organization', 'vessel', 'aircraft', 'location', 'event'
  wikidata_id TEXT,                      -- Q-number if linked
  aliases TEXT[],
  metadata JSONB DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX entities_type_name ON entities (entity_type, canonical_name);
CREATE INDEX entities_wikidata ON entities (wikidata_id);

-- Entity mentions (raw occurrences)
CREATE TABLE entity_mentions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id UUID REFERENCES entities(id) ON DELETE CASCADE,
  document_id UUID REFERENCES documents(id) ON DELETE CASCADE,
  chunk_id UUID REFERENCES document_chunks(id) ON DELETE CASCADE,
  mention_text TEXT NOT NULL,
  start_offset INTEGER,
  end_offset INTEGER,
  confidence REAL,
  extraction_method TEXT                 -- 'spacy', 'gliner', 'llm', 'regex'
);
CREATE INDEX entity_mentions_entity ON entity_mentions (entity_id);
CREATE INDEX entity_mentions_doc ON entity_mentions (document_id);

-- Conversations (chat history)
CREATE TABLE conversations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL,
  title TEXT,
  classification TEXT DEFAULT 'UNCLASS',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE messages (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id UUID REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL,                    -- 'user', 'assistant', 'system', 'tool'
  content TEXT NOT NULL,
  tool_calls JSONB,
  citations JSONB,                       -- [{chunk_id, source, score}]
  classification TEXT,
  token_usage JSONB,                     -- {input, output, cost}
  latency_ms INTEGER,
  model_id TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);
SELECT create_hypertable('messages', 'created_at');
CREATE INDEX messages_conversation ON messages (conversation_id, created_at);

-- Generated briefings
CREATE TABLE briefings (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  title TEXT NOT NULL,
  classification TEXT NOT NULL,
  topic TEXT NOT NULL,
  format TEXT NOT NULL,                  -- 'pdf', 'markdown', 'html'
  file_path TEXT,                        -- MinIO/S3 key
  generated_by_model TEXT,
  sources JSONB,                         -- document IDs cited
  created_at TIMESTAMPTZ DEFAULT NOW(),
  generated_by UUID
);

-- Anomaly predictions (time-series ML outputs)
CREATE TABLE anomaly_predictions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type TEXT NOT NULL,             -- 'vessel', 'aircraft', 'network_flow'
  entity_id UUID,
  predicted_at TIMESTAMPTZ NOT NULL,
  target_window_start TIMESTAMPTZ NOT NULL,
  target_window_end TIMESTAMPTZ NOT NULL,
  anomaly_score REAL NOT NULL,           -- 0.0 to 1.0
  model_id TEXT NOT NULL,
  features JSONB,
  explanation TEXT,                      -- LLM-generated natural-language explanation
  acknowledged_at TIMESTAMPTZ,
  acknowledged_by UUID
);
SELECT create_hypertable('anomaly_predictions', 'predicted_at');
CREATE INDEX anomaly_predictions_window ON anomaly_predictions (target_window_start, target_window_end);
CREATE INDEX anomaly_predictions_score ON anomaly_predictions (anomaly_score DESC, predicted_at DESC);

-- Eval runs (track AI quality over time)
CREATE TABLE eval_runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  suite_name TEXT NOT NULL,              -- 'rag-qa-v1', 'anomaly-precision-v1'
  model_id TEXT NOT NULL,
  prompt_version TEXT,
  config JSONB,
  started_at TIMESTAMPTZ DEFAULT NOW(),
  finished_at TIMESTAMPTZ,
  total_examples INTEGER,
  metrics JSONB,                         -- {accuracy, faithfulness, context_precision, ...}
  results_url TEXT                       -- S3 path to detailed results
);

-- Tool call audit (AI actions — defense critical)
CREATE TABLE ai_tool_audit (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id UUID REFERENCES conversations(id),
  message_id UUID REFERENCES messages(id),
  user_id UUID NOT NULL,
  tool_name TEXT NOT NULL,               -- 'query_postgis', 'generate_briefing', 'export_data'
  arguments JSONB NOT NULL,
  result_summary TEXT,
  classification TEXT,
  approved BOOLEAN DEFAULT true,         -- false if policy denied
  denial_reason TEXT,
  prev_hash TEXT,
  hash TEXT NOT NULL,
  ts TIMESTAMPTZ DEFAULT NOW()
);
SELECT create_hypertable('ai_tool_audit', 'ts');
```

---

## 9. Implementation Roadmap (12-Week MVP, after the upstream data lake is operational)

### Phase 1 — Document Ingestion + RAG Foundation (Weeks 1-3)
**Goal**: Ask questions about a corpus of documents and get cited answers

- [x] Document ingestion pipeline (PDF via pypdf, Markdown, HTML, text; Unstructured.io/Docling for scanned and complex layouts still to come)
- [x] Chunking strategy (sentence-aware, page- and section-aware, with overlap)
- [x] Embedding generation (pluggable: local bge-small via fastembed, nomic-embed-text via Ollama, offline hash baseline)
- [x] Vector store (pgvector with HNSW)
- [x] Hybrid retrieval (vector + Postgres full-text, fused with reciprocal rank fusion)
- [x] Re-ranking (optional local cross-encoder)
- [x] Citation tracking (which chunks supported the answer, stored with each message; Claude's native citations API)
- [x] Conversational chat UI (built-in single-page UI with clickable citations; a Next.js/Assistant-UI front end comes later)
- [x] Eval harness (RAGAS-style metrics without a judge model: retrieval hit rate/MRR, citation precision, fact recall, answer accuracy, abstention; gated in CI)
- [x] Model-graded quality tests: a judge (Claude, or a local model on vLLM) grades answers claim by claim for faithfulness, citation support, relevance and correctness, calibrated against hand-labelled answers (docs/quality-judged.md; Claude runs in CI when a key is set)

**Deliverable**: Upload 50 PDFs → ask "What is the policy on X?" → get answer with clickable citations.

### Phase 2 — NL-to-Query + Upstream Integration (Weeks 4-6)
**Goal**: Natural language → structured queries on the data lake

- [x] Function-calling / tool-use with Claude (manual tool loop; an offline planner when no model is configured)
- [x] Tools: `search_documents` (RAG), entity graph tools (`find_entities`, `entity_profile`, `entity_connection`; Postgres is the graph's system of record), `track_positions` and `find_reporting_gaps` over pushed position events
- [ ] Tools: `query_postgis` (spatial) and `query_timescale` (telemetry) against the sister platforms' stores, once they are reachable and a shared query API is agreed
- [x] NL query understanding (intent classification + entity extraction, using the Phase 3 entity graph)
- [x] Multi-tool planning (plain Python loop; LangGraph deferred to Phase 6)
- [x] Streaming responses with tool-call visibility (server-sent events, live steps in the UI)
- [x] Query verification (citations checked against returned sources; every number checked against the cited source)
- [ ] Per-tenant conversation memory (conversations and tool calls persist in Postgres; tenants and Redis come with auth)

**Deliverable**: "Ships that went dark near a contested strait in the last 6 hours" → live query against the al-Idrisi data lake, answered in natural language.

### Phase 3 — Knowledge Graph + Entity Resolution (Weeks 5-7)
**Goal**: Link the same entity across documents, news, and OSINT feeds

- [x] Entity extraction (rule-based by default; GLiNER, spaCy or Claude as options)
- [x] Entity resolution (identifiers such as IMO/MMSI, normalised names, acronyms, surnames, fuzzy matching, analyst merge/split; optional Wikidata linking)
- [x] Graph population (Postgres as the system of record; re-runnable Cypher export loads Neo4j with Person, Organization, Vessel, Aircraft, Location, Event labels)
- [x] Relationship extraction (rule-based cues or Claude, every relation tied to the sentence that states it)
- [x] Entity dossier pages (unified view with cited facts, relations, timeline and documents)
- [x] Graph-based retrieval (entities named in a question bring in their passages; neighbourhoods and shortest paths)
- [x] Graph visualization (custom force-directed SVG in the built-in UI)
- [ ] Upstream feeds (AIS history, sanctions lists, news) through the feed plug-in, once the data lake exists

**Deliverable**: Type "MV Shandong" → see vessel, owner, recent news, sanctions status, AIS history, related events — all linked.

### Phase 4 — Automated Briefing Generation (Weeks 7-9)
**Goal**: AI generates a polished PDF intelligence briefing

- [x] Briefing template engine (Jinja2 + WeasyPrint; HTML, PDF and Markdown from one structured briefing)
- [x] Multi-section structure (Key Judgments, Situation, Background, Assessment, Recommendations; a daily template)
- [ ] Map embedding (deck.gl → static image via headless browser): needs the al-Idrisi data lake; figure-provider extension point in place
- [x] Chart embedding (SVG charts drawn from the briefing; charts of live telemetry wait for the data lake)
- [x] Source citation (every claim links back to document chunk; uncited sentences are removed before rendering)
- [x] Scheduled briefings (UTC cron with a built-in scheduler — "Daily contested-strait brief at 0600Z"; Temporal later)
- [x] Ad-hoc briefing ("Brief me on X for the next 30 days")
- [x] Classification header / footer (highest marking of the cited sources, portion marks per paragraph)
- [x] Watermarking + tamper-evident PDF signing (PAdES certification, verify endpoint)

**Deliverable**: One-click "Generate daily contested-strait brief" → 12-page PDF with maps, charts, citations.

### Phase 5 — Anomaly Detection + Prediction (Weeks 8-10)
**Goal**: ML flags threats before rules-based systems do

- [x] Rule-based detectors over position events: dark periods, impossible position jumps (spoofing), coordinated dark periods, meetings at sea
- [ ] Time-series feature pipeline (extract features from telemetry)
- [ ] Anomaly detection model (Anomaly Transformer, Merlion, or Isolation Forest), once real telemetry volumes exist
- [ ] Forecasting (Prophet / NeuralProphet for entity trajectories)
- [x] Plain-language explanations for every anomaly, built from its own numbers ("This vessel's behavior is anomalous because..."); the research assistant adds document context
- [x] Backtesting harness (labelled tracks with near misses; precision, recall, severity, evidence; gated in CI)
- [ ] Real-time prediction pipeline (Kafka consumer → model → alert)
- [x] Feedback capture (analysts mark anomalies true or false; stable ids keep verdicts attached); retraining waits for a learned model

**Deliverable**: "Vessel X likely to enter restricted waters in next 6h" with confidence score and explanation.

### Phase 6 — Multi-Agent Workflows (Weeks 9-11)
**Goal**: Coordinated team of AI agents tackles complex analysis

- [x] State machine for multi-step research (persisted run state and event log; LangGraph deferred until plans branch)
- [x] Agent roles: Planner, Researcher, Analyst, Critic, Editor, Brief Writer (rules by default, Claude when configured)
- [x] Plan-and-execute pattern (plan, research, reflect with follow-up questions, then assess)
- [x] Tool sharing and result passing (every role works from one numbered source list; the Critic checks every citation)
- [x] Human-in-the-loop checkpoints (approve, edit or reject each option before anything is published)
- [x] Streaming progress UI (the Analysis tab shows each role's steps live)

**Deliverable**: "Analyze this situation and recommend a COA" → 4 agents collaborate → analyst reviews, edits, finalizes.

### Phase 7 — Defense Polish + Production (Weeks 11-12)
**Goal**: Production-grade, defense-deployable

- [x] On-premises LLM support (vLLM serving Llama 3.3 70B, or any OpenAI-compatible server) for answers, the research assistant, workflow roles and briefings (docs/local-models.md; tested against a stand-in server, not a real model)
- [x] Air-gap mode (no external API calls: settings that call out are refused, connections to public addresses are blocked)
- [x] Llama Guard input-output filtering: requests and answers checked by Llama Guard 3 on your own server (or Claude), configurable blocked categories, fail closed by default, on top of the rule-based injection screen (docs/phase-7.md; tested with stand-in classifiers)
- [x] PII redaction on text sent to external models, and optionally on answers (pattern-based: e-mail, phone, card, IBAN; Presidio can replace it)
- [x] Hash-chained audit log for every AI action (append-only in Postgres, verifiable; format proposed for the shared package)
- [x] Policy enforcement (roles to permissions for every route and every assistant tool; OPA or Cerbos can replace the in-process table)
- [x] Authentication (API tokens, or OIDC bearer tokens with Keycloak realm roles) and clearance filtering of documents, entities, briefings and workflows
- [x] Ownership: conversations and analyses are private to their starter (auditors may read, reviewers see analyses)
- [x] Web sign-in with Keycloak (Authorization Code + PKCE), a development realm, and a CI job against a real Keycloak (docs/sign-in.md)
- [x] Token revocation: sign-out revokes the page's token; admins revoke one token or everything a user was issued (docs/sign-in.md)
- [x] Model-graded regression suite in CI (`ibn-sina eval-judged`, RAGAS-style faithfulness with a calibrated judge; docs/quality-judged.md)
- [x] Red-team harness in CI (prompt injection, clearance leaks and jailbreaks, PII, fabrication, tool abuse, air gap; a control run with the guards off proves the cases bite)
- [x] Observability: OpenTelemetry traces and metrics over OTLP to a Collector, on bayt-al-hikma's telemetry conventions, with GenAI token metrics and nothing classified in spans (docs/observability.md); checked in CI against the shared Collector and OpenObserve stack; logs over OTLP as message templates without their values; a saved OpenObserve dashboard imported and verified in CI with bayt-al-hikma's importer
- [x] Load test tool (`ibn-sina loadtest`) with a CI gate at 150 concurrent conversations; measured up to 1,000 on a 4-core sandbox, which saturates at about 500; fixes for blocking audit writes (docs/load-test.md)
- [x] Kubernetes: kustomize base with dev, production and air-gapped GPU overlays (vLLM, Llama Guard), several replicas sharing briefings and the signing key, deployed on kind and checked end to end in CI, plus a Helm chart (deploy/helm/ibn-sina) installed and checked the same way (docs/kubernetes.md), with nightly database backups, an encrypted copy pulled off the cluster with no storage account, and backup-and-restore drills in and outside the cluster in CI (docs/backup.md)
- [x] Documentation, ADRs, deploy guide: docs/deploy.md (production overlay with TLS, read-only API and secrets, started in CI), docs/adr/, and a production readiness check (`ibn-sina check-config`)

---

## 10. Portfolio Talking Points

- **End-to-end system design**: "LLM orchestration, RAG, knowledge graph, time-series ML, all on top of the upstream data lake"
- **Multi-model strategy**: "Pluggable LLM layer — Claude for cloud, Llama 3.3 70B for classified, GPT-4o for tool use. Automatic fallback, cost tracking, A/B testing"
- **Citations matter**: "Every claim links to source document chunk with confidence score. No hallucinated facts in briefings"
- **Real eval, not vibes**: "RAGAS suite runs in CI. Faithfulness, context precision, recall tracked over time. Regression caught last month"
- **Defense patterns**: "On-premises deployment, hash-chained audit of every AI action, OPA policy enforcement, PII redaction, input/output guardrails"
- **Hybrid retrieval**: "Vector + BM25 + graph + re-ranking. Vector alone is naive; this is how production RAG actually works"
- **Agentic workflows**: "Multi-agent coordination with human-in-the-loop checkpoints. The AI plans, the human approves"
- **Time-series ML**: "Anomaly detection model flags threats 6 hours before rules-based systems. Backtested at 0.82 precision"
- **Cost engineering**: "Token usage tracked per conversation. Caching of common queries. Sub-$0.50 average cost per briefing"
- **Red-teamed**: "Tested against 200+ jailbreak attempts. Guardrails catch prompt injection. Documented in red-team report"

---

## 11. Resume Bullet (Drop-In)

> **AI-Augmented Intelligence Analysis Platform ("Ibn Sina")**
> LLM-native decision-support platform over a 4-project data lake (OSINT, telemetry, cyber, operational). Built RAG with hybrid retrieval (vector + BM25 + graph) and re-ranking; multi-agent LangGraph workflows for complex research; automated PDF intelligence briefing generation with source citations; time-series anomaly detection model (precision 0.82 on backtest). Pluggable LLM layer (Claude / GPT-4o / Llama 3.3 70B for classified). RAGAS eval suite in CI; red-teamed with promptfoo. Dual-use: defense intelligence analysis (Palantir AIP pattern) + commercial threat intel / supply chain risk.

---

## 12. Differentiating Capabilities

The combination of skills demonstrated in this project is uncommon in production settings:

1. **LLM orchestration** (LangGraph, multi-agent, MCP) — high-demand 2024–2026 capability
2. **Production-grade RAG** (hybrid retrieval, re-ranking, citations, eval) — beyond typical demo quality
3. **Knowledge graphs + entity resolution** — typically academic, rarely productionized
4. **Time-series ML** — distinct paradigm from LLMs, valuable to demonstrate alongside them
5. **Real-time data integration** — from the upstream intelligence data lake
6. **Defense patterns** (audit, classification handling, air-gap, OPA policy enforcement) — rare combination
7. **Eval engineering** (RAGAS, regression testing, red-teaming) — separates demos from production systems

---

## 13. Open-Source Inspirations

- **LangChain / LangGraph** — https://github.com/langchain-ai/langgraph
- **LlamaIndex** — https://github.com/run-llama/llama_index
- **txtai** — https://github.com/neuml/txtai
- **Qdrant** — https://github.com/qdrant/qdrant
- **Memgraph** — https://github.com/memgraph/memgraph
- **Apache AGE** — https://github.com/apache/age
- **Haystack (deepset)** — https://github.com/deepset-ai/haystack
- **RAGAS** — https://github.com/explodinggradients/ragas
- **Phoenix (Arize)** — https://github.com/Arize-ai/phoenix
- **promptfoo** — https://github.com/promptfoo/promptfoo
- **NotebookLlama** — https://github.com/run-llama/notebookllama
- **Open Notebook** — https://github.com/lfnovo/open-notebook
- **Anything-LLM** — https://github.com/Mintplex-Labs/anything-llm
- **PrivateGPT** — https://github.com/zylon-ai/private-gpt
- **Quivr** — https://github.com/QuivrHQ/quivr
- **Verba (Weaviate)** — https://github.com/weaviate/verba

---

## 14. Implementation Considerations

- **Depends on the upstream data lake** — the four sibling projects provide storage, ingestion, RBAC, and audit log patterns
- **Highest technical complexity in the portfolio** — touches every layer
- **Most expensive to run** (LLM costs)
- **Hardest to evaluate correctly** (requires mature eval framework)
- **Most distinctive capability** — LLM-native reasoning over a live intelligence data lake

---

## 15. Realistic LLM Cost Estimates (For Planning)

| Use Case | Per-Call Cost | Daily Volume | Monthly Cost |
|---|---|---|---|
| Single Q&A (RAG) | $0.01-$0.05 | 1,000 | $300-$1,500 |
| Briefing generation | $0.50-$2.00 | 50 | $750-$3,000 |
| Anomaly explanation | $0.05-$0.20 | 500 | $750-$3,000 |
| Multi-agent research | $0.50-$5.00 | 100 | $1,500-$15,000 |
| **Total** | | | **$3K-$22K/mo** |

For classified/portable deployment, run Llama 3.3 70B on 2x A100 → ~$3/hour hosting → break-even at ~10K queries/day vs. cloud LLMs.

---

*Ibn Sina is the highest-complexity project in the portfolio. Implementation assumes al-Idrisi, Ibn Majid, Ibn al-Haytham, and Nizam al-Mulk are deployed, stable, and feeding operational state into the data lake.*
