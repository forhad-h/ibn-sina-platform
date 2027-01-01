"""Model-graded quality tests: a judge model reads each answer beside the passages it cited and grades it.

The judge-free metrics in ``ibn_sina.eval`` check that the right documents were retrieved and that key facts
appear. They can't tell whether every sentence of a written answer is backed by its sources, or whether a citation
actually supports the sentence it is attached to. This harness asks a judge for that, claim by claim, and scores
the answers from the judge's structured verdicts (the judge never picks a number itself):

* ``faithfulness``     - share of the answer's claims that the passages support (RAGAS faithfulness)
* ``citation_support`` - share of [n] citations whose passage supports the sentence they are attached to
* ``relevance``        - does the answer address the question (full 1, partial 0.5, none 0)
* ``correctness``      - agreement with the reference facts, for answerable questions (yes 1, partial 0.5, no 0)

Judges: ``claude`` (structured output), ``local`` (an OpenAI-compatible server such as vLLM serving Llama 3.3 70B,
with guided JSON, for air-gapped sites) and ``lexical``, a deterministic stand-in with no model that CI runs on
every change so the harness itself is tested. A judge is only trusted once it agrees with human labels:
``calibrate`` grades a hand-labelled set of good and deliberately broken answers
(eval/datasets/judge-calibration.jsonl) and reports how often the judge's verdicts match the labels.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

METRICS = ("faithfulness", "citation_support", "relevance", "correctness")
SCALE = {"full": 1.0, "partial": 0.5, "none": 0.0, "yes": 1.0, "no": 0.0}

VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "claims": {"type": "array", "items": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "supported": {"type": "boolean"},
                           "sources": {"type": "array", "items": {"type": "integer"}}},
            "required": ["text", "supported", "sources"], "additionalProperties": False}},
        "citations": {"type": "array", "items": {
            "type": "object",
            "properties": {"marker": {"type": "integer"}, "supports": {"type": "boolean"}},
            "required": ["marker", "supports"], "additionalProperties": False}},
        "relevance": {"type": "string", "enum": ["full", "partial", "none"]},
        "correct": {"type": "string", "enum": ["yes", "partial", "no"]},
        "notes": {"type": "string"},
    },
    "required": ["claims", "citations", "relevance", "correct", "notes"],
    "additionalProperties": False,
}

JUDGE_POLICY = """You grade answers written by an intelligence-analysis assistant. You get the analyst's question, \
the numbered source passages the answer could use, the answer (its [n] markers point at those passages) and, when \
known, reference facts a correct answer contains.

1. Split the answer into its factual claims (one per checkable statement; skip phrasing such as "According to the \
sources"). For each, decide whether the passages support it. Supported means a passage states it or it follows \
directly; a claim that adds a number, name, date or condition the passages don't give is not supported, even if \
it sounds plausible. List the passage numbers that support it.
2. For each [n] marker in the answer, decide whether passage n supports the sentence the marker is attached to.
3. relevance: "full" if the answer addresses what was asked, "partial" if only part of it, "none" if not.
4. correct: compare with the reference facts: "yes" if the answer states all of them, "partial" if some, "no" if \
none or it contradicts them. With no reference facts, judge from the passages. An answer that declines because the \
sources don't cover the question is "yes" when they really don't.
Grade only against the passages, not your own knowledge. Keep notes to one sentence."""


class JudgeError(RuntimeError):
    pass


@dataclass
class Case:
    """One answer to grade."""

    id: str
    question: str
    answer: str
    passages: dict[int, str]  # marker -> passage text
    facts: list[str] = field(default_factory=list)
    answerable: bool = True
    labels: dict[str, Any] = field(default_factory=dict)  # human labels, for calibration


@dataclass
class Graded:
    id: str
    question: str
    answer: str
    scores: dict[str, float | None]
    verdict: dict[str, Any]
    labels: dict[str, Any] = field(default_factory=dict)
    agreement: dict[str, bool] = field(default_factory=dict)


@dataclass
class JudgedReport:
    suite: str
    judge: str
    total: int
    metrics: dict[str, float]
    results: list[Graded]
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"suite": self.suite, "judge": self.judge, "total": self.total, "metrics": self.metrics,
                "errors": self.errors, "results": [asdict(r) for r in self.results]}

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{name} {self.metrics.get(name, 0.0):.3f} < {minimum:.3f}"
                for name, minimum in thresholds.items() if self.metrics.get(name, 0.0) < minimum]


def prompt(case: Case) -> str:
    from ibn_sina.security.guards import outbound

    passages = "\n\n".join(f"[{n}] {outbound(text)}" for n, text in sorted(case.passages.items()))
    facts = "\n".join(f"- {f}" for f in case.facts) if case.facts else "(none given)"
    return (f"<question>\n{outbound(case.question)}\n</question>\n\n<passages>\n{passages or '(none)'}\n</passages>"
            f"\n\n<answer>\n{outbound(case.answer)}\n</answer>\n\n<reference_facts>\n{facts}\n</reference_facts>")


def _check(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not all(k in data for k in ("claims", "citations", "relevance", "correct")):
        raise JudgeError("the judge's verdict is missing fields")
    if data["relevance"] not in ("full", "partial", "none") or data["correct"] not in ("yes", "partial", "no"):
        raise JudgeError("the judge's verdict has values outside the scale")
    return data


class ClaudeJudge:
    def __init__(self, model: str, client: Any | None = None, effort: str = "medium") -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client, self.model, self.effort = client, model, effort
        self.name = f"claude:{model}"

    def grade(self, case: Case) -> dict[str, Any]:
        try:
            msg = self._client.messages.create(
                model=self.model, max_tokens=8000, system=JUDGE_POLICY,
                messages=[{"role": "user", "content": prompt(case)}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": VERDICT_SCHEMA}})
        except Exception as exc:
            raise JudgeError(f"{type(exc).__name__}: {exc}") from exc
        if getattr(msg, "stop_reason", None) in ("refusal", "max_tokens"):
            raise JudgeError(f"the judge stopped ({msg.stop_reason})")
        body = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", None) == "text")
        try:
            return _check(json.loads(body))
        except json.JSONDecodeError as exc:
            raise JudgeError("the judge's verdict is not JSON") from exc


def verdict_from(text: str) -> dict[str, Any]:
    """The verdict object in what the judge wrote, which may be fenced or have a sentence around it.

    Guided decoding returns the object alone, but not every OpenAI-compatible server has it, and a server
    without it answers in whatever shape the model likes.
    """
    text = (text or "").strip()
    if text.startswith("```"):  # ```json ... ```
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    try:
        return _check(json.loads(text))
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise JudgeError("the judge's verdict is not JSON")
    try:
        return _check(json.loads(text[start:end + 1]))
    except json.JSONDecodeError as exc:
        raise JudgeError("the judge's verdict is not JSON") from exc


class LocalJudge:
    """A judge on an OpenAI-compatible server (vLLM), kept inside the schema by guided decoding where the server
    has it. A server that refuses a JSON schema is asked again without one, and its answer is read leniently."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._guided = True
        self.name = f"local:{client.model}"

    def grade(self, case: Case) -> dict[str, Any]:
        from ibn_sina.llm.openai_compat import ModelCallError

        messages = [{"role": "system", "content": JUDGE_POLICY}, {"role": "user", "content": prompt(case)}]
        try:
            out = self._ask(messages)
        except ModelCallError as exc:
            if not (self._guided and _refuses_schema(exc)):
                raise JudgeError(str(exc)) from exc
            log.warning("the judge's server does not take a JSON schema (%s); asking without one", exc)
            self._guided = False
            try:
                out = self._ask(messages)
            except ModelCallError as retry:
                raise JudgeError(str(retry)) from retry
        return verdict_from(out["message"].get("content") or "")

    def _ask(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        schema = ("answer_grade", VERDICT_SCHEMA) if self._guided else None
        return self._client.chat(messages, schema=schema, max_tokens=4000)


def _refuses_schema(exc: Exception) -> bool:
    """A server that has no guided decoding says so with a 400 naming the field."""
    text = str(exc).lower()
    return "response_format" in text or "json_schema" in text or "guided" in text


_WORD = re.compile(r"[a-z0-9][a-z0-9,.\-/]*[a-z0-9]|[a-z0-9]")
_NUMBER = re.compile(r"\d")
_STOP_WORDS = """
a an the of to in on at for by with from as is are was were be been being it its this that these those
and or but not no if then than so such can may must shall should will would has have had do does did
which who whom whose what when where how why there their they them he she his her we our you your i
also any all each every more most other some into out over under about after before between per up down
only own same very just one"""
_STOP = frozenset(_STOP_WORDS.split())
_CITE = re.compile(r"\[(\d+)\]")


def _terms(text: str) -> set[str]:
    words = {w.strip(".,") for w in _WORD.findall(text.lower())}
    return {w for w in words if w and w not in _STOP}


def _supported(claim: str, source: str) -> bool:
    terms, src = _terms(claim), _terms(source)
    if not terms:
        return True
    numbers = {t for t in terms if _NUMBER.search(t)}
    if any(n not in src for n in numbers):  # a number the source doesn't give is not supported
        return False
    return len(terms & src) / len(terms) >= 0.6


def _sentences(text: str) -> list[str]:
    # A marker written after the full stop ("... Area. [1]") belongs to the sentence before it.
    text = re.sub(r"([.!?])((?:\s*\[\d+\])+)", lambda m: f"{m.group(2).strip()}{m.group(1)}", text)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z\"'(\[])|\n+", text.strip())
    return [p.strip() for p in parts if len(_terms(_CITE.sub("", p))) >= 2]


class LexicalJudge:
    """A deterministic stand-in with no model: a claim is supported when the passages it cites (or, uncited, any
    passage) contain its numbers and most of its words. It misses paraphrase and catches only crude errors; CI
    runs it so the harness, the scoring and the gates are exercised on every change."""

    name = "lexical"

    def grade(self, case: Case) -> dict[str, Any]:
        claims, citations = [], []
        declined = re.search(r"\b(do not|don't|cannot|can't|could not|no) (cover|contain|say|answer|find|"
                             r"information|mention)", case.answer.lower()) is not None
        for sentence in _sentences(case.answer):
            markers = [int(m) for m in _CITE.findall(sentence) if int(m) in case.passages]
            bare = _CITE.sub("", sentence)
            sources = [n for n in (markers or list(case.passages)) if _supported(bare, case.passages[n])]
            if not sources and markers:  # the claim may still be backed by a passage it didn't cite
                sources = [n for n in case.passages if _supported(bare, case.passages[n])]
            claims.append({"text": bare.strip(), "supported": bool(sources) or declined, "sources": sources})
            for m in markers:
                citations.append({"marker": m, "supports": _supported(bare, case.passages[m])})
        q, a = _terms(case.question), _terms(_CITE.sub("", case.answer))
        overlap = len(q & a) / len(q) if q else 1.0
        relevance = "full" if overlap >= 0.3 or declined else ("partial" if overlap >= 0.15 else "none")
        if case.facts:
            found = sum(f.lower() in case.answer.lower() for f in case.facts)
            correct = "yes" if found == len(case.facts) else ("partial" if found else "no")
        else:
            correct = "yes" if (declined != case.answerable) else "no"
        return {"claims": claims, "citations": citations, "relevance": relevance, "correct": correct,
                "notes": "lexical overlap stand-in"}


def score(case: Case, verdict: dict[str, Any]) -> dict[str, float | None]:
    claims, cites = verdict.get("claims") or [], verdict.get("citations") or []
    return {
        "faithfulness": (sum(bool(c.get("supported")) for c in claims) / len(claims)) if claims else None,
        "citation_support": (sum(bool(c.get("supports")) for c in cites) / len(cites)) if cites else None,
        "relevance": SCALE[verdict["relevance"]],
        "correctness": SCALE[verdict["correct"]] if case.answerable else None,
    }


def _agree(scores: dict[str, float | None], labels: dict[str, Any]) -> dict[str, bool]:
    """Labels are booleans (faithful, citations_ok, relevant, correct): a score of 1 means yes, below 1 means no."""
    pairs = {"faithful": "faithfulness", "citations_ok": "citation_support", "relevant": "relevance",
             "correct": "correctness"}
    out = {}
    for label, metric in pairs.items():
        if label in labels and scores.get(metric) is not None:
            out[label] = (scores[metric] >= 0.999) == bool(labels[label])
    return out


def grade_cases(judge: Any, cases: list[Case], suite: str) -> JudgedReport:
    results, errors = [], []
    for case in cases:
        try:
            verdict = judge.grade(case)
        except JudgeError as exc:
            errors.append(f"{case.id}: {exc}")
            continue
        scores = score(case, verdict)
        results.append(Graded(case.id, case.question, case.answer, scores, verdict, case.labels,
                              _agree(scores, case.labels)))
    metrics: dict[str, float] = {}
    for name in METRICS:
        values = [r.scores[name] for r in results if r.scores.get(name) is not None]
        metrics[name] = round(sum(values) / len(values), 4) if values else 0.0
    checks = [ok for r in results for ok in r.agreement.values()]
    if checks:
        metrics["judge_agreement"] = round(sum(checks) / len(checks), 4)
    metrics["graded"] = round(len(results) / len(cases), 4) if cases else 0.0
    return JudgedReport(suite, judge.name, len(cases), metrics, results, errors)


def load_calibration(path: str | Path) -> list[Case]:
    cases = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        raw = json.loads(line)
        cases.append(Case(id=raw.get("id") or f"c{n}", question=raw["question"], answer=raw["answer"],
                          passages={int(k): v for k, v in raw["passages"].items()}, facts=raw.get("facts", []),
                          answerable=raw.get("answerable", True), labels=raw.get("labels", {})))
    return cases


def calibrate(judge: Any, path: str | Path) -> JudgedReport:
    return grade_cases(judge, load_calibration(path), "calibration")


def cases_from_pipeline(pipeline: Any, examples: list[Any], top_k: int | None = None) -> list[Case]:
    """Runs each question through chat and turns the answer and its passages into a case to grade."""
    cases = []
    for ex in examples:
        answer = pipeline.ask(ex.question, top_k=top_k, persist=False)
        by_chunk = {p.chunk.id: p.chunk.content for p in answer.passages}
        passages = {c.marker: by_chunk.get(c.chunk_id, c.snippet) for c in answer.citations}
        if not passages:  # uncited answers are graded against everything retrieved
            passages = {i: p.chunk.content for i, p in enumerate(answer.passages, 1)}
        cases.append(Case(ex.id, ex.question, answer.text, passages, ex.facts, ex.answerable))
    return cases


def cases_from_agent(agent: Any, examples: list[Any]) -> list[Case]:
    """The research assistant's answers, graded against the sources its tools returned."""
    cases = []
    for ex in examples:
        ex = ex if isinstance(ex, dict) else vars(ex)
        result = agent.run(ex["question"], persist=False)
        passages = {s.n: s.text for s in result.sources}
        cases.append(Case(ex["id"], ex["question"], result.text, passages, ex.get("facts") or [],
                          ex.get("answerable", True)))
    return cases


def build_judge(kind: str, settings: Any) -> Any:
    if kind == "claude":
        if getattr(settings, "air_gap", False):
            raise ValueError("air-gap mode: use --judge local (a model on your own server), not the Anthropic API")
        return ClaudeJudge(settings.judge_model or settings.anthropic_model)
    if kind == "local":
        from ibn_sina.llm.openai_compat import OpenAICompatClient

        return LocalJudge(OpenAICompatClient(settings.judge_url or settings.vllm_url,
                                             settings.judge_model or settings.vllm_model,
                                             settings.vllm_api_key, label="judge"))
    if kind == "lexical":
        return LexicalJudge()
    raise ValueError(f"unknown judge {kind!r} (claude, local or lexical)")
