-- Ibn Sina schema (subset of README section 8: Phase 1 corpus and chat, Phase 4 briefings).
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

-- Phase 4: generated briefings (README section 8) plus the structured content they were rendered from,
-- the request that produced them, and the integrity record of the signed PDF.
CREATE TABLE IF NOT EXISTS briefings (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  title TEXT NOT NULL,
  classification TEXT NOT NULL,
  topic TEXT NOT NULL,
  format TEXT NOT NULL,
  file_path TEXT,
  generated_by_model TEXT,
  sources JSONB,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  generated_by UUID
);
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS template TEXT;
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS request JSONB;
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS content JSONB;
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS sha256 TEXT;
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS signature JSONB;
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS schedule_id UUID;
ALTER TABLE briefings ADD COLUMN IF NOT EXISTS latency_ms INTEGER;
CREATE INDEX IF NOT EXISTS briefings_created ON briefings (created_at DESC);
CREATE INDEX IF NOT EXISTS briefings_sha256 ON briefings (sha256);

-- Phase 4: recurring briefings ("daily contested-strait brief at 0600Z"). Cron times are UTC.
CREATE TABLE IF NOT EXISTS briefing_schedules (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name TEXT NOT NULL,
  cron TEXT NOT NULL,
  request JSONB NOT NULL,
  enabled BOOLEAN NOT NULL DEFAULT true,
  next_run_at TIMESTAMPTZ NOT NULL,
  last_run_at TIMESTAMPTZ,
  last_briefing_id UUID,
  last_error TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS briefing_schedules_due ON briefing_schedules (next_run_at) WHERE enabled;
