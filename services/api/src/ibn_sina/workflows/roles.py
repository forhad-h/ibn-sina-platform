"""The workflow's roles. Each role is a small function of the run's state, so the offline version (rules and
templates, no model) and the Claude version (one structured call per role) are interchangeable.

Planner (plan, reflect) - Researcher (the Phase 2 research assistant) - Analyst (assess, propose) - Critic
(critique) - Editor (revise) - Brief Writer (in ``coa.py``). Whatever writes the courses of action, the Critic's
deterministic checks always run: every factual statement must cite sources that exist and contain its numbers.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from ibn_sina.agent.tools import Source
from ibn_sina.agent.verify import verify
from ibn_sina.security.guards import outbound
from ibn_sina.text import sentences

log = logging.getLogger(__name__)

BOILERPLATE = re.compile(r"\b(?:analy[sz]e|assess|evaluate|recommend(?:ation)?s?|courses?\s+of\s+action|coas?|the|"
                         r"situation|what\s+(?:should\s+we|to)\s+do|and|a|an|of|on|for|please|give|me|options?|around|"
                         r"involving|about)\b", re.I)
_MARK = re.compile(r"\[(\d+)\]")


def statement(text: str, citations: list[int], kind: str = "fact") -> dict[str, Any]:
    return {"text": text.strip(), "citations": citations, "kind": kind}


def split_cited(answer: str) -> list[dict[str, Any]]:
    """An answer's sentences, each with the [n] markers it carries."""
    out = []
    for sent in sentences(answer):
        refs = [int(n) for n in _MARK.findall(sent)]
        body = re.sub(r"\s+([.,;:])", r"\1", _MARK.sub("", sent)).strip()
        if body:
            out.append(statement(body, list(dict.fromkeys(refs)), "fact" if refs else "judgement"))
    return out


# ------------------------------------------------------------------------------------------------------------
# COA templates for the offline Analyst. Each is offered when the evidence mentions it (or always, for
# monitoring); its rationale is the source sentences that matched, cited, and its risks are marked as judgement.

COA_TEMPLATES: list[dict[str, Any]] = [
    {"key": "monitor", "title": "Monitor and collect",
     "summary": "Keep {subject} under watch and confirm what happened before acting.",
     "actions": ["Task a patrol or aerial sighting of {subject}", "Watch its position reports for further gaps",
                 "Collect port, cargo and crew records for the period"],
     "keywords": ["radar", "tracked", "resumed", "stopped transmitting", "went silent", "stopped reporting",
                  "patrol-boat sighting", "aerial or patrol"],
     "always": True,
     "risks": ["Waiting may let a transfer or a departure finish before it is confirmed."]},
    {"key": "verify", "title": "Verify the position data",
     "summary": "Treat {subject}'s suspect reports as possible spoofing and confirm its real track before acting on "
                "them.",
     "actions": ["Cross-check the suspect reports against radar, satellite AIS and visual sightings",
                 "Contact the master about the reported positions",
                 "Hold the vessel as dark until an analyst clears the reports"],
     "keywords": ["spoof", "cross-check", "treated as dark until", "jumps by more than", "position jump"],
     "needs": {"position_jump"},
     "risks": ["A faulty transponder looks the same as deliberate spoofing; acting on either without confirmation "
               "risks a wrong accusation."]},
    {"key": "enforce", "title": "Enforce the reporting rules",
     "summary": "Treat the reporting gap as a breach of the vessel reporting policy and apply its penalty.",
     "actions": ["Open an incident record", "Issue the fine the policy sets for the breach",
                 "Inspect the vessel at its next port of call"],
     "keywords": ["fine", "breach", "inspection", "penalt", "ban from", "must keep ais"],
     "needs": {"dark", "coordinated_dark", "gap"},
     "risks": ["A breach finding needs the gap shown to be inside the Reporting Area and without a safety reason "
               "reported on VHF."]},
    {"key": "escalate", "title": "Escalate and share",
     "summary": "Refer the case and share it so {subject} and its owner are watched beyond one authority.",
     "actions": ["Refer the case to the Port State Control desk and the Harbour Board",
                 "Add or update the watchlist entry", "Share the assessment with partner agencies"],
     "keywords": ["watchlist", "referred", "referral", "port state control", "listed on", "sanction"],
     "needs": {"dark", "coordinated_dark", "gap", "position_jump", "encounter", "subject"},
     "risks": ["Sharing early can alert the owner and reveal how the activity was detected."]},
]

DARK_RULE = re.compile(r"no ais position from it for more than (\d+(?:\.\d+)?) hours", re.I)


class OfflineRoles:
    name = "rules-v1"

    def __init__(self, entities) -> None:
        self.entities = entities

    # Planner --------------------------------------------------------------------------------------------------
    def plan(self, question: str) -> tuple[list[str], dict[str, Any]]:
        found = self.entities.find_in_text(question)
        from ibn_sina.agent.runners import _proper_names

        vehicles = [e for e, _ in found if e.entity_type in ("vessel", "aircraft")]
        others = [e for e, _ in found if e.entity_type in ("organization", "person")]
        known = {e.canonical_name.lower() for e, _ in found} | {p.lower() for _, p in found}
        unknown = [n for n in _proper_names(question) if n.lower() not in known]
        subs: list[str] = []
        if vehicles:
            v = vehicles[0].canonical_name
            subs += [f"Who owns, operates and commands the {v}?", f"Did the {v} do anything unusual?",
                     f"Where was the {v} last seen?"]
        elif unknown:
            subs.append(f"Did the {unknown[0]} do anything unusual?")
        for e in others[:2]:
            subs.append(f"Who is {e.canonical_name}?")
        if not vehicles and not unknown:
            subs.append("Show me any odd vessel behaviour")
        topic = " ".join(BOILERPLATE.sub(" ", question).split()).strip(" ?.,")
        if topic and len(topic.split()) >= 2 and not vehicles:
            subs.append(f"What do the documents say about {topic}?")
        subject = vehicles[0].canonical_name if vehicles else unknown[0] if unknown else "the vessels involved"
        return subs, {"subject": subject, "entities": [e.canonical_name for e, _ in found]}

    def reflect(self, findings: list[dict[str, Any]], asked: list[str]) -> list[str]:
        """Follow-up questions the first findings call for (plan, execute, reflect)."""
        kinds = {k for f in findings for k in f.get("signals", [])}
        follow: list[str] = []
        if kinds & {"dark", "coordinated_dark", "gap"}:
            follow += ["How long can a vessel go without AIS before it counts as a dark vessel?",
                       "What are the penalties for breaching the AIS requirements?",
                       "What must the Watch Officer do when a vessel is classified as dark?"]
        if "position_jump" in kinds:
            follow.append("How are possible spoofing cases handled?")
        for f in findings:
            for org in f.get("owners", []):
                follow.append(f"Is {org} on the watchlist?")
        return [q for q in dict.fromkeys(follow) if q not in asked][:5]

    # Analyst --------------------------------------------------------------------------------------------------
    def assess(self, question: str, findings: list[dict[str, Any]], sources: list[dict[str, Any]]
               ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for f in findings:
            if f["abstained"]:
                continue
            for s in split_cited(f["answer"])[:3]:
                if s["kind"] == "fact" and not s["text"].startswith(("It ", "Its ")) \
                        and not any(_similar(s["text"], o["text"]) for o in out):
                    out.append(s)
        return out[:12]

    def propose(self, question: str, findings: list[dict[str, Any]], sources: list[dict[str, Any]],
                context: dict[str, Any]) -> list[dict[str, Any]]:
        subject = context.get("subject") or "the vessels involved"
        signals = {k for f in findings for k in f.get("signals", [])}
        about = [n.lower() for n in [context.get("subject"), *context.get("entities", [])] if n]
        if about and any(a in f["answer"].lower() for f in findings if not f["abstained"] for a in about):
            signals.add("subject")
        coas = []
        for t in COA_TEMPLATES:
            if t.get("needs") and not (t["needs"] & signals):
                continue  # e.g. no reporting gap was found, so there is nothing to enforce
            rationale = _matching_sentences(sources, t["keywords"], limit=3, prefer=about)
            if not rationale and not t.get("always"):
                continue
            if t["key"] == "monitor":
                lead = next((s for f in findings if not f["abstained"] for s in split_cited(f["answer"])
                             if s["kind"] == "fact" and any(w in s["text"].lower() for w in
                                                            ("silent", "no position", "stopped", "together", "spoofed",
                                                            "stayed within", "jumped"))),
                            None)
                if lead and lead["text"].lower() not in {r["text"].lower() for r in rationale}:
                    rationale = [lead, *rationale][:3]
            coas.append({
                "id": f"COA-{len(coas) + 1}", "key": t["key"], "title": t["title"],
                "summary": t["summary"].format(subject=subject),
                "actions": [a.format(subject=subject) for a in t["actions"]],
                "rationale": rationale,
                "risks": [statement(r, [], "judgement") for r in t["risks"]],
            })
        return coas

    # Critic (model-free judgement checks; the citation checks are in ``deterministic_checks``) -----------------
    def critique(self, assessment, coas, findings, sources, context=None) -> list[dict[str, Any]]:
        issues: list[dict[str, Any]] = []
        subject = (context or {}).get("subject")
        if subject and subject != "the vessels involved" and not any(
                subject.lower() in f["answer"].lower() for f in findings if not f["abstained"]):
            for c in coas:
                issues.append({"target": c["id"], "severity": "blocking",
                               "text": f"Nothing in the research is about {subject}: this option rests on general "
                                       f"rules and other vessels' activity, not on evidence about {subject}."})
        rule = next((float(m.group(1)) for s in sources for m in [DARK_RULE.search(s["text"])] if m), None)
        gaps = [h for f in findings for h in f.get("gap_hours", [])]
        if rule is not None and gaps and max(gaps) <= rule:
            for c in coas:
                if c.get("key") == "enforce":
                    issues.append({"target": c["id"], "severity": "warning",
                                   "text": f"The longest recorded gap ({max(gaps):.1f} hours) is under the policy's "
                                           f"{rule:g}-hour dark-vessel threshold, so the dark-vessel procedure may "
                                           f"not apply; the case rests on the duty to transmit continuously."})
        return issues


def _similar(a: str, b: str, threshold: float = 0.7) -> bool:
    """Near-duplicate sentences (word overlap), so the same fact found twice is stated once."""
    wa, wb = set(re.findall(r"\w+", a.lower())), set(re.findall(r"\w+", b.lower()))
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= threshold


def _matching_sentences(sources: list[dict[str, Any]], keywords: list[str], limit: int,
                        prefer: list[str] | None = None) -> list[dict[str, Any]]:
    """Source sentences that mention a keyword; those naming the subject (``prefer``) first."""
    hits = _keyword_sentences(sources, keywords)
    if prefer:
        hits.sort(key=lambda s: not any(p in s["text"].lower() for p in prefer))
    return hits[:limit]


def _keyword_sentences(sources: list[dict[str, Any]], keywords: list[str]) -> list[dict[str, Any]]:
    out, seen = [], set()
    for s in sources:
        if s["kind"] not in ("passage", "fact", "relation"):
            continue
        body = " ".join(ln for ln in s["text"].splitlines() if ln.strip() and not ln.lstrip().startswith("#"))
        for sent in sentences(body):
            low = sent.lower()
            if sent.startswith(("It ", "Its ", "This ", "They ")):  # out of context once quoted alone
                continue
            if any(k in low for k in keywords) and low not in seen:
                seen.add(low)
                out.append(statement(sent, [s["n"]]))
    return out


def deterministic_checks(assessment, coas, findings, sources) -> list[dict[str, Any]]:
    """Checks that hold whoever wrote the analysis: citations exist, numbers are in the cited sources, every
    course of action rests on evidence, and research gaps are visible."""
    objs = [Source(n=s["n"], kind=s["kind"], title=s["title"], text=s["text"]) for s in sources]
    issues: list[dict[str, Any]] = []

    def check(stmt, target):
        if stmt["kind"] != "fact":
            return
        if not stmt["citations"]:
            issues.append({"target": target, "severity": "blocking", "statement": stmt["text"],
                           "text": f"States a fact without a source: \"{stmt['text']}\""})
            return
        text = stmt["text"] + "".join(f" [{n}]" for n in stmt["citations"])
        _, rep = verify(text, objs, [])
        if rep["invalid_citations"]:
            issues.append({"target": target, "severity": "blocking", "statement": stmt["text"],
                           "text": f"Cites sources that don't exist ({rep['invalid_citations']}): "
                                   f"\"{stmt['text']}\""})
        for u in rep["unsupported_values"]:
            issues.append({"target": target, "severity": "blocking", "statement": stmt["text"],
                           "text": f"The value {u['value']} is not in the sources it cites: \"{stmt['text']}\""})

    for s in assessment:
        check(s, "assessment")
    for c in coas:
        for s in c["rationale"]:
            check(s, c["id"])
        facts = [s for s in c["rationale"] if s["kind"] == "fact" and s["citations"]]
        if not facts:
            issues.append({"target": c["id"], "severity": "blocking",
                           "text": f"{c['title']} rests on no cited evidence."})
        else:
            docs = {sources[n - 1].get("document_id") or sources[n - 1]["title"] for s in facts
                    for n in s["citations"] if 1 <= n <= len(sources)}
            if len(docs) == 1:
                issues.append({"target": c["id"], "severity": "warning",
                               "text": f"{c['title']} rests on a single source."})
    for f in findings:
        if f["abstained"]:
            issues.append({"target": "research", "severity": "note",
                           "text": f"No answer in the data for: {f['question']}"})
        for t in f.get("tools_failed", []):
            issues.append({"target": "research", "severity": "warning",
                           "text": f"The {t} tool failed while answering: {f['question']}"})
    return issues


# ------------------------------------------------------------------------------------------------------------
# Claude: one structured call per role. Inputs are the run's findings and numbered sources; outputs are checked
# by ``deterministic_checks`` like the offline ones.

_STMT = {"type": "object", "properties": {"text": {"type": "string"},
                                          "citations": {"type": "array", "items": {"type": "integer"}},
                                          "kind": {"type": "string", "enum": ["fact", "judgement"]}},
         "required": ["text", "citations", "kind"], "additionalProperties": False}
SCHEMAS = {
    "plan": {"type": "object", "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
             "required": ["questions"], "additionalProperties": False},
    "assess": {"type": "object", "properties": {"statements": {"type": "array", "items": _STMT}},
               "required": ["statements"], "additionalProperties": False},
    "propose": {"type": "object", "properties": {"coas": {"type": "array", "items": {
        "type": "object", "properties": {
            "title": {"type": "string"}, "summary": {"type": "string"},
            "actions": {"type": "array", "items": {"type": "string"}},
            "rationale": {"type": "array", "items": _STMT}, "risks": {"type": "array", "items": _STMT}},
        "required": ["title", "summary", "actions", "rationale", "risks"], "additionalProperties": False}}},
        "required": ["coas"], "additionalProperties": False},
    "critique": {"type": "object", "properties": {"issues": {"type": "array", "items": {
        "type": "object", "properties": {"target": {"type": "string"},
                                         "severity": {"type": "string", "enum": ["blocking", "warning", "note"]},
                                         "text": {"type": "string"}},
        "required": ["target", "severity", "text"], "additionalProperties": False}}},
        "required": ["issues"], "additionalProperties": False},
}
PROMPTS = {
    "plan": "You are the Planner on an intelligence analysis team. Break the analyst's request into 3 to 6 "
            "specific research questions that the research assistant can answer from documents, the entity graph, "
            "vessel and aircraft tracks and detected anomalies. Return only the questions.",
    "reflect": "You are the Planner. Given the first findings, list up to 4 follow-up research questions that "
               "would change the recommendation (rules that apply, penalties, owners, missing facts). Return an "
               "empty list when nothing more is needed.",
    "assess": "You are the Analyst. Write the situation assessment as short statements. Every factual statement "
              "cites the numbered sources that support it; analytic judgements have kind 'judgement' and no "
              "citations. Use only the findings and sources given.",
    "propose": "You are the Analyst. Propose 2 to 4 distinct courses of action for the decision maker. Each has "
               "concrete actions, a rationale of cited factual statements, and risks (judgements may be "
               "uncited). Do not invent facts or source numbers.",
    "critique": "You are the Critic. Challenge the assessment and courses of action: unsupported or overstated "
                "claims, missing information, rules or thresholds that cut against a course of action, and risks "
                "left out. target is 'assessment', 'research' or a course of action id such as 'COA-2'.",
}


class ClaudeRoles:
    def __init__(self, entities, model: str = "claude-opus-5-5", effort: str = "medium", max_tokens: int = 16000,
                 client: Any | None = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client = client
        self.model, self.effort, self.max_tokens = model, effort, max_tokens
        self.name = f"anthropic:{model}"
        self.offline = OfflineRoles(entities)

    def _ask(self, role: str, payload: dict[str, Any], schema_key: str) -> dict[str, Any]:
        with self._client.beta.messages.stream(
            model=self.model, max_tokens=self.max_tokens, system=PROMPTS[role],
            messages=[{"role": "user", "content": outbound(json.dumps(payload, ensure_ascii=False, default=str))}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": SCHEMAS[schema_key]}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        ) as stream:
            message = stream.get_final_message()
        if getattr(message, "stop_reason", None) in ("refusal", "max_tokens"):
            raise RuntimeError(f"the {role} model call stopped: {message.stop_reason}")
        text = "".join(getattr(b, "text", "") for b in message.content if getattr(b, "type", None) == "text")
        return json.loads(text)

    def plan(self, question):
        subs, context = self.offline.plan(question)
        try:
            qs = self._ask("plan", {"request": question, "entities": context["entities"]}, "plan")["questions"]
        except Exception as exc:  # a planning failure falls back to the rules, and the run says so
            log.warning("planner model failed: %s", exc)
            return subs, {**context, "planner_fallback": str(exc)}
        return [q for q in qs if q.strip()][:6] or subs, context

    def reflect(self, findings, asked):
        try:
            qs = self._ask("reflect", {"asked": asked, "findings": _brief(findings)}, "plan")["questions"]
        except Exception as exc:
            log.warning("reflect model failed: %s", exc)
            return self.offline.reflect(findings, asked)
        return [q for q in qs if q.strip() and q not in asked][:4]

    def assess(self, question, findings, sources):
        return [_clean(s) for s in self._ask("assess", {"request": question, "findings": _brief(findings),
                                                         "sources": _src(sources)}, "assess")["statements"]]

    def propose(self, question, findings, sources, context):
        raw = self._ask("propose", {"request": question, "findings": _brief(findings), "sources": _src(sources)},
                        "propose")["coas"]
        return [{"id": f"COA-{i}", "key": "model", "title": c["title"], "summary": c["summary"],
                 "actions": c["actions"], "rationale": [_clean(s) for s in c["rationale"]],
                 "risks": [_clean(s) for s in c["risks"]]} for i, c in enumerate(raw[:4], start=1)]

    def critique(self, assessment, coas, findings, sources, context=None):
        issues = self.offline.critique(assessment, coas, findings, sources, context)
        raw = self._ask("critique", {"assessment": assessment, "coas": coas, "findings": _brief(findings),
                                     "sources": _src(sources)}, "critique")["issues"]
        ids = {"assessment", "research", *(c["id"] for c in coas)}
        return issues + [i for i in raw if i["target"] in ids]


def _clean(s: dict[str, Any]) -> dict[str, Any]:
    return statement(s["text"], [int(n) for n in s.get("citations", [])], s.get("kind", "fact"))


def _brief(findings):
    return [{"question": f["question"], "answer": f["answer"], "abstained": f["abstained"]} for f in findings]


def _src(sources):
    return [{"n": s["n"], "kind": s["kind"], "title": s["title"], "text": s["text"]} for s in sources]


class LocalRoles(ClaudeRoles):
    """The model-backed roles on a local model: same prompts and JSON schemas, sent as an OpenAI-compatible
    request with ``response_format`` (vLLM's guided decoding keeps the output inside the schema)."""

    def __init__(self, entities, client: Any) -> None:  # noqa: D107 - no Anthropic client here
        self._client = client
        self.name = client.name
        self.offline = OfflineRoles(entities)

    def _ask(self, role: str, payload: dict[str, Any], schema_key: str) -> dict[str, Any]:
        out = self._client.chat(
            [{"role": "system", "content": PROMPTS[role]},
             {"role": "user", "content": outbound(json.dumps(payload, ensure_ascii=False, default=str))}],
            schema=(schema_key, SCHEMAS[schema_key]))
        if out["finish_reason"] == "length":
            raise RuntimeError(f"the {role} model call stopped at the output limit")
        text = (out["message"].get("content") or "").strip()
        if text.startswith("```"):  # some servers wrap JSON in a fence even with a schema
            text = text.strip("`").removeprefix("json").strip()
        return json.loads(text)
