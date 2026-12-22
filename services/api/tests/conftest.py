from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from ibn_sina.config import Settings  # noqa: E402
from ibn_sina.services import Services, build_services  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
SAMPLES = REPO / "samples"
DATASET = REPO / "eval" / "datasets" / "msma-qa.jsonl"
BRIEFING_DATASET = REPO / "eval" / "datasets" / "msma-briefings.jsonl"
# One throwaway data directory per test run: briefing files and the development signing key live here.
DATA_DIR = tempfile.mkdtemp(prefix="ibn-sina-test-")


def memory_settings(**overrides) -> Settings:
    base = {"store": "memory", "embeddings_provider": "hash", "llm_provider": "extractive", "reranker": "none",
            "data_dir": DATA_DIR, "scheduler_enabled": False}
    return Settings(_env_file=None, **{**base, **overrides})


def ingest_samples(services: Services) -> None:
    for f in sorted(SAMPLES.iterdir()):
        if f.is_file() and f.name != "README.md":
            services.ingestor.ingest_bytes(f.name, f.read_bytes())


@pytest.fixture
def services() -> Services:
    svc = build_services(memory_settings())
    yield svc
    svc.close()


@pytest.fixture(scope="session")
def loaded_services() -> Services:
    svc = build_services(memory_settings())
    ingest_samples(svc)
    yield svc
    svc.close()
