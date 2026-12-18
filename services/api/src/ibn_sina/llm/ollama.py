"""Local models served by Ollama (Llama 3.x, Mistral, Qwen ...): the on-premises path."""

from __future__ import annotations

import httpx

from ibn_sina.llm import Generation
from ibn_sina.models import ChatTurn, ScoredChunk
from ibn_sina.rag.prompt import SYSTEM_PROMPT, user_message


class OllamaLLM:
    def __init__(self, base_url: str, model: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url, timeout=300)
        self.model = model
        self.name = f"ollama:{model}"

    def answer(self, question: str, passages: list[ScoredChunk], history: list[ChatTurn]) -> Generation:
        if not passages:
            return Generation("The documents do not appear to cover this question.", self.name)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages += [{"role": t.role, "content": t.content} for t in history]
        messages.append({"role": "user", "content": user_message(question, passages)})
        resp = self._client.post(
            "/api/chat",
            json={"model": self.model, "messages": messages, "stream": False, "options": {"temperature": 0}},
        )
        resp.raise_for_status()
        data = resp.json()
        usage = {"input_tokens": data.get("prompt_eval_count"), "output_tokens": data.get("eval_count")}
        return Generation(data["message"]["content"].strip(), self.name, usage)
