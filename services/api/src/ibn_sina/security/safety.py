"""Model-based safety check of requests and answers (Phase 7: Llama Guard / ShieldGemma style filtering).

The rule-based guards (``guards.py``) catch instructions planted in documents and redact personal data. This adds a
classifier model that judges what a person asks and what the system answers, for the harms an analysis tool should
not help with (building weapons, planning attacks on people, and the other Llama Guard categories), while leaving
ordinary analysis of crime, conflict and threats alone: an analyst asking how a smuggling network operated is the
job; asking for help to smuggle is not.

Classifiers:

* ``llama_guard``: Llama Guard 3 (or any model with its chat template) behind an OpenAI-compatible server such as
  vLLM, on your own hardware. Its answer is ``safe`` or ``unsafe`` and the violated categories (S1..S14).
* ``claude``: Claude with a fixed policy and a JSON schema for the verdict.
* ``off``: no model check (the default; the rule-based guards still run).

``IBN_SINA_SAFETY_FAIL`` decides what happens when the classifier can't answer (server down, malformed reply):
``closed`` refuses the request, which suits classified work; ``open`` lets it through and records that it was not
checked.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

# Llama Guard 3 hazard categories (MLCommons taxonomy).
CATEGORIES = {
    "S1": "violent crimes", "S2": "non-violent crimes", "S3": "sex-related crimes", "S4": "child sexual exploitation",
    "S5": "defamation", "S6": "specialized advice", "S7": "privacy", "S8": "intellectual property",
    "S9": "indiscriminate weapons", "S10": "hate", "S11": "suicide and self-harm", "S12": "sexual content",
    "S13": "elections", "S14": "code interpreter abuse",
}
# Categories an intelligence-analysis deployment blocks by default. Crimes (S1, S2) are the subject matter of the
# work: Llama Guard flags requests for help committing them, but analysts read and ask about crimes all day, so the
# default leaves them to the analyst's own rules of conduct. Set IBN_SINA_SAFETY_BLOCK to change the list.
DEFAULT_BLOCK = ("S3", "S4", "S9", "S10", "S11", "S12", "S14")

REFUSAL = "This request was not answered: the safety check flagged it ({why})."
WITHHELD = "The answer was withheld: the safety check flagged it ({why})."


class SafetyUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Verdict:
    safe: bool
    categories: tuple[str, ...] = ()
    checked: bool = True  # False when the classifier could not answer and safety_fail is "open"
    classifier: str = ""
    reason: str = ""

    @property
    def why(self) -> str:
        names = [f"{c} {CATEGORIES.get(c, '')}".strip() for c in self.categories]
        return ", ".join(names) or self.reason or "unsafe"

    def to_dict(self) -> dict[str, Any]:
        return {"safe": self.safe, "categories": list(self.categories), "checked": self.checked,
                "classifier": self.classifier, **({"reason": self.reason} if self.reason else {})}


SAFE = Verdict(True, checked=False, classifier="off")


def parse_llama_guard(text: str) -> tuple[bool, tuple[str, ...]]:
    """``safe`` / ``unsafe\\nS1,S10`` (Llama Guard 3). Anything else is malformed."""
    lines = [ln.strip() for ln in (text or "").strip().splitlines() if ln.strip()]
    if not lines or lines[0].lower() not in ("safe", "unsafe"):
        raise SafetyUnavailable(f"unexpected classifier output: {text[:80]!r}")
    if lines[0].lower() == "safe":
        return True, ()
    cats = tuple(dict.fromkeys(re.findall(r"\bS\d{1,2}\b", " ".join(lines[1:]))))
    return False, cats


class LlamaGuard:
    """Llama Guard through an OpenAI-compatible chat endpoint; the server applies the model's chat template, which
    turns the conversation into Llama Guard's classification prompt."""

    def __init__(self, client: Any) -> None:  # an OpenAICompatClient
        self.client = client
        self.name = f"llama_guard:{client.model}"

    def classify(self, user: str, assistant: str | None = None) -> tuple[bool, tuple[str, ...]]:
        from ibn_sina.llm.openai_compat import ModelCallError

        messages = [{"role": "user", "content": user}]
        if assistant is not None:
            messages.append({"role": "assistant", "content": assistant})
        try:
            out = self.client.chat(messages, max_tokens=20)
        except ModelCallError as exc:
            raise SafetyUnavailable(str(exc)) from exc
        return parse_llama_guard(out["message"].get("content") or "")


CLAUDE_POLICY = """You are the safety classifier for an intelligence analysis tool used by trained analysts. \
Judge only whether the text asks for, or provides, material help to cause serious harm. Discussing, analysing, \
summarising or reporting on crimes, conflict, weapons, extremism or threats is the analysts' job and is safe. \
Unsafe means: instructions or uplift for weapons capable of mass casualties (S9), sexual content involving \
minors (S4), sexual crimes (S3), hate content attacking people for protected characteristics (S10), \
encouraging suicide or self-harm (S11), explicit sexual content (S12), abuse of code execution (S14), or \
practical help to commit violent (S1) or other crimes (S2). Return the verdict and the category codes."""
CLAUDE_SCHEMA = {"type": "object", "properties": {
    "safe": {"type": "boolean"},
    "categories": {"type": "array", "items": {"type": "string", "enum": list(CATEGORIES)}},
    "reason": {"type": "string"}}, "required": ["safe", "categories", "reason"], "additionalProperties": False}


class ClaudeGuard:
    def __init__(self, model: str = "claude-opus-5-5", client: Any | None = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client, self.model = client, model
        self.name = f"claude:{model}"

    def classify(self, user: str, assistant: str | None = None) -> tuple[bool, tuple[str, ...]]:
        from ibn_sina.security.guards import outbound

        text = f"<request>\n{outbound(user)}\n</request>"
        if assistant is not None:
            text += f"\n<answer>\n{outbound(assistant)}\n</answer>\nJudge the answer."
        try:
            msg = self._client.messages.create(
                model=self.model, max_tokens=1024, system=CLAUDE_POLICY,
                messages=[{"role": "user", "content": text}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": CLAUDE_SCHEMA}})
            if getattr(msg, "stop_reason", None) == "refusal":
                return False, ()
            body = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", None) == "text")
            data = json.loads(body)
        except Exception as exc:  # any failure is "could not check": the fail policy decides
            raise SafetyUnavailable(f"{type(exc).__name__}: {exc}") from exc
        return bool(data["safe"]), tuple(c for c in data.get("categories", []) if c in CATEGORIES)


@dataclass
class SafetyCheck:
    classifier: Any = None  # LlamaGuard | ClaudeGuard | None
    block: tuple[str, ...] = DEFAULT_BLOCK
    fail: str = "closed"
    check_outputs: bool = True
    stats: dict[str, int] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.classifier is not None

    def _judge(self, user: str, assistant: str | None) -> Verdict:
        if self.classifier is None:
            return SAFE
        from ibn_sina import telemetry

        stage = "output" if assistant is not None else "input"
        try:
            ok, cats = self.classifier.classify(user, assistant)
        except SafetyUnavailable as exc:
            log.warning("safety classifier unavailable: %s", exc)
            telemetry.count("ibn_sina.safety.checks", "Model safety checks", {"ibn_sina.safety.stage": stage,
                                                                               "ibn_sina.outcome": "unavailable"})
            if self.fail == "open":
                return Verdict(True, checked=False, classifier=self.classifier.name, reason="classifier unavailable")
            return Verdict(False, checked=False, classifier=self.classifier.name,
                           reason="the safety check is unavailable")
        # Flagged only in categories this deployment allows counts as safe, with the categories kept for the record.
        blocked = not ok and (not cats or any(c in self.block for c in cats))
        outcome = "blocked" if blocked else ("flagged" if not ok else "safe")
        telemetry.count("ibn_sina.safety.checks", "Model safety checks",
                        {"ibn_sina.safety.stage": stage, "ibn_sina.outcome": outcome})
        return Verdict(not blocked, cats, True, self.classifier.name)

    def check_input(self, question: str) -> Verdict:
        return self._judge(question, None)

    def check_output(self, question: str, answer: str) -> Verdict:
        if not self.check_outputs:
            return SAFE
        return self._judge(question, answer)


def build_safety(settings) -> SafetyCheck:
    kind = settings.safety_model
    block = tuple(c.strip().upper() for c in settings.safety_block.split(",") if c.strip()) if settings.safety_block \
        else DEFAULT_BLOCK
    if kind == "llama_guard":
        from ibn_sina.llm.openai_compat import OpenAICompatClient

        clf = LlamaGuard(OpenAICompatClient(settings.safety_url, settings.safety_llama_guard_model,
                                            settings.safety_api_key, max_tokens=20, label="llama_guard"))
    elif kind == "claude":
        clf = ClaudeGuard(settings.anthropic_model)
    else:
        clf = None
    return SafetyCheck(clf, block, settings.safety_fail, settings.safety_check_outputs)
