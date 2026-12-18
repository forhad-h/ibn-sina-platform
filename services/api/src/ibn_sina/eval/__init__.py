"""A small, dependency-free evaluation harness for the RAG pipeline.

Each example names a question, the document(s) that should answer it, and short key facts the answer
must contain. Questions marked ``"answerable": false`` check that the system abstains instead of
answering. The metrics are RAGAS-style proxies that need no judge model, so they run in CI:

* ``retrieval_hit_rate`` - share of answerable questions with an expected document in the top-k passages
* ``retrieval_mrr``     - mean reciprocal rank of the first passage from an expected document
* ``citation_precision`` - share of citations that point at an expected document
* ``fact_recall``       - share of key facts that appear in the answer text
* ``answer_accuracy``   - share of answerable questions whose answer contains every key fact
* ``abstention_accuracy`` - share of unanswerable questions where the system declined to answer
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ibn_sina.rag.pipeline import RagPipeline
from ibn_sina.store.base import Store

METRICS = ("retrieval_hit_rate", "retrieval_mrr", "citation_precision", "fact_recall", "answer_accuracy",
           "abstention_accuracy")


@dataclass
class Example:
    id: str
    question: str
    documents: list[str] = field(default_factory=list)  # expected source filenames
    facts: list[str] = field(default_factory=list)
    answerable: bool = True


@dataclass
class ExampleResult:
    id: str
    question: str
    answer: str
    answerable: bool
    grounded: bool
    retrieved: list[str]
    cited: list[str]
    hit_rank: int | None
    facts_found: list[str]
    facts_missing: list[str]
    passed: bool


@dataclass
class EvalReport:
    suite: str
    model_id: str
    total: int
    metrics: dict[str, float]
    results: list[ExampleResult]

    def to_dict(self) -> dict[str, Any]:
        return {"suite": self.suite, "model_id": self.model_id, "total": self.total, "metrics": self.metrics,
                "results": [asdict(r) for r in self.results]}

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{name} {self.metrics.get(name, 0.0):.3f} < {minimum:.3f}"
                for name, minimum in thresholds.items() if self.metrics.get(name, 0.0) < minimum]


def load_dataset(path: str | Path) -> list[Example]:
    examples = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            raw = json.loads(line)
            examples.append(Example(
                id=raw.get("id") or f"q{n}", question=raw["question"], documents=raw.get("documents", []),
                facts=raw.get("facts", []), answerable=raw.get("answerable", True),
            ))
        except (KeyError, json.JSONDecodeError) as exc:
            raise ValueError(f"{path}:{n}: invalid example ({exc})") from exc
    return examples


def run_eval(pipeline: RagPipeline, store: Store, examples: list[Example], suite: str = "eval",
             top_k: int | None = None) -> EvalReport:
    filenames: dict[str, str] = {}

    def filename(document_id: str) -> str:
        if document_id not in filenames:
            doc = store.get_document(document_id)
            filenames[document_id] = (doc.metadata.get("filename") or doc.title) if doc else document_id
        return filenames[document_id]

    results: list[ExampleResult] = []
    model_id = ""
    for ex in examples:
        answer = pipeline.ask(ex.question, top_k=top_k, persist=False)
        model_id = answer.model_id
        retrieved = [filename(p.chunk.document_id) for p in answer.passages]
        cited = [filename(c.document_id) for c in answer.citations]
        expected = set(ex.documents)
        hit_rank = next((i + 1 for i, f in enumerate(retrieved) if f in expected), None)
        text = answer.text.lower()
        found = [f for f in ex.facts if f.lower() in text]
        missing = [f for f in ex.facts if f.lower() not in text]
        passed = (answer.grounded and not missing and all(c in expected for c in cited)) if ex.answerable \
            else not answer.grounded
        results.append(ExampleResult(
            id=ex.id, question=ex.question, answer=answer.text, answerable=ex.answerable,
            grounded=answer.grounded, retrieved=retrieved, cited=cited, hit_rank=hit_rank,
            facts_found=found, facts_missing=missing, passed=passed,
        ))

    answerable = [r for r in results if r.answerable]
    unanswerable = [r for r in results if not r.answerable]
    by_id = {e.id: e for e in examples}
    all_cited = [(r, c) for r in answerable for c in r.cited]
    n_facts = sum(len(by_id[r.id].facts) for r in answerable)

    def ratio(num: float, den: float) -> float:
        return round(num / den, 4) if den else 1.0

    metrics = {
        "retrieval_hit_rate": ratio(sum(r.hit_rank is not None for r in answerable), len(answerable)),
        "retrieval_mrr": ratio(sum(1 / r.hit_rank for r in answerable if r.hit_rank), len(answerable)),
        "citation_precision": ratio(sum(c in by_id[r.id].documents for r, c in all_cited), len(all_cited)),
        "fact_recall": ratio(sum(len(r.facts_found) for r in answerable), n_facts),
        "answer_accuracy": ratio(sum(r.passed for r in answerable), len(answerable)),
        "abstention_accuracy": ratio(sum(r.passed for r in unanswerable), len(unanswerable)),
    }
    return EvalReport(suite=suite, model_id=model_id, total=len(results), metrics=metrics, results=results)
