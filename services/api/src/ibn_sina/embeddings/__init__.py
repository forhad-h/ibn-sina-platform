"""Pluggable text embedders.

- ``hash``: feature-hashed bag of words and character trigrams. No model, no network; good enough
  for tests and offline demos, and deterministic across machines.
- ``fastembed``: local ONNX sentence embeddings (default BAAI/bge-small-en-v1.5, 384 dims).
- ``ollama``: any embedding model served by Ollama (default nomic-embed-text, 768 dims).
"""

from __future__ import annotations

import hashlib
import math
from typing import Protocol

import httpx

from ibn_sina.config import Settings
from ibn_sina.text import terms, tokenize


class Embedder(Protocol):
    name: str
    dimensions: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


class HashEmbedder:
    def __init__(self, dimensions: int = 512) -> None:
        self.dimensions = dimensions
        self.name = f"hash-{dimensions}"

    def _bucket(self, feature: str) -> tuple[int, float]:
        h = hashlib.blake2b(feature.encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % self.dimensions
        sign = 1.0 if h[4] & 1 else -1.0
        return idx, sign

    def _embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        words = terms(text)
        for w in words:
            i, s = self._bucket("w:" + w)
            vec[i] += s
        for w in tokenize(text):
            padded = f"#{w}#"
            for j in range(len(padded) - 2):
                i, s = self._bucket("c:" + padded[j : j + 3])
                vec[i] += 0.25 * s
        return _normalize(vec)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class FastEmbedEmbedder:
    def __init__(self, model: str = "BAAI/bge-small-en-v1.5") -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise RuntimeError("fastembed is not installed: pip install 'ibn-sina[local]'") from exc
        self._model = TextEmbedding(model_name=model)
        self.name = f"fastembed:{model}"
        self.dimensions = len(next(iter(self._model.embed(["dimension probe"]))))

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._model.query_embed(text))).tolist()


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url, timeout=120)
        self._model = model
        self.name = f"ollama:{model}"
        self.dimensions = len(self._embed(["dimension probe"])[0])

    def _embed(self, texts: list[str]) -> list[list[float]]:
        resp = self._client.post("/api/embed", json={"model": self._model, "input": texts})
        resp.raise_for_status()
        return [_normalize(v) for v in resp.json()["embeddings"]]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 32):
            out.extend(self._embed(texts[i : i + 32]))
        return out

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text])[0]


def build_embedder(settings: Settings) -> Embedder:
    provider = settings.embeddings_provider
    if provider == "hash":
        return HashEmbedder(settings.hash_dimensions)
    if provider == "fastembed":
        return FastEmbedEmbedder(settings.embeddings_model or "BAAI/bge-small-en-v1.5")
    if provider == "ollama":
        return OllamaEmbedder(settings.ollama_url, settings.embeddings_model or settings.ollama_embed_model)
    raise ValueError(f"unknown embeddings provider {provider!r}")
