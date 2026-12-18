-- Ibn Sina Phase 1 schema (subset of README section 8).
-- Applied idempotently at startup. {dimensions} is filled in from the configured embedder.
-- Differences from the design spec, on purpose for Phase 1:
--   * plain Postgres tables (TimescaleDB hypertables for messages arrive with the upstream data lake);
--   * document_chunks.embedding uses the configured embedder's dimension instead of a fixed 1024;
--   * document_chunks.content_tsv backs the BM25-style lexical half of hybrid retrieval.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS schema_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  source TEXT NOT NULL,
  external_id TEXT,
  title TEXT,
  url TEXT,
  mime_type TEXT,
  content_hash TEXT NOT NULL,
  body TEXT,
  metadata JSONB DEFAULT '{}',
  classification TEXT DEFAULT 'UNCLASS',
  ingested_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE(source, external_id)
);

CREATE TABLE IF NOT EXISTS document_chunks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  document_id UUID REFERENCES documents(id) ON DELETE CASCADE,
  chunk_index INTEGER NOT NULL,
  content TEXT NOT NULL,
  token_count INTEGER,
  embedding VECTOR({dimensions}),
  metadata JSONB DEFAULT '{}',
  content_tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
);
CREATE INDEX IF NOT EXISTS document_chunks_doc ON document_chunks (document_id, chunk_index);
CREATE INDEX IF NOT EXISTS document_chunks_tsv ON document_chunks USING gin (content_tsv);

CREATE TABLE IF NOT EXISTS conversations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL,
  title TEXT,
  classification TEXT DEFAULT 'UNCLASS',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS messages (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id UUID REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  tool_calls JSONB,
  citations JSONB,
  classification TEXT,
  token_usage JSONB,
  latency_ms INTEGER,
  model_id TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS messages_conversation ON messages (conversation_id, created_at);

CREATE TABLE IF NOT EXISTS eval_runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  suite_name TEXT NOT NULL,
  model_id TEXT NOT NULL,
  prompt_version TEXT,
  config JSONB,
  started_at TIMESTAMPTZ DEFAULT NOW(),
  finished_at TIMESTAMPTZ,
  total_examples INTEGER,
  metrics JSONB,
  results_url TEXT
);
