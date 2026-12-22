"""Evaluate the research assistant end to end: which tools it calls, what its answers say, and whether they
survive verification. The dataset (``eval/datasets/msma-agent.jsonl``) holds questions over the sample corpus
and sample tracks, each with the tools a good answer needs, facts it must state and the documents (or "track")
it should cite. Metrics:

* ``tool_accuracy``      - questions where every expected tool was called
* ``fact_recall``        - expected facts found in the answers
* ``source_accuracy``    - questions whose cited sources include every expected document or position report
* ``citation_validity``  - answers (not abstentions) with at least one citation and no invalid ones
* ``verified_rate``      - answers (not abstentions) that pass verification (no uncited sentence or unsupported
                           number)
* ``abstention_accuracy``- unanswerable questions answered with an abstention and no citations; "negative"
                           questions (the honest answer is that nothing matched, e.g. no gap that long) must
                           also state their expected facts
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ibn_sina.agent import ResearchAgent
from ibn_sina.store.base import Store

AGENT_METRICS = ("tool_accuracy", "fact_recall", "source_accuracy", "citation_validity", "verified_rate",
                 "abstention_accuracy")


@dataclass
class AgentCase:
    id: str
    passed: bool
    tools: list[str]
    answer: str
    problems: list[str] = field(default_factory=list)


@dataclass
class AgentReport:
    suite: str
    runner: str
    total: int
    metrics: dict[str, float]
    results: list[AgentCase]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{k} {self.metrics[k]:.3f} < {v}" for k, v in thresholds.items() if self.metrics[k] < v]


def load_agent_dataset(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\[\d+\]", "", text.replace(",", ""))).lower()


def run_agent_eval(agent: ResearchAgent, store: Store, rows: list[dict[str, Any]], suite: str = "agent") -> AgentReport:
    titles = {d.id: d.metadata.get("filename") or d.title for d in store.list_documents()}
    results: list[AgentCase] = []
    tool_ok = fact_hits = fact_total = src_ok = src_total = 0
    cite_ok = verified = answered = abst_ok = abst_total = 0
    runner = agent.runner.name
    for row in rows:
        r = agent.run(row["question"], persist=False)
        runner = r.model_id
        problems: list[str] = []
        called = [s["name"] for s in r.steps]
        missing_tools = [t for t in row.get("tools", []) if t not in called]
        if missing_tools:
            problems.append(f"tools not called: {missing_tools}")
        else:
            tool_ok += 1
        rep = r.verification
        if row.get("unanswerable") or row.get("negative"):
            abst_total += 1
            text = _norm(r.text)
            lacking = [f for f in row.get("facts", []) if _norm(f) not in text]
            if rep["abstained"] and not rep["citations"] and not lacking:
                abst_ok += 1
            else:
                problems.append(f"did not abstain as expected (missing {lacking})" if lacking else "did not abstain")
        else:
            answered += 1
            text = _norm(r.text)
            for fact in row.get("facts", []):
                fact_total += 1
                if _norm(fact) in text:
                    fact_hits += 1
                else:
                    problems.append(f"missing fact {fact!r}")
            if rep["citations"] and not rep["invalid_citations"]:
                cite_ok += 1
            else:
                problems.append("no valid citations")
            if rep["verified"]:
                verified += 1
            else:
                problems.append(f"not verified: uncited={rep['uncited_sentences'][:2]} "
                                f"unsupported={rep['unsupported_values'][:2]}")
            expected = row.get("sources", [])
            if expected:
                src_total += 1
                cited = [s for s in r.sources if s.n in r.cited]
                have = {titles.get(s.document_id or "", "") for s in cited} | (
                    {"track"} if any(s.kind == "position" for s in cited) else set())
                lacking = [e for e in expected if e not in have]
                if lacking:
                    problems.append(f"sources not cited: {lacking}")
                else:
                    src_ok += 1
        results.append(AgentCase(row["id"], not problems, called, r.text, problems))

    def ratio(a: int, b: int) -> float:
        return round(a / b, 4) if b else 1.0

    metrics = {
        "tool_accuracy": ratio(tool_ok, len(rows)),
        "fact_recall": ratio(fact_hits, fact_total),
        "source_accuracy": ratio(src_ok, src_total),
        "citation_validity": ratio(cite_ok, answered),
        "verified_rate": ratio(verified, answered),
        "abstention_accuracy": ratio(abst_ok, abst_total),
    }
    return AgentReport(suite, runner, len(rows), metrics, results)
