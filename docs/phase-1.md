# Phase 1: document ingestion and RAG with citations

Phase 1 answers questions about a document corpus and shows which passages support each answer. It
stands alone: it does not need the upstream data lake that later phases build on.

## Flow

```
upload ─► extract text ─► chunk ─► embed ─► Postgres (documents, document_chunks: pgvector + tsvector)
                                                     │
question ─► vector search (HNSW, cosine) ──┐         │
        └─► full-text search (ts_rank_cd) ─┴─► RRF fusion ─► optional cross-encoder re-rank ─► top k
                                                                                              │
                                    answer generator (extractive | Claude | Ollama) ◄──────────┘
                                                   │
                         [n] markers ─► citations (chunk, document, page, snippet) ─► messages table
```

## Components

| Concern | Implementation | Notes |
|---|---|---|
| Extraction | `ingest/extract.py` | PDF (pypdf, per page, line wraps joined), Markdown (title from `#`), HTML (scripts/styles dropped), plain text. Scanned PDFs are rejected with a clear message until OCR (Docling/Unstructured) is added. |
| Chunking | `ingest/chunker.py` | Sentence-aligned chunks of about 220 tokens with 40 tokens of overlap. A chunk never crosses a page or a paragraph boundary when it can avoid it, so every citation has one page and its section heading. |
| Embeddings | `embeddings/` | `fastembed` (local ONNX `BAAI/bge-small-en-v1.5`, 384 dims), `ollama` (`nomic-embed-text`), or `hash` (feature hashing of words and character trigrams; offline and deterministic, for tests and CI). The chunk's document title is embedded with it. |
| Storage | `store/postgres.py`, `store/schema.sql` | Tables follow the spec (`documents`, `document_chunks`, `conversations`, `messages`, `eval_runs`). The vector column is sized to the configured embedder; `schema_meta` records which embedder made the vectors, and the service refuses to start on a mismatch until `ibn-sina reindex` runs. A uniqueness key on `(source, sha256)` makes re-uploads idempotent. |
| Lexical search | Postgres full-text | A generated `tsvector` column with a GIN index; the question becomes an OR query of its terms so partial matches still rank, scored with `ts_rank_cd`. `MemoryStore` uses Okapi BM25 for tests. |
| Fusion | `retrieval/__init__.py` | Reciprocal rank fusion (k = 60) of 30 candidates from each retriever. Per-retriever ranks are kept on each passage for debugging. |
| Re-ranking | `retrieval/__init__.py` | Optional local cross-encoder (`Xenova/ms-marco-MiniLM-L-6-v2` via fastembed). |
| Generation | `llm/` | `extractive` picks the best-matching sentences and cites them, and abstains when nothing matches. `anthropic` sends each passage as a `document` block with citations enabled and maps Claude's `document_index` citations back to `[n]` markers; it streams, sets `effort`, and opts into server-side refusal fallbacks. `ollama` prompts a local model to cite `[n]`. |
| Citations | `rag/citations.py` | Markers that point outside the passage list are removed; the remaining ones become citation records saved with the assistant message. An answer with no valid citation is flagged `grounded: false` and the UI warns about it. |
| Conversation | `rag/pipeline.py` | The last six turns are sent as history; retrieval uses the current question. |

## Evaluation

`ibn-sina eval` indexes `samples/` into a fresh in-memory store, asks every question in
`eval/datasets/msma-qa.jsonl`, and reports:

- **retrieval_hit_rate** and **retrieval_mrr**: did an expected document appear in the top k, and how high
- **citation_precision**: share of citations pointing at an expected document
- **fact_recall** and **answer_accuracy**: key facts present in the answer
- **abstention_accuracy**: questions the corpus can't answer must come back ungrounded

These are judge-free proxies for RAGAS context recall, faithfulness and answer correctness, so they run
in CI without API keys. CI gates the offline baseline (hash embeddings, extractive answers); on the
sample set it scores 1.00 hit rate, 0.97 MRR, 0.96 citation precision, 0.82 fact recall, 0.77 answer
accuracy and 1.00 abstention. The misses are the extractive answerer's limits (it can only quote
sentences that share words with the question). Run the same command with
`IBN_SINA_LLM_PROVIDER=anthropic` or `ollama` to compare models; `--record` stores the run in `eval_runs`.

## Known gaps and next steps

- OCR and layout-aware parsing (Docling / Unstructured) for scanned PDFs, tables and Office files.
- Streaming answers to the UI, and a Next.js front end with Assistant-UI.
- Parent-document retrieval (return the surrounding section, not only the chunk).
- Authentication, per-user conversations and classification-aware access control (columns exist).
- An LLM-judged eval (RAGAS faithfulness): built as `ibn-sina eval-judged` (docs/quality-judged.md); it runs with
  Claude in CI once a model key is available.
