"""Models served on your own hardware through an OpenAI-compatible API: vLLM (Llama 3.3 70B and the like), and
also llama.cpp's server, TGI, LM Studio or Ollama's /v1 endpoint. This is the on-premises path for classified
work: nothing leaves the network, and air-gap mode accepts it as long as the server's address is private.

``OpenAICompatClient`` is the wire client (chat completions with optional tools or a JSON schema). ``LocalLLM``
answers questions with [n] citations like the other providers; the research assistant (``LocalToolRunner`` in
agent/runners.py) and the workflow roles (``LocalRoles`` in workflows/roles.py) use the same client.
"""

from __future__ import annotations

from typing import Any

import httpx

from ibn_sina.llm import Generation
from ibn_sina.models import ChatTurn, ScoredChunk
from ibn_sina.rag.prompt import CITE_REMINDER, SYSTEM_PROMPT, declines, has_citation, user_message


class ModelCallError(RuntimeError):
    pass


class OpenAICompatClient:
    def __init__(self, base_url: str, model: str, api_key: str = "", max_tokens: int = 2048, timeout: float = 300,
                 http: httpx.Client | None = None, label: str = "vllm") -> None:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = http or httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, headers=headers)
        self.model, self.max_tokens = model, max_tokens
        self.name = f"{label}:{model}"

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             schema: tuple[str, dict[str, Any]] | None = None, max_tokens: int | None = None) -> dict[str, Any]:
        """One chat completion; returns the first choice (``message``, ``finish_reason``) plus ``usage``."""
        body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": 0,
                                "max_tokens": max_tokens or self.max_tokens}
        if tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        if schema:  # vLLM's guided decoding keeps the output inside the schema
            name, spec = schema
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": name, "schema": spec,
                                                                              "strict": True}}
        try:
            resp = self._http.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise ModelCallError(f"the model server could not be reached ({type(exc).__name__})") from exc
        if resp.status_code >= 400:
            raise ModelCallError(f"the model server answered {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if not data.get("choices"):
            raise ModelCallError("the model server returned no choices")
        choice = data["choices"][0]
        return {"message": choice.get("message") or {}, "finish_reason": choice.get("finish_reason"),
                "usage": data.get("usage") or {}, "model": data.get("model") or self.model}


def _usage(u: dict[str, Any]) -> dict[str, Any]:
    return {"input_tokens": u.get("prompt_tokens"), "output_tokens": u.get("completion_tokens")}


class LocalLLM:
    def __init__(self, client: OpenAICompatClient) -> None:
        self.client = client
        self.name = client.name

    def complete(self, system: str, user: str) -> Generation:
        out = self.client.chat([{"role": "system", "content": system}, {"role": "user", "content": user}])
        text = (out["message"].get("content") or "").strip()
        if out["finish_reason"] == "length":
            text += "\n\n(Answer truncated at the output limit.)"
        return Generation(text, self.name, _usage(out["usage"]))

    def answer(self, question: str, passages: list[ScoredChunk], history: list[ChatTurn]) -> Generation:
        if not passages:
            return Generation("The documents do not appear to cover this question.", self.name)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages += [{"role": t.role, "content": t.content} for t in history]
        messages.append({"role": "user", "content": user_message(question, passages)})
        out = self.client.chat(messages)
        text = (out["message"].get("content") or "").strip()
        usage = _usage(out["usage"])
        if text and not has_citation(text, len(passages)) and not declines(text):
            messages += [{"role": "assistant", "content": text}, {"role": "user", "content": CITE_REMINDER}]
            again = self.client.chat(messages)
            retried = (again["message"].get("content") or "").strip()
            for k, v in _usage(again["usage"]).items():
                if isinstance(v, int):
                    usage[k] = (usage.get(k) or 0) + v
            # the model may also put it right by declining, which is a good answer with no citation
            if has_citation(retried, len(passages)) or declines(retried):
                text = retried
        return Generation(text, self.name, usage)


def local_client(settings: Any) -> OpenAICompatClient:
    """The OpenAI-compatible endpoint for the configured local provider (vLLM, or Ollama's /v1)."""
    if settings.llm_provider == "ollama":
        return OpenAICompatClient(settings.ollama_url.rstrip("/") + "/v1", settings.ollama_model, label="ollama")
    return OpenAICompatClient(settings.vllm_url, settings.vllm_model, settings.vllm_api_key, settings.vllm_max_tokens)
