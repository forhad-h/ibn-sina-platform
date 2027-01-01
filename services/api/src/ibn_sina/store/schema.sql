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
  classification TEXT DEFAULT 'UNCLASSIFIED',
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
-- Shared classification codes (bayt-al-hikma): older rows may say UNCLASS, which still reads as UNCLASSIFIED.
ALTER TABLE documents ALTER COLUMN classification SET DEFAULT 'UNCLASSIFIED';
CREATE INDEX IF NOT EXISTS document_chunks_doc ON document_chunks (document_id, chunk_index);
CREATE INDEX IF NOT EXISTS document_chunks_tsv ON document_chunks USING gin (content_tsv);

CREATE TABLE IF NOT EXISTS conversations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL,
  title TEXT,
  classification TEXT DEFAULT 'UNCLASSIFIED',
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
CREATE INDEX IF NOT EXISTS conversations_user ON conversations (user_id, updated_at DESC);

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
-- Rendered briefing files, when IBN_SINA_ARTIFACT_STORE=postgres (several API replicas, e.g. on Kubernetes).
CREATE TABLE IF NOT EXISTS briefing_artifacts (
  key TEXT PRIMARY KEY,
  data BYTEA NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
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

-- Phase 3: entity resolution and the entity graph (README section 8, extended).
-- Two layers: what extraction found (entity_mentions, entity_relation_evidence, each tied to a passage or an
-- upstream feed record) and what resolution made of it (entities). Entity-level edges are not stored on their
-- own: the entity_relations view groups the evidence by resolved entities, so every edge keeps its sources.
-- Differences from the spec, on purpose:
--   * entity_mentions.entity_id is SET NULL on entity delete (re-resolution reassigns mentions; raw mentions
--     survive), and mentions also carry type, name, sentence, identifiers, attributes and their source;
--   * mentions from upstream feeds have no document/chunk and point at entity_feed_records instead.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS entities (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  canonical_name TEXT NOT NULL,
  entity_type TEXT NOT NULL,             -- 'person', 'organization', 'vessel', 'aircraft', 'location', 'event'
  wikidata_id TEXT,
  aliases TEXT[] DEFAULT '{}',
  metadata JSONB DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE entities ADD COLUMN IF NOT EXISTS identifiers JSONB DEFAULT '{}';
ALTER TABLE entities ADD COLUMN IF NOT EXISTS mention_count INTEGER DEFAULT 0;
ALTER TABLE entities ADD COLUMN IF NOT EXISTS document_count INTEGER DEFAULT 0;
ALTER TABLE entities ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW();
CREATE INDEX IF NOT EXISTS entities_type_name ON entities (entity_type, canonical_name);
CREATE INDEX IF NOT EXISTS entities_wikidata ON entities (wikidata_id);
CREATE INDEX IF NOT EXISTS entities_aliases ON entities USING gin (aliases);
CREATE INDEX IF NOT EXISTS entities_name_trgm ON entities USING gin (lower(canonical_name) gin_trgm_ops);

CREATE TABLE IF NOT EXISTS entity_feed_records (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  source TEXT NOT NULL,                  -- e.g. 'vessel-registry', 'sanctions', 'idrisi-ais'
  record_id TEXT NOT NULL,
  record JSONB NOT NULL,
  observed_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (source, record_id)
);

CREATE TABLE IF NOT EXISTS entity_mentions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id UUID REFERENCES entities(id) ON DELETE SET NULL,
  document_id UUID REFERENCES documents(id) ON DELETE CASCADE,
  chunk_id UUID REFERENCES document_chunks(id) ON DELETE CASCADE,
  mention_text TEXT NOT NULL,
  start_offset INTEGER,
  end_offset INTEGER,
  confidence REAL,
  extraction_method TEXT,                -- 'rules', 'gazetteer', 'gliner', 'spacy', 'llm', 'feed'
  entity_type TEXT NOT NULL,
  name TEXT NOT NULL,
  sentence TEXT,
  identifiers JSONB DEFAULT '{}',
  attributes JSONB DEFAULT '{}',
  source TEXT NOT NULL DEFAULT 'document',
  feed_record_id UUID REFERENCES entity_feed_records(id) ON DELETE CASCADE,
  page INTEGER
);
CREATE INDEX IF NOT EXISTS entity_mentions_entity ON entity_mentions (entity_id);
CREATE INDEX IF NOT EXISTS entity_mentions_doc ON entity_mentions (document_id);
CREATE INDEX IF NOT EXISTS entity_mentions_chunk ON entity_mentions (chunk_id);
CREATE INDEX IF NOT EXISTS entity_mentions_source ON entity_mentions (source);

CREATE TABLE IF NOT EXISTS entity_relation_evidence (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  subject_mention_id UUID NOT NULL REFERENCES entity_mentions(id) ON DELETE CASCADE,
  object_mention_id UUID NOT NULL REFERENCES entity_mentions(id) ON DELETE CASCADE,
  relation_type TEXT NOT NULL,
  sentence TEXT,
  document_id UUID REFERENCES documents(id) ON DELETE CASCADE,
  chunk_id UUID REFERENCES document_chunks(id) ON DELETE CASCADE,
  confidence REAL,
  extraction_method TEXT,
  source TEXT NOT NULL DEFAULT 'document',
  feed_record_id UUID REFERENCES entity_feed_records(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS entity_relation_evidence_subject ON entity_relation_evidence (subject_mention_id);
CREATE INDEX IF NOT EXISTS entity_relation_evidence_object ON entity_relation_evidence (object_mention_id);

-- Analyst decisions that survive re-extraction: two normalised name keys are the same entity, or are not.
CREATE TABLE IF NOT EXISTS entity_overrides (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  key_a TEXT NOT NULL,
  key_b TEXT NOT NULL,
  decision TEXT NOT NULL CHECK (decision IN ('same', 'different')),
  note TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (key_a, key_b)
);

-- An analyst's correction of an entity's Wikidata item, or that it has none (wikidata_id NULL).
CREATE TABLE IF NOT EXISTS entity_links (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  key TEXT NOT NULL UNIQUE,
  wikidata_id TEXT,
  note TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE OR REPLACE VIEW entity_relations AS
SELECT s.entity_id AS source_entity_id, o.entity_id AS target_entity_id, r.relation_type,
       count(*) AS evidence_count, max(r.confidence) AS max_confidence,
       count(DISTINCT r.document_id) AS document_count
FROM entity_relation_evidence r
JOIN entity_mentions s ON s.id = r.subject_mention_id
JOIN entity_mentions o ON o.id = r.object_mention_id
WHERE s.entity_id IS NOT NULL AND o.entity_id IS NOT NULL AND s.entity_id <> o.entity_id
GROUP BY s.entity_id, o.entity_id, r.relation_type;

-- Phase 2: upstream tracks as position event v1 (bayt-al-hikma spec), kept as sent plus indexed columns.
-- A TimescaleDB hypertable on ts once the telemetry stack exists.
CREATE TABLE IF NOT EXISTS position_events (
  event_id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  external_id TEXT NOT NULL,
  asset_type TEXT NOT NULL,
  ts TIMESTAMPTZ NOT NULL,
  lat DOUBLE PRECISION NOT NULL,
  lon DOUBLE PRECISION NOT NULL,
  callsign TEXT,
  speed_mps DOUBLE PRECISION,
  heading_deg DOUBLE PRECISION,
  altitude_m DOUBLE PRECISION,
  event JSONB NOT NULL,
  received_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS position_events_asset ON position_events (lower(external_id), ts DESC);
CREATE INDEX IF NOT EXISTS position_events_imo ON position_events ((event->'asset_metadata'->>'imo'));
CREATE INDEX IF NOT EXISTS position_events_ts ON position_events (ts);

-- Phase 5: analysts' verdicts on detected anomalies (anomalies themselves are recomputed from position events).
CREATE TABLE IF NOT EXISTS anomaly_feedback (
  anomaly_id TEXT PRIMARY KEY,
  verdict TEXT NOT NULL CHECK (verdict IN ('true', 'false')),
  note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- Phase 6: multi-agent workflow runs (state as one JSON document) and their event log for streaming.
CREATE TABLE IF NOT EXISTS workflow_runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  kind TEXT NOT NULL,
  question TEXT NOT NULL,
  status TEXT NOT NULL,
  state JSONB NOT NULL,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS workflow_events (
  run_id UUID REFERENCES workflow_runs(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  event JSONB NOT NULL,
  PRIMARY KEY (run_id, seq)
);

-- Phase 7: hash-chained audit log (each record's hash covers the previous record's hash).
CREATE TABLE IF NOT EXISTS audit_log (
  seq BIGINT PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  record JSONB NOT NULL,
  hash TEXT NOT NULL UNIQUE,
  prev_hash TEXT  -- null for the first record (bayt-al-hikma's /audit format)
);
ALTER TABLE audit_log ALTER COLUMN prev_hash DROP NOT NULL;
CREATE INDEX IF NOT EXISTS audit_log_actor ON audit_log (actor, at);
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log;
CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

-- Token revocation: a single token (its jti, or the SHA-256 of an API token) or everything a user was issued
-- before a moment ("not_before"), checked on every request.
CREATE TABLE IF NOT EXISTS revoked_tokens (
  key TEXT PRIMARY KEY,           -- jti:<id> | sha256:<hex> | user:<name>
  not_before TIMESTAMPTZ,         -- user entries: tokens issued before this are refused
  expires_at TIMESTAMPTZ,         -- single tokens: the entry can go once the token has expired anyway
  revoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  revoked_by TEXT NOT NULL,
  reason TEXT
);
