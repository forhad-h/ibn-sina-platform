"""Runtime configuration, read from environment variables (prefix ``IBN_SINA_``)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="IBN_SINA_", env_file=".env", extra="ignore")

    # "production" refuses to start with settings that are only fine on a laptop (no sign-in, the memory store,
    # the development signing key, ...): see readiness.py and `ibn-sina check-config`.
    environment: Literal["development", "production"] = "development"

    # Storage: "postgres" (pgvector + full-text) or "memory" (tests, demos, eval).
    store: Literal["postgres", "memory"] = "postgres"
    database_url: str = "postgresql://ibnsina:ibnsina@localhost:5432/ibnsina"
    # Connections per API process; keep processes x pool size under Postgres' max_connections.
    db_pool_size: int = Field(default=20, ge=2, le=500)

    # Embeddings: "hash" needs nothing (lexical-ish, good for tests), "fastembed" runs a local
    # ONNX model, "ollama" calls an Ollama server.
    embeddings_provider: Literal["hash", "fastembed", "ollama"] = "hash"
    embeddings_model: str = ""  # provider default when empty
    hash_dimensions: int = 512

    # Answer generation: "extractive" needs no model (quotes the best sentences with citations),
    # "anthropic" uses Claude, "ollama" uses a local model.
    llm_provider: Literal["extractive", "anthropic", "ollama", "vllm"] = "extractive"
    # "vllm": a model on your own GPUs behind vLLM's OpenAI-compatible API (or any server that speaks it).
    vllm_url: str = "http://localhost:8001/v1"
    vllm_model: str = "meta-llama/Llama-3.3-70B-Instruct"
    vllm_api_key: str = ""  # vLLM's --api-key, if set
    vllm_max_tokens: int = 2048
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_tokens: int = 16000
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    ollama_embed_model: str = "nomic-embed-text"

    # Re-ranking: "none" or "cross-encoder" (fastembed, local).
    reranker: Literal["none", "cross-encoder"] = "none"
    reranker_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"

    # Chunking (approximate tokens; 1 token ~ 4 characters of English).
    chunk_tokens: int = Field(default=220, ge=32)
    chunk_overlap_tokens: int = Field(default=40, ge=0)

    # Retrieval.
    candidates: int = 30  # per retriever, before fusion
    top_k: int = 6  # passages handed to the answer model
    rrf_k: int = 60
    history_turns: int = 6

    max_upload_mb: int = 50

    # Briefings (Phase 4). Rendered files are kept under data_dir/briefings/YYYY/MM/.
    data_dir: str = "data"
    # Where rendered briefing files go: "local" (data_dir, one host) or "postgres" (shared by API replicas).
    artifact_store: Literal["local", "postgres"] = "local"
    briefing_sign: bool = True  # certify each PDF with a digital signature
    briefing_signing_key: str = ""  # PKCS#12 file; empty = self-signed development key under data_dir/signing
    briefing_signing_password: str = ""
    # PEM file of extra roots a briefing may chain to and still count as this deployment's (e.g. the previous CA)
    briefing_trust_roots: str = ""
    # RFC 3161 time-stamping authority: each signature carries a trusted time, so briefings signed before the
    # signing certificate expired keep verifying afterwards. The authority's own root goes in briefing_trust_roots.
    briefing_timestamp_url: str = ""
    briefing_watermark: bool = True  # classification + "AI-GENERATED" watermark on PDF pages
    scheduler_enabled: bool = False  # run due briefing schedules from the API process
    scheduler_interval_seconds: int = Field(default=30, ge=5)

    # Entities and the entity graph (Phase 3). The rule-based extractor needs nothing; "gliner" and "spacy"
    # need the [ner] extra and a downloaded model; "anthropic" uses Claude (ANTHROPIC_API_KEY).
    entities_enabled: bool = True  # extract entities when documents are uploaded
    entity_extractor: Literal["rules", "gliner", "spacy", "anthropic"] = "rules"
    entity_extraction_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    gliner_model: str = "urchade/gliner_multi-v2.1"
    gliner_threshold: float = 0.5
    spacy_model: str = "en_core_web_sm"
    entity_linker: Literal["none", "wikidata"] = "none"  # wikidata sends entity names to wikidata.org
    wikidata_url: str = "https://www.wikidata.org/w/api.php"
    # what wikidata.org is told about the software asking; Wikimedia's policy asks for a contact page
    wikidata_user_agent: str = ""
    graph_retrieval: bool = True  # add passages about entities named in a question to hybrid retrieval
    graph_retrieval_max_document_share: float = Field(default=0.5, gt=0, le=1)

    # Research assistant (Phase 2). "auto" uses Claude's tool use when llm_provider is anthropic and the
    # offline planner otherwise; the planner needs no model and is what CI evaluates.
    agent_runner: Literal["auto", "planner", "anthropic", "local"] = "auto"
    agent_max_steps: int = Field(default=8, ge=1, le=20)  # model turns before the loop gives up
    # Multi-agent workflows (Phase 6): "auto" uses Claude for the roles when llm_provider is anthropic, otherwise
    # rules and templates (no model).
    workflow_roles: Literal["auto", "rules", "anthropic", "local"] = "auto"

    # Access control and audit (Phase 7). "none" keeps the open development mode; "token" checks static API tokens
    # (configured by SHA-256); "oidc" checks bearer JWTs from an identity provider such as Keycloak.
    auth: Literal["none", "token", "oidc"] = "none"
    auth_default_clearance: str = "UNCLASSIFIED"  # for a principal whose token or claims give no clearance
    api_tokens: str = ""  # JSON list: [{"user", "sha256", "roles": [...], "clearance"}]
    api_tokens_file: str = ""
    oidc_issuer: str = ""  # e.g. https://keycloak.example/realms/intel
    oidc_audience: str = ""  # the client id tokens are issued for
    oidc_jwks_url: str = ""  # default: the jwks_uri from <issuer>/.well-known/openid-configuration
    oidc_clearance_claim: str = "clearance"  # when a token has no such claim, realm roles "clearance-<level>" set it
    # Sign-in from the web page (Authorization Code flow with PKCE, a public client). The endpoints default to
    # Keycloak's paths under the issuer; set them for another identity provider.
    oidc_client_id: str = ""  # e.g. ibn-sina-web; empty: the web page offers token sign-in only
    oidc_scope: str = "openid profile"
    oidc_authorization_url: str = ""
    oidc_token_url: str = ""
    oidc_logout_url: str = ""
    policy_file: str = ""  # JSON {"roles": {"analyst": ["agent", "tool:*", ...]}} replacing the default grants
    # Guards (Phase 7). air_gap refuses settings that call outside services and blocks outbound connections to
    # public addresses; pii_redaction "external" redacts PII sent to external model providers, "all" also what
    # users see; injection_guard cuts instruction-like sentences out of retrieved passages.
    air_gap: bool = False
    # Model-based safety check of requests and answers (security/safety.py): "llama_guard" (Llama Guard 3 behind
    # an OpenAI-compatible server such as vLLM), "claude", or "off". safety_block lists the Llama Guard categories
    # that block (default: S3,S4,S9,S10,S11,S12,S14); safety_fail decides what happens when the classifier can't answer.
    safety_model: Literal["off", "llama_guard", "claude"] = "off"
    safety_url: str = "http://localhost:8002/v1"
    safety_llama_guard_model: str = "meta-llama/Llama-Guard-3-8B"
    safety_api_key: str = ""
    safety_block: str = ""
    safety_fail: Literal["closed", "open"] = "closed"
    safety_check_outputs: bool = True
    # Model-graded quality tests (ibn-sina eval-judged): the judge's model (default: anthropic_model or vllm_model)
    # and, for a local judge, its OpenAI-compatible server (default: vllm_url).
    judge_model: str = ""
    judge_url: str = ""
    pii_redaction: Literal["off", "external", "all"] = "off"
    injection_guard: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
