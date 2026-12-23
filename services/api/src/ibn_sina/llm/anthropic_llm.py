"""Claude via the Anthropic API, using the API's native citations.

Each retrieved passage is sent as its own plain-text ``document`` block with citations enabled, so
Claude's citations point at passages by ``document_index``. We turn those into the same [n] markers
the other providers emit, which keeps citation handling identical downstream.

Credentials come from the environment (``ANTHROPIC_API_KEY``, or an ``ant auth login`` profile).
"""

from __future__ import annotations

from typing import Any

from ibn_sina.llm import Generation
from ibn_sina.models import ChatTurn, ScoredChunk
from ibn_sina.rag.prompt import ANTHROPIC_SYSTEM_PROMPT, passage_label
from ibn_sina.security.guards import outbound

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicLLM:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", max_tokens: int = 16000,
                 client: Any | None = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client = client
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.name = f"anthropic:{model}"

    def build_messages(self, question: str, passages: list[ScoredChunk],
                       history: list[ChatTurn]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": t.role, "content": t.content} for t in history]
        content: list[dict[str, Any]] = [
            {
                "type": "document",
                "source": {"type": "text", "media_type": "text/plain", "data": outbound(p.chunk.content)},
                "title": passage_label(i, p),
                "citations": {"enabled": True},
            }
            for i, p in enumerate(passages, start=1)
        ]
        content.append({"type": "text", "text": outbound(question)})
        messages.append({"role": "user", "content": content})
        return messages

    def answer(self, question: str, passages: list[ScoredChunk], history: list[ChatTurn]) -> Generation:
        if not passages:
            return Generation("The documents do not appear to cover this question.", self.name)
        with self._client.beta.messages.stream(
            model=self.model,
            max_tokens=self.max_tokens,
            system=ANTHROPIC_SYSTEM_PROMPT,
            messages=self.build_messages(question, passages, history),
            output_config={"effort": self.effort},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        ) as stream:
            message = stream.get_final_message()
        return to_generation(message, fallback_model=self.name)


def to_generation(message: Any, fallback_model: str) -> Generation:
    """Flatten a (beta) Message into answer text with [n] markers after each cited span."""
    usage = {}
    if getattr(message, "usage", None) is not None:
        usage = {
            "input_tokens": getattr(message.usage, "input_tokens", None),
            "output_tokens": getattr(message.usage, "output_tokens", None),
        }
    model_id = f"anthropic:{getattr(message, 'model', None) or fallback_model}"
    if getattr(message, "stop_reason", None) == "refusal":
        return Generation("The model declined to answer this request.", model_id, usage, refused=True)

    parts: list[str] = []
    for block in message.content:
        if getattr(block, "type", None) != "text":
            continue
        parts.append(block.text)
        markers: list[int] = []
        for cit in getattr(block, "citations", None) or []:
            idx = getattr(cit, "document_index", None)
            if idx is not None and idx + 1 not in markers:
                markers.append(idx + 1)
        if markers:
            parts.append("".join(f"[{m}]" for m in markers))
    text = "".join(parts).strip()
    if getattr(message, "stop_reason", None) == "max_tokens":
        text += "\n\n(Answer truncated at the output limit.)"
    return Generation(text, model_id, usage)
