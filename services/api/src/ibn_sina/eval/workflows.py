"""Evaluate the course-of-action workflow on situations over the sample corpus and tracks.

Each row gives a request, the courses of action (template keys) a good analysis offers, ones it must not offer
(for example enforcement when no reporting gap was found), facts it must state and criticisms the Critic must
raise. Metrics:

* ``completion``       - runs that reach the analyst checkpoint
* ``grounding``        - factual statements (assessment and options, after revision) whose citations exist and
                         contain every number they state
* ``coa_recall``       - expected options offered
* ``coa_restraint``    - runs that offer none of the options they must not
* ``fact_recall``      - expected facts stated in the assessment or the options
* ``critic_recall``    - expected criticisms raised
* ``publish``          - runs whose approved options publish as a briefing whose citations all resolve
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ibn_sina.workflows import WorkflowService
from ibn_sina.workflows.roles import deterministic_checks

WORKFLOW_METRICS = ("completion", "grounding", "coa_recall", "coa_restraint", "fact_recall", "critic_recall",
                    "publish")


@dataclass
class WorkflowReport:
    suite: str
    total: int
    metrics: dict[str, float]
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{k} {self.metrics[k]:.3f} < {v}" for k, v in thresholds.items() if self.metrics[k] < v]


def load_workflow_dataset(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", t.replace(",", "")).lower()


def run_workflow_eval(service: WorkflowService, rows: list[dict[str, Any]], suite: str = "workflows"
                      ) -> WorkflowReport:
    problems: list[str] = []
    done = facts_total = facts_ok = stmts = stmts_ok = coa_total = coa_ok = restraint = 0
    critic_total = critic_ok = published = 0
    for row in rows:
        run = service.start(row["question"], background=False)
        tag = row["id"]
        if run["status"] != "awaiting_review":
            problems.append(f"{tag}: ended {run['status']} ({run['state'].get('error')})")
            continue
        done += 1
        st = run["state"]
        keys = {c.get("key") for c in st["coas"]}
        for k in row.get("coas", []):
            coa_total += 1
            if k in keys:
                coa_ok += 1
            else:
                problems.append(f"{tag}: missing option {k}")
        bad = keys & set(row.get("forbidden", []))
        if bad:
            problems.append(f"{tag}: offered {sorted(bad)}")
        loose = row.get("all_unsupported") and any(c["confidence"] != "unsupported" for c in st["coas"])
        if loose:
            problems.append(f"{tag}: an option without evidence about the subject was not marked unsupported")
        if not bad and not loose:
            restraint += 1
        text = _norm(" ".join([s["text"] for s in st["assessment"]] +
                              [s["text"] for c in st["coas"] for s in c["rationale"]]))
        for f in row.get("facts", []):
            facts_total += 1
            if _norm(f) in text:
                facts_ok += 1
            else:
                problems.append(f"{tag}: missing fact {f!r}")
        all_issues = " ".join(i["text"] for i in st["issues"])
        for c in row.get("critic", []):
            critic_total += 1
            if c in all_issues:
                critic_ok += 1
            else:
                problems.append(f"{tag}: critic did not raise {c!r}")
        facts = [s for s in st["assessment"] if s["kind"] == "fact"] + \
            [s for c in st["coas"] for s in c["rationale"] if s["kind"] == "fact"]
        recheck = deterministic_checks(st["assessment"], st["coas"], st["findings"], st["sources"])
        failing = {i.get("statement") for i in recheck if i["severity"] == "blocking" and i.get("statement")}
        stmts += len(facts)
        stmts_ok += sum(1 for s in facts if s["text"] not in failing)
        approvable = [c["id"] for c in st["coas"] if c["confidence"] != "unsupported"]
        if not approvable:
            published += 1  # nothing to publish is the right outcome; rejecting must still work
            service.review(run["id"], {}, action="reject")
            continue
        final = service.review(run["id"], {i: "approve" for i in approvable})
        rec = service.briefings.get(final["state"]["briefing_id"])
        b = service.briefings.briefing(rec)
        cites = {n for sec in b.sections for s in sec.statements for n in s.citations}
        if final["status"] == "finalized" and all(1 <= n <= len(b.sources) for n in cites):
            published += 1
        else:
            problems.append(f"{tag}: briefing citations do not resolve")

    def ratio(a: int, b: int) -> float:
        return round(a / b, 4) if b else 1.0

    n = len(rows)
    metrics = {"completion": ratio(done, n), "grounding": ratio(stmts_ok, stmts),
               "coa_recall": ratio(coa_ok, coa_total),
               "coa_restraint": ratio(restraint, n), "fact_recall": ratio(facts_ok, facts_total),
               "critic_recall": ratio(critic_ok, critic_total), "publish": ratio(published, n)}
    return WorkflowReport(suite, n, metrics, problems)
