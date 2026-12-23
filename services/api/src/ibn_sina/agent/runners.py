"""Two ways to decide which tools to call: Claude's tool use, or an offline planner with no model.

``ClaudeRunner`` is a manual tool-use loop (each call is reported as it happens, which the streaming endpoint
shows to the user). ``OfflinePlanner`` reads the question's intent and the entities it names, calls the same
tools, and writes the answer from their sources with templates and the configured answer model. It needs no
key, is deterministic, and is what CI evaluates.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ibn_sina.agent.tools import TOOL_SPECS, Toolbox, ToolError, ToolOutput
from ibn_sina.llm import LLM
from ibn_sina.security.guards import outbound

log = logging.getLogger(__name__)
Emit = Callable[[dict[str, Any]], None]
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def call_tool(box: Toolbox, name: str, args: dict[str, Any], emit: Emit, log_: list[dict[str, Any]],
              call_id: str) -> ToolOutput:
    from ibn_sina import telemetry

    emit({"type": "tool_call", "id": call_id, "name": name, "input": args, "label": box.describe(name, args)})
    with telemetry.span(f"execute_tool {name}", **{"gen_ai.operation.name": "execute_tool",
                                                   "gen_ai.tool.name": name}) as s:
        try:
            out = box.run(name, args)
        except ToolError as exc:
            out = ToolOutput(f"Error: {exc}", error=str(exc))
        except Exception as exc:  # a broken tool must not end the run; the model sees the error
            log.exception("tool %s failed", name)
            out = ToolOutput(f"Error: the tool failed ({type(exc).__name__}).", error=type(exc).__name__)
        outcome = "error" if out.error else ("empty" if out.empty else "ok")
        s.set_attribute("ibn_sina.tool.outcome", outcome)
        s.set_attribute("ibn_sina.tool.sources", len(out.sources or []))
    telemetry.count("ibn_sina.agent.tool_calls", "Tool calls made by the research assistant",
                    {"gen_ai.tool.name": name, "ibn_sina.tool.outcome": outcome})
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
        messages: list[Any] = [*({**h, "content": outbound(h["content"])} for h in history),
                               {"role": "user", "content": outbound(question)}]
        model_id = self.name
        for _ in range(self.max_steps):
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
                results.append({"type": "tool_result", "tool_use_id": u.id, "content": outbound(out.text) or "(empty)",
                                **({"is_error": True} if out.error else {})})
            messages.append({"role": "user", "content": results})
        return "I stopped after the maximum number of tool calls without a final answer.", model_id


# ------------------------------------------------------------------------------------------------------------
# A local model (vLLM, or any OpenAI-compatible server with tool calling).


def _openai_tools() -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                              "parameters": t["input_schema"]}} for t in TOOL_SPECS]


class LocalToolRunner:
    """The same tool-use loop as ``ClaudeRunner``, over the OpenAI chat-completions format that vLLM serves
    (start vLLM with ``--enable-auto-tool-choice`` and the tool-call parser for the model, e.g. ``llama3_json``).
    Tool input is validated against each tool's schema before it runs; invalid input goes back to the model."""

    def __init__(self, client: Any, max_steps: int = 8) -> None:
        self.client, self.max_steps = client, max_steps
        self.name = client.name

    def run(self, question: str, history: list[dict[str, Any]], box: Toolbox, emit: Emit,
            tool_log: list[dict[str, Any]]) -> tuple[str, str]:
        import json

        from jsonschema import Draft202012Validator

        from ibn_sina.llm.openai_compat import ModelCallError

        validators = {t["name"]: Draft202012Validator(t["input_schema"]) for t in TOOL_SPECS}
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}]
        messages += [{"role": h["role"], "content": outbound(h["content"])} for h in history]
        messages.append({"role": "user", "content": outbound(question)})
        tools = _openai_tools()
        for step in range(self.max_steps):
            try:
                out = self.client.chat(messages, tools=tools)
            except ModelCallError as exc:
                log.warning("local model call failed: %s", exc)
                return f"The local model could not answer: {exc}.", self.name
            msg, reason = out["message"], out["finish_reason"]
            text = (msg.get("content") or "").strip()
            calls = msg.get("tool_calls") or []
            if text and calls:
                emit({"type": "thinking_aloud", "text": text})
            if not calls:
                if reason == "length":
                    text += "\n\n(Answer truncated at the output limit.)"
                return text, self.name
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for i, c in enumerate(calls):
                fn = c.get("function") or {}
                name, call_id = fn.get("name", ""), c.get("id") or f"call_{step}_{i}"
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = None
                if not isinstance(args, dict):
                    errors: list[Any] = ["the arguments are not a JSON object"]
                elif name not in validators:
                    errors = [f"there is no tool named {name!r}"]
                else:
                    errors = sorted(validators[name].iter_errors(args), key=str)
                if errors:
                    content = "INVALID_INPUT: " + "; ".join(getattr(e, "message", str(e)) for e in errors)[:500]
                else:
                    content = outbound(call_tool(box, name, args, emit, tool_log, call_id).text) or "(empty)"
                messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
        return "I stopped after the maximum number of tool calls without a final answer.", self.name


# ------------------------------------------------------------------------------------------------------------
# Offline planner.

POSITION = re.compile(r"\b(where|position|positions|located|location|last\s+(?:seen|reported|known)|track|tracks|"
                      r"whereabouts|movements?|ais|gap|gaps|went\s+dark|dark|transmit\w*)\b", re.I)
CONNECTION = re.compile(r"\b(connect(?:ed|ion)?|link(?:ed)?|relat(?:ed|ionship)|tie[ds]?)\b", re.I)
PROFILE = re.compile(r"^\s*(?:who|what)\s+(?:is|are|was)\b|\b(?:tell\s+me\s+about|profile|dossier|know\s+about)\b",
                     re.I)
# A question about one relation of one entity ("Who owns the Kestrel Dawn?") -> the relation labels it asks for.
FOCUS: list[tuple[re.Pattern, tuple[str, ...]]] = [
    (re.compile(r"\bown(?:s|ed|er|ers|ership)?\b", re.I), ("owned by", "owns")),
    (re.compile(r"\boperat\w*", re.I), ("operated by", "operates")),
    (re.compile(r"\b(?:master|captain|skipper|command\w*)\b", re.I), ("commands", "commanded by")),
    (re.compile(r"\b(?:flag|flags|flagged|registered)\b", re.I), ("flies the flag of", "flag state of", "Flag")),
    (re.compile(r"\b(?:ceo|chief\s+executive|leads?|heads?|runs?|director)\b", re.I), ("leads", "led by", "Role")),
    (re.compile(r"\b(?:works?|employ\w*)\b", re.I), ("works for", "employs")),
    (re.compile(r"\b(?:transfer\w*|cargo|alongside|ship-to-ship)\b", re.I),
     ("transferred cargo to", "received cargo from", "was alongside")),
    (re.compile(r"\b(?:imo|mmsi|identifier|call\s*sign|former(?:ly)?|renamed|previous\s+name)\b", re.I),
     ("IMO", "MMSI", "Call sign", "Former name", "same as")),
]
FLEET = re.compile(r"\b(?:which|what|any|list|show|find)\s+(?:\w+\s+){0,2}(?:vessels?|ships?|tankers?|aircraft|"
                   r"planes?|assets?|boats?)\b", re.I)
DARK = re.compile(r"\b(?:dark|gaps?|stopped\s+(?:transmitting|reporting)|silent|switched\s+off|turned\s+off|"
                  r"no\s+(?:ais|position))\b", re.I)
ANOMALY = re.compile(r"\b(?:anomal\w*|suspicious|unusual|odd|spoof\w*|jump\w*|rendezvous|meet|meets|met|meeting|"
                     r"encounters?|ship-to-ship|sts)\b", re.I)
_JUMP = re.compile(r"\b(?:spoof\w*|jump\w*|fake|false\s+position)\b", re.I)
_MEET = re.compile(r"\b(?:rendezvous|meet|meets|met|meeting|encounters?|ship-to-ship|sts|together)\b", re.I)
_LAST = re.compile(r"\b(?:last|past)\s+(\d+)\s*(hours?|hrs?|days?)\b", re.I)
_MIN = re.compile(r"\b(?:longer|more|over|at\s+least)\s+(?:than\s+)?(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\b", re.I)
_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"], start=1)}
_DATE = re.compile(r"\b(\d{1,2})(?:\s*(?:and|to|-)\s*(\d{1,2}))?\s+(" + "|".join(_MONTHS) + r")\s+(\d{4})\b", re.I)
_IS = ("owned by", "operated by", "commanded by", "led by", "located in", "flag state of", "visited by")


class OfflinePlanner:
    name = "planner-v1"

    def __init__(self, llm: LLM) -> None:
        self.llm = llm

    def run(self, question: str, history: list[dict[str, Any]], box: Toolbox, emit: Emit,
            tool_log: list[dict[str, Any]]) -> tuple[str, str]:
        found = box.entities.find_in_text(question)
        ents = [e for e, _ in found]
        focus = [labels for rx, labels in FOCUS if rx.search(question)]
        if POSITION.search(question):  # "the track for IMO 9372212": the identifier names the asset, not the ask
            focus = [labels for labels in focus if labels is not FOCUS[-1][1]]
        step: tuple[str, dict[str, Any]] | None = None
        intent = "documents"
        vehicles = [e for e in ents if e.entity_type in ("vessel", "aircraft")]
        if ANOMALY.search(question) and (vehicles or not ents):
            args = {k: v for k, v in _gap_args(question).items() if k in ("since", "until")}
            types = (["position_jump"] if _JUMP.search(question) else []) + \
                (["coordinated_dark", "encounter"] if _MEET.search(question) else [])
            if types:
                args["types"] = types
            if vehicles:
                args["entity"] = vehicles[0].id
            elif names := _proper_names(question):
                args["entity"] = names[0]  # a vessel the feeds know but the documents don't
            step, intent = ("find_anomalies", args), "anomalies"
        elif FLEET.search(question) and DARK.search(question) and not vehicles:
            step, intent = ("find_reporting_gaps", _gap_args(question)), "fleet"
        elif CONNECTION.search(question) and len(ents) >= 2:
            step, intent = ("entity_connection", {"from": ents[0].id, "to": ents[1].id}), "connection"
        elif POSITION.search(question) and any(e.entity_type in ("vessel", "aircraft") for e in ents) and not focus:
            target = next(e for e in ents if e.entity_type in ("vessel", "aircraft"))
            step, intent = ("track_positions", {"entity": target.id}), "track"
        elif ents and (focus or (PROFILE.search(question) and _names_most_of_question(question, found))):
            step, intent = ("entity_profile", {"entity": ents[0].id}), "profile"
        planned = ([step] if step else []) + [("search_documents", {"query": question})]
        emit({"type": "plan", "intent": intent, "entities": [e.canonical_name for e in ents],
              "steps": [{"tool": n, "input": a, **({"only_if_needed": True} if step and n == "search_documents"
                                                     and intent != "track" else {})} for n, a in planned]})

        parts: list[str] = []
        if step:
            out = call_tool(box, step[0], step[1], emit, tool_log, "step-1")
            if not out.error:
                if intent == "connection":
                    parts.append(self._connection_text(out))
                elif intent == "fleet":
                    parts.append(self._fleet_text(out))
                elif intent == "anomalies":
                    parts.append(out.text if out.empty else " ".join(
                        _cite_each(a["explanation"], self._cite([a["ref"]])) for a in out.data["anomalies"]))
                elif intent == "track":
                    parts.append(self._track_text(out))
                else:
                    parts.append(self._profile_text(out, focus))
        parts = [p for p in parts if p]
        if not parts or intent == "track":
            out = call_tool(box, "search_documents", {"query": question}, emit, tool_log, f"step-{len(tool_log) + 1}")
            doc_text = self._documents_text(question, box, out)
            if doc_text and not (parts and _is_abstention(doc_text)):
                parts.append(doc_text)
        answer = " ".join(parts).strip()
        return answer or "The available documents and data do not answer this question.", self.name

    @staticmethod
    def _cite(ns: list[int]) -> str:
        return "".join(f"[{n}]" for n in ns)

    def _connection_text(self, out: ToolOutput) -> str:
        if out.empty:
            return out.text
        links = out.data["links"]
        return " ".join(f"{_clause(lk['source'], lk['label'], lk['target'])} {self._cite(lk['refs'])}."
                        for lk in links)

    def _fleet_text(self, out: ToolOutput) -> str:
        if out.empty:
            return out.text
        sentences = []
        for g in out.data["gaps"]:
            end = f"to {g['to']}" if g["to"] else f"and had not reported by {g['as_of']}, the feed's latest data"
            dark = ", longer than six hours" if g["hours"] > 6 else ""
            sentences.append(f"{g['asset']} sent no position reports for {_hours(g['hours'])}{dark}, from "
                             f"{g['from']} {end} {self._cite([g['ref']])}.")
        return " ".join(sentences)

    def _track_text(self, out: ToolOutput) -> str:
        if out.empty:
            return out.text
        d = out.data
        last = d["last"]
        when = last["ts"][:16].replace("T", " ")
        text = (f"The latest position report puts {d['entity']} at {_coord(last['lat'], 'NS')}, "
                f"{_coord(last['lon'], 'EW')} on {when} UTC {self._cite([d['last_ref']])}.")
        for gap, ref in zip(d["gaps"], d["gap_refs"], strict=False):
            dark = ", longer than six hours" if gap["hours"] > 6 else ""
            text += (f" It sent no position reports for {_hours(gap['hours'])}{dark}, from {gap['from']} to "
                     f"{gap['to']} {self._cite([ref])}.")
        return text

    def _profile_text(self, out: ToolOutput, focus: list[tuple[str, ...]]) -> str:
        if out.empty:
            return ""
        name = out.data["entity"]["name"]
        items = out.data["items"]
        if focus:
            wanted = {label for labels in focus for label in labels}
            items = [i for i in items if i["label"] in wanted]
            if not items:
                return ""
        sentences = []
        for i in items[:8]:
            if i["kind"] == "relation":
                sentences.append(f"{_clause(name, i['label'], i['value'])} {self._cite(i['refs'])}.")
            else:
                sentences.append(f"{name}'s {i['label'].lower()} is {i['value']} {self._cite(i['refs'])}.")
        return " ".join(sentences)

    def _documents_text(self, question: str, box: Toolbox, out: ToolOutput | None) -> str:
        if out is None or out.empty or out.error:
            return ""
        chunk_ids = [box.sources[n - 1].chunk_id for n in out.sources]
        passages = [box.passages[c] for c in chunk_ids if c in box.passages]
        gen = self.llm.answer(question, passages, [])
        # The answer model numbers passages 1..k; map them to the run's source numbers.
        return re.sub(r"\[(\d+)\]", lambda m: f"[{out.sources[int(m.group(1)) - 1]}]"
                      if 1 <= int(m.group(1)) <= len(out.sources) else "", gen.text)


def _gap_args(question: str, now: datetime | None = None) -> dict[str, Any]:
    """Window and threshold from the question: "in the last 6 hours", "longer than 3 hours", "on 1 March 2026"."""
    args: dict[str, Any] = {}
    if m := _MIN.search(question):
        args["min_hours"] = float(m.group(1))
    if m := _LAST.search(question):
        n, unit = int(m.group(1)), m.group(2).lower()
        now = now or datetime.now(UTC)
        args["since"] = (now - (timedelta(days=n) if unit.startswith("d") else timedelta(hours=n))).isoformat()
        args["until"] = now.isoformat()
    elif m := _DATE.search(question):
        month, year = _MONTHS[m.group(3).lower()], int(m.group(4))
        try:
            first = datetime(year, month, int(m.group(1)), tzinfo=UTC)
            last = datetime(year, month, int(m.group(2) or m.group(1)), tzinfo=UTC)
        except ValueError:
            return args
        args["since"], args["until"] = first.isoformat(), (last + timedelta(days=1)).isoformat()
    return args


_LEADS = {"Did", "Does", "Has", "Have", "Is", "Was", "Were", "Show", "What", "Which", "Who", "Where", "When", "How",
          "Assess", "Analyse", "Analyze", "Recommend", "Tell", "List", "Find", "Any", "The", "Give", "Evaluate"}


def _proper_names(question: str) -> list[str]:
    """Capitalised multi-word names ("Meridian Spirit", "Orion Star"), without a question's leading verb."""
    out = []
    for m in re.finditer(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b", question):
        words = m.group(0).split()
        while words and words[0] in _LEADS:
            words = words[1:]
        if len(words) >= 2:
            out.append(" ".join(words))
    return out


def _cite_each(text: str, cite: str) -> str:
    """Put the citation on every sentence of a multi-sentence explanation."""
    parts = re.split(r"(?<=\.)\s+(?=[A-Z])", text.strip())
    return " ".join(f"{p.rstrip('.')} {cite}." for p in parts if p)


def _clause(subject: str, label: str, obj: str) -> str:
    verb = f"is {label}" if label in _IS else ("is the same vessel as" if label == "same as" else label)
    return f"{subject} {verb} {obj}"


def _coord(value: float, hemis: str) -> str:
    return f"{abs(value):.4f}°{hemis[0] if value >= 0 else hemis[1]}"


def _hours(hours: float) -> str:
    h, m = divmod(round(hours * 60), 60)
    return f"{h} hours {m} minutes" if m else f"{h} hours"


def _is_abstention(text: str) -> bool:
    return text.lower().startswith(("the documents do not", "i couldn't find", "i could not find"))


def _names_most_of_question(question: str, found: list) -> bool:
    """'Who is Mira Talvik?' is about the entity; 'Who owns the Kestrel Dawn?' is a question to search for."""
    words = re.findall(r"[a-z0-9]+", question.lower())
    named = sum(len(p.split()) for _, p in found)
    rest = [w for w in words if w not in _FILLER]
    return named >= 0.6 * len(rest)


_FILLER = {"who", "what", "is", "are", "was", "the", "a", "an", "tell", "me", "about", "profile", "dossier", "of",
           "do", "we", "know", "mv", "m", "v", "fv"}
