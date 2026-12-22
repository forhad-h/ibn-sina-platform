"""Two ways to decide which tools to call: Claude's tool use, or an offline planner with no model.

``ClaudeRunner`` is a manual tool-use loop (each call is reported as it happens, which the streaming endpoint
shows to the user). ``OfflinePlanner`` reads the question's intent and the entities it names, calls the same
tools, and writes the answer from their sources with templates and the configured answer model. It needs no
key, is deterministic, and is what CI evaluates.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from ibn_sina.agent.tools import TOOL_SPECS, ToolError, Toolbox, ToolOutput
from ibn_sina.llm import LLM
from ibn_sina.models import Chunk, ScoredChunk

log = logging.getLogger(__name__)
Emit = Callable[[dict[str, Any]], None]
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def call_tool(box: Toolbox, name: str, args: dict[str, Any], emit: Emit, log_: list[dict[str, Any]],
              call_id: str) -> ToolOutput:
    emit({"type": "tool_call", "id": call_id, "name": name, "input": args})
    try:
        out = box.run(name, args)
    except ToolError as exc:
        out = ToolOutput(f"Error: {exc}", error=str(exc))
    except Exception as exc:  # a broken tool must not end the run; the model sees the error
        log.exception("tool %s failed", name)
        out = ToolOutput(f"Error: the tool failed ({type(exc).__name__}).", error=type(exc).__name__)
    entry = {"id": call_id, "name": name, "input": args, "sources": out.sources, "error": out.error,
             "empty": out.empty, "data": out.data}
    log_.append(entry)
    emit({"type": "tool_result", **entry, "summary": out.text.splitlines()[0][:200] if out.text else ""})
    return out


# ------------------------------------------------------------------------------------------------------------
# Claude.

SYSTEM = """You are Ibn Sina, an intelligence analysis assistant. Answer the analyst's question using the \
tools: search the documents, look up entities in the entity graph, read entity profiles and connections, and \
read vessel or aircraft tracks. Tool results contain numbered sources like [3].

Rules:
- Base every statement on tool results and cite the sources that support it with their numbers, e.g. [2] or [2][5].
- Use only source numbers that appeared in tool results.
- If the tools return nothing relevant, say plainly that the available data does not answer the question.
- Report gaps (for example no position data, or a tool error) instead of guessing.
- Be concise: a few sentences, or a short list when the question asks for several items."""


def _tool_defs() -> list[dict[str, Any]]:
    return [{**t, "eager_input_streaming": True} for t in TOOL_SPECS]


class ClaudeRunner:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", max_tokens: int = 16000,
                 max_steps: int = 8, client: Any | None = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client = client
        self.model, self.effort, self.max_tokens, self.max_steps = model, effort, max_tokens, max_steps
        self.name = f"anthropic:{model}"

    def run(self, question: str, history: list[dict[str, Any]], box: Toolbox, emit: Emit,
            tool_log: list[dict[str, Any]]) -> tuple[str, str]:
        from jsonschema import Draft202012Validator

        validators = {t["name"]: Draft202012Validator(t["input_schema"]) for t in TOOL_SPECS}
        messages: list[Any] = [*history, {"role": "user", "content": question}]
        model_id = self.name
        for step in range(self.max_steps):
            try:
                with self._client.beta.messages.stream(
                    model=self.model, max_tokens=self.max_tokens, system=SYSTEM, messages=messages,
                    tools=_tool_defs(), output_config={"effort": self.effort}, betas=[FALLBACK_BETA],
                    fallbacks="default",
                ) as stream:
                    message = stream.get_final_message()
            except ValueError as exc:  # tool input JSON the SDK could not parse at all
                log.warning("unparseable tool input: %s", exc)
                return "The model produced a malformed tool call; please ask again.", model_id
            model_id = f"anthropic:{getattr(message, 'model', None) or self.model}"
            reason = getattr(message, "stop_reason", None)
            if reason == "refusal":
                return "The model declined to answer this request.", model_id
            text = "".join(getattr(b, "text", "") for b in message.content if getattr(b, "type", None) == "text")
            uses = [b for b in message.content if getattr(b, "type", None) == "tool_use"]
            if text.strip() and uses:
                emit({"type": "thinking_aloud", "text": text.strip()})
            if not uses:
                if reason == "max_tokens":
                    text += "\n\n(Answer truncated at the output limit.)"
                return text.strip(), model_id
            if reason == "max_tokens":
                return "The model ran out of output space while calling a tool; please ask a narrower question.", \
                    model_id
            messages.append({"role": "assistant", "content": message.content})
            results = []
            for u in uses:
                args = u.input if isinstance(u.input, dict) else {}
                errors = sorted(validators[u.name].iter_errors(args), key=str) if u.name in validators else ["unknown"]
                if errors:
                    results.append({"type": "tool_result", "tool_use_id": u.id, "is_error": True,
                                    "content": "INVALID_INPUT: " + "; ".join(getattr(e, "message", str(e))
                                                                            for e in errors)[:500]})
                    continue
                out = call_tool(box, u.name, args, emit, tool_log, u.id)
                results.append({"type": "tool_result", "tool_use_id": u.id, "content": out.text or "(empty)",
                                **({"is_error": True} if out.error else {})})
            messages.append({"role": "user", "content": results})
        return "I stopped after the maximum number of tool calls without a final answer.", model_id


# ------------------------------------------------------------------------------------------------------------
# Offline planner.

POSITION = re.compile(r"\b(where|position|positions|located|location|last\s+(?:seen|reported|known)|track|tracks|"
                      r"whereabouts|movements?|ais|gap|gaps|went\s+dark|dark)\b", re.I)
CONNECTION = re.compile(r"\b(connect(?:ed|ion)?|link(?:ed)?|relat(?:ed|ionship)|tie[ds]?)\b", re.I)
PROFILE = re.compile(r"^\s*(?:who|what)\s+(?:is|are|was)\b|\b(?:tell\s+me\s+about|profile|dossier|know\s+about)\b",
                     re.I)


class OfflinePlanner:
    name = "planner-v1"

    def __init__(self, llm: LLM) -> None:
        self.llm = llm

    def run(self, question: str, history: list[dict[str, Any]], box: Toolbox, emit: Emit,
            tool_log: list[dict[str, Any]]) -> tuple[str, str]:
        found = box.entities.find_in_text(question)
        ents = [e for e, _ in found]
        plan: list[tuple[str, dict[str, Any]]] = []
        if CONNECTION.search(question) and len(ents) >= 2:
            plan.append(("entity_connection", {"from": ents[0].id, "to": ents[1].id}))
        elif POSITION.search(question) and any(e.entity_type in ("vessel", "aircraft") for e in ents):
            target = next(e for e in ents if e.entity_type in ("vessel", "aircraft"))
            plan.append(("track_positions", {"entity": target.id}))
        elif PROFILE.search(question) and ents and _names_most_of_question(question, found):
            plan.append(("entity_profile", {"entity": ents[0].id}))
        plan.append(("search_documents", {"query": question}))
        emit({"type": "plan", "steps": [{"tool": n, "input": a} for n, a in plan],
              "entities": [e.canonical_name for e in ents]})

        outputs: dict[str, ToolOutput] = {}
        for i, (name, args) in enumerate(plan, start=1):
            outputs[name] = call_tool(box, name, args, emit, tool_log, f"step-{i}")

        parts: list[str] = []
        if "entity_connection" in outputs:
            parts.append(self._connection_text(box, outputs["entity_connection"]))
        if "track_positions" in outputs:
            parts.append(self._track_text(outputs["track_positions"]))
        if "entity_profile" in outputs:
            parts.append(self._profile_text(box, outputs["entity_profile"]))
        doc_text = self._documents_text(question, box, outputs.get("search_documents"))
        if doc_text and not (parts and doc_text.startswith("The documents do not")):
            parts.append(doc_text)
        answer = " ".join(p for p in parts if p).strip()
        return answer or "The available documents and data do not answer this question.", self.name

    @staticmethod
    def _cite(ns: list[int]) -> str:
        return "".join(f"[{n}]" for n in ns)

    def _connection_text(self, box: Toolbox, out: ToolOutput) -> str:
        if out.empty or out.error:
            return out.text if out.empty else ""
        steps = [ln[2:] for ln in out.text.splitlines() if ln.startswith("- ")]
        return "They are connected: " + "; ".join(steps) + "."

    def _track_text(self, out: ToolOutput) -> str:
        if out.empty or out.error:
            return out.text if out.empty else ""
        lines = out.text.splitlines()
        last = next((ln for ln in lines if ln.startswith("Last known position:")), "")
        gaps = [ln for ln in lines if ln.startswith("Gap in reporting:")]
        text = f"{out.data['entity']} has {out.data['fixes']} position reports. {last}."
        if gaps:
            text += " " + " ".join(g + "." for g in gaps)
        return text.replace("..", ".")

    def _profile_text(self, box: Toolbox, out: ToolOutput) -> str:
        if out.empty or out.error:
            return ""
        lines = [ln[2:] for ln in out.text.splitlines() if ln.startswith("- ") and not re.match(r"- \d{4}-", ln)]
        name = out.data["entity"]["name"]
        return f"{name}: " + "; ".join(lines[:8]) + "."

    def _documents_text(self, question: str, box: Toolbox, out: ToolOutput | None) -> str:
        if out is None or out.empty or out.error:
            return ""
        passages = [ScoredChunk(Chunk(box.sources[n - 1].chunk_id or "", box.sources[n - 1].document_id or "", 0,
                                      box.sources[n - 1].text, 0), box.sources[n - 1].title, 1.0)
                    for n in out.sources]
        gen = self.llm.answer(question, passages, [])
        # The answer model numbers passages 1..k; map them to the run's source numbers.
        return re.sub(r"\[(\d+)\]", lambda m: f"[{out.sources[int(m.group(1)) - 1]}]"
                      if 1 <= int(m.group(1)) <= len(out.sources) else "", gen.text)


def _names_most_of_question(question: str, found) -> bool:
    """'Who is Mira Talvik?' is about the entity; 'Who owns the Kestrel Dawn?' is a question to search for."""
    words = re.findall(r"[a-z0-9]+", question.lower())
    named = sum(len(p.split()) for _, p in found)
    rest = [w for w in words if w not in {"who", "what", "is", "are", "was", "the", "a", "an", "tell", "me",
                                           "about", "profile", "dossier", "of", "do", "we", "know"}]
    return named >= len(rest) - 0 or named >= 0.6 * len(rest)


def _jsonable(x: Any) -> Any:
    return json.loads(json.dumps(x, default=str))
