"""Runtime configuration, read from environment variables (prefix ``IBN_SINA_``)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="IBN_SINA_", env_file=".env", extra="ignore")

    # Storage: "postgres" (pgvector + full-text) or "memory" (tests, demos, eval).
    store: Literal["postgres", "memory"] = "postgres"
    database_url: str = "postgresql://ibnsina:ibnsina@localhost:5432/ibnsina"

    # Embeddings: "hash" needs nothing (lexical-ish, good for tests), "fastembed" runs a local
    # ONNX model, "ollama" calls an Ollama server.
    embeddings_provider: Literal["hash", "fastembed", "ollama"] = "hash"
    embeddings_model: str = ""  # provider default when empty
    hash_dimensions: int = 512

    # Answer generation: "extractive" needs no model (quotes the best sentences with citations),
    # "anthropic" uses Claude, "ollama" uses a local model.
    llm_provider: Literal["extractive", "anthropic", "ollama"] = "extractive"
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
    briefing_sign: bool = True  # certify each PDF with a digital signature
    briefing_signing_key: str = ""  # PKCS#12 file; empty = self-signed development key under data_dir/signing
    briefing_signing_password: str = ""
    briefing_watermark: bool = True  # classification + "AI-GENERATED" watermark on PDF pages
    scheduler_enabled: bool = False  # run due briefing schedules from the API process
    scheduler_interval_seconds: int = Field(default=30, ge=5)


@lru_cache
def get_settings() -> Settings:
    return Settings()
