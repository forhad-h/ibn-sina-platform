"""Pluggable answer generators. Each returns answer text carrying [n] citation markers that refer to
the 1-based position of the passages it was given."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ibn_sina.config import Settings
from ibn_sina.models import ChatTurn, ScoredChunk


@dataclass
class Generation:
    text: str
    model_id: str
    usage: dict[str, Any] = field(default_factory=dict)
    refused: bool = False


class LLM(Protocol):
    name: str

    def answer(self, question: str, passages: list[ScoredChunk], history: list[ChatTurn]) -> Generation: ...


def build_llm(settings: Settings) -> LLM:
    provider = settings.llm_provider
    if provider == "extractive":
        from ibn_sina.llm.extractive import ExtractiveLLM

        return ExtractiveLLM()
    if provider == "anthropic":
        from ibn_sina.llm.anthropic_llm import AnthropicLLM

        return AnthropicLLM(
            model=settings.anthropic_model,
            effort=settings.anthropic_effort,
            max_tokens=settings.anthropic_max_tokens,
        )
    if provider == "vllm":
        from ibn_sina.llm.openai_compat import LocalLLM, local_client

        return LocalLLM(local_client(settings))
    if provider == "ollama":
        from ibn_sina.llm.ollama import OllamaLLM

        return OllamaLLM(settings.ollama_url, settings.ollama_model)
    raise ValueError(f"unknown LLM provider {provider!r}")
