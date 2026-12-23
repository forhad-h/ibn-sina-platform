"""Phase 6: multi-agent workflows. The course-of-action (COA) workflow runs a team of roles over the research
assistant's tools and stops for an analyst before anything is published:

  plan -> research -> reflect (follow-up research) -> assess -> propose -> critique -> revise
       -> [awaiting_review: the analyst approves, edits or rejects each course of action]
       -> finalize (the Brief Writer publishes a signed briefing) | rejected

Each step is recorded as events (role, step, message) that the UI streams, and the run's state is one JSON
document, so a run survives a restart between the review checkpoint and the analyst's decision.
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ibn_sina.briefing import classification as cls
from ibn_sina.briefing.models import Briefing, BriefingRequest, Section, Source, Statement, Verification
from ibn_sina.security import current as current_principal
from ibn_sina.security import may_read_owned, user_id
from ibn_sina.security.audit import digest
from ibn_sina.workflows.roles import ClaudeRoles, OfflineRoles, deterministic_checks
from ibn_sina.workflows.store import MemoryWorkflowStore, PgWorkflowStore, WorkflowNotFound, WorkflowStore

__all__ = ["WorkflowService", "WorkflowNotFound", "WorkflowStateError", "build_roles", "build_workflow_store"]
log = logging.getLogger(__name__)
MAX_RESEARCH = 10  # research questions per run, follow-ups included


class WorkflowStateError(ValueError):
    pass


def build_workflow_store(store) -> WorkflowStore:
    pool = getattr(store, "pool", None)
    return PgWorkflowStore(pool) if pool is not None else MemoryWorkflowStore()


def build_roles(settings, entities):
    kind = settings.workflow_roles
    if kind == "auto":
        kind = {"anthropic": "anthropic", "vllm": "local"}.get(settings.llm_provider, "rules")
    if kind == "local":
        from ibn_sina.llm.openai_compat import local_client
        from ibn_sina.workflows.roles import LocalRoles

        return LocalRoles(entities, local_client(settings))
    if kind == "anthropic":
        return ClaudeRoles(entities, settings.anthropic_model, settings.anthropic_effort, settings.anthropic_max_tokens)
    return OfflineRoles(entities)


class WorkflowService:
    def __init__(self, runs: WorkflowStore, agent, roles, briefings, store) -> None:
        self.runs, self.agent, self.roles, self.briefings, self.store = runs, agent, roles, briefings, store
        self.audit = None

    def _record(self, action: str, run_id: str, outcome: str = "ok", details: dict | None = None) -> None:
        if self.audit is not None:
            self.audit.record(action, run_id, outcome, details)

    # Lifecycle --------------------------------------------------------------------------------------------
    def start(self, question: str, background: bool = True) -> dict[str, Any]:
        question = question.strip()
        if not question:
            raise ValueError("question is empty")
        if getattr(self, "safety", None) is not None and self.safety.enabled:
            from ibn_sina.security.safety import REFUSAL

            verdict = self.safety.check_input(question)
            if not verdict.safe:
                self._record("safety.blocked", None, "blocked", {"stage": "input", **verdict.to_dict()})
                raise ValueError(REFUSAL.format(why=verdict.why))
        p = current_principal()
        run = self.runs.create("coa", question, {"step": "plan", "roles": self.roles.name, "started_by": p.user,
                                                 "clearance": p.clearance, "owner": user_id(p)})
        self._record("ai.workflow.start", run["id"], details={"question_sha256": digest(question)})
        if background:
            ctx = contextvars.copy_context()  # the run researches with the starter's clearance and roles
            threading.Thread(target=ctx.run, args=(self._run_safely, run["id"]), daemon=True).start()
        else:
            self._run_safely(run["id"])
        return self.runs.get(run["id"])

    def get(self, run_id: str) -> dict[str, Any]:
        run = self.runs.get(run_id)
        if not _visible(run["state"].get("clearance"), run["state"].get("owner")):
            raise WorkflowNotFound(run_id)  # someone else's, or researched with a higher clearance than the caller's
        return run

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        runs = [r for r in self.runs.list(limit * 4) if _visible(r.get("clearance"), r.get("owner"))]
        return runs[:limit]

    def events(self, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        self.get(run_id)
        return self.runs.events(run_id, after)

    def _run_safely(self, run_id: str) -> None:
        from ibn_sina import telemetry

        try:
            with telemetry.span("workflow.run", **{"ibn_sina.workflow.kind": "coa",
                                                   "ibn_sina.workflow.roles": self.roles.name}):
                self._run(run_id)
            telemetry.count("ibn_sina.workflow.runs", "Course-of-action analyses", {"ibn_sina.outcome": "review"})
        except Exception as exc:  # recorded on the run; the UI shows it
            telemetry.count("ibn_sina.workflow.runs", "Course-of-action analyses", {"ibn_sina.outcome": "failed"})
            log.exception("workflow %s failed", run_id)
            run = self.runs.get(run_id)
            self.runs.add_event(run_id, {"role": "System", "step": run["state"].get("step"), "type": "error",
                                         "message": f"The workflow stopped: {type(exc).__name__}: {exc}"})
            self.runs.save(run_id, "failed", {**run["state"], "error": str(exc)})

    def _emit(self, run_id: str) -> Callable[..., None]:
        def emit(role: str, step: str, message: str, kind: str = "progress", data: Any = None) -> None:
            self.runs.add_event(run_id, {"role": role, "step": step, "type": kind, "message": message,
                                         **({"data": data} if data is not None else {})})
        return emit

    # The run ----------------------------------------------------------------------------------------------
    def _run(self, run_id: str) -> None:
        run = self.runs.get(run_id)
        question, state = run["question"], dict(run["state"])
        emit = self._emit(run_id)

        def save(step: str) -> None:
            from opentelemetry import trace

            trace.get_current_span().add_event("workflow.step", {"ibn_sina.workflow.step": step})
            state["step"] = step
            self.runs.save(run_id, "running", state)

        emit("Planner", "plan", "Breaking the request into research questions.")
        subs, context = self.roles.plan(question)
        state.update(context=context, plan=subs, findings=[], sources=[])
        emit("Planner", "plan", f"{len(subs)} research questions.", "result", {"questions": subs})
        if context.get("planner_fallback"):
            emit("Planner", "plan", "The planning model failed, so the rule-based plan is used.", "warning")
        save("research")

        merger = _SourceMerger(self.store)
        self._research(subs, state, merger, emit)
        save("reflect")
        follow = self.roles.reflect(state["findings"], [f["question"] for f in state["findings"]])
        follow = follow[:max(0, MAX_RESEARCH - len(state["findings"]))]
        if follow:
            emit("Planner", "reflect", f"{len(follow)} follow-up questions from the first findings.", "result",
                 {"questions": follow})
            state["plan"] = subs + follow
            self._research(follow, state, merger, emit)
        else:
            emit("Planner", "reflect", "No follow-up research needed.", "result")
        state["sources"] = merger.sources
        save("assess")

        emit("Analyst", "assess", "Writing the situation assessment from the findings.")
        assessment = self.roles.assess(question, state["findings"], state["sources"])
        state["assessment"] = assessment
        emit("Analyst", "assess", f"{len(assessment)} statements.", "result")
        save("propose")
        emit("Analyst", "propose", "Proposing courses of action.")
        coas = self.roles.propose(question, state["findings"], state["sources"], state.get("context", {}))
        state["coas"] = coas
        emit("Analyst", "propose", f"{len(coas)} courses of action: " + "; ".join(c["title"] for c in coas) + ".",
             "result")
        save("critique")

        emit("Critic", "critique", "Checking every claim against its sources and challenging each option.")
        issues = deterministic_checks(assessment, coas, state["findings"], state["sources"])
        issues += self.roles.critique(assessment, coas, state["findings"], state["sources"], state.get("context", {}))
        for i, issue in enumerate(issues, start=1):
            issue["id"] = f"I{i}"
        state["issues"] = issues
        counts = {s: sum(1 for i in issues if i["severity"] == s) for s in ("blocking", "warning", "note")}
        emit("Critic", "critique", f"{counts['blocking']} blocking, {counts['warning']} warnings, "
                                   f"{counts['note']} notes.", "result", {"issues": issues})
        save("revise")

        emit("Editor", "revise", "Applying the critique.")
        state["assessment"], state["coas"], changes = _revise(assessment, coas, issues)
        emit("Editor", "revise", changes or "Nothing needed changing.", "result")
        state["step"] = "review"
        self.runs.save(run_id, "awaiting_review", state)
        self._record("ai.workflow.analysis", run_id, "awaiting_review", {
            "roles": state.get("roles"), "research": len(state["findings"]),
            "coas": [{"id": c["id"], "title": c["title"], "confidence": c["confidence"]} for c in state["coas"]],
            "issues": {s: sum(1 for i in issues if i["severity"] == s) for s in ("blocking", "warning", "note")}})
        emit("System", "review", "Waiting for an analyst to approve, edit or reject the courses of action.",
             "checkpoint")

    def _research(self, questions: list[str], state: dict[str, Any], merger: _SourceMerger, emit) -> None:
        for q in questions:
            emit("Researcher", "research", q)
            result = self.agent.run(q, persist=False)
            answer = merger.add(result)
            finding = {
                "id": f"F{len(state['findings']) + 1}", "question": q, "answer": answer,
                "verified": result.verification["verified"], "abstained": result.verification["abstained"],
                "tools": [s["name"] for s in result.steps],
                "tools_failed": result.verification["tools_failed"], **_signals(result),
            }
            state["findings"].append(finding)
            emit("Researcher", "research", answer if len(answer) < 400 else answer[:397] + "...", "result",
                 {"finding": finding["id"], "verified": finding["verified"]})

    # The checkpoint ---------------------------------------------------------------------------------------
    def review(self, run_id: str, decisions: dict[str, str], edits: dict[str, dict[str, Any]] | None = None,
               note: str = "", action: str = "finalize", reviewer: str = "analyst",
               classification: str | None = None) -> dict[str, Any]:
        run = self.get(run_id)
        if run["status"] != "awaiting_review":
            raise WorkflowStateError(f"the run is {run['status']}, not awaiting review")
        state = dict(run["state"])
        ids = {c["id"] for c in state["coas"]}
        unknown = set(decisions) - ids
        if unknown:
            raise WorkflowStateError(f"unknown courses of action: {', '.join(sorted(unknown))}")
        if any(v not in ("approve", "reject") for v in decisions.values()):
            raise WorkflowStateError("each decision is 'approve' or 'reject'")
        edits = edits or {}
        for coa in state["coas"]:
            e = edits.get(coa["id"]) or {}
            for k in ("title", "summary"):
                if e.get(k):
                    coa.setdefault("original", {})[k] = coa[k]
                    coa[k] = str(e[k]).strip()[:500]
            if isinstance(e.get("actions"), list) and e["actions"]:
                coa.setdefault("original", {})["actions"] = coa["actions"]
                coa["actions"] = [str(a).strip()[:300] for a in e["actions"] if str(a).strip()]
            coa["decision"] = decisions.get(coa["id"], "reject")
        state["review"] = {"decisions": decisions, "note": note.strip()[:2000], "reviewer": reviewer,
                           "at": datetime.now(UTC).isoformat(), "action": action}
        emit = self._emit(run_id)
        approved = [c for c in state["coas"] if c["decision"] == "approve"]
        emit("Analyst (human)", "review", f"{len(approved)} of {len(state['coas'])} courses of action approved"
             + (f": {note.strip()}" if note.strip() else "."), "result")
        self._record("workflow.review", run_id, action, {"decisions": decisions, "reviewer": reviewer,
                                                          "edited": sorted(k for k, v in edits.items() if v)})
        if action == "reject":
            state["step"] = "rejected"
            self.runs.save(run_id, "rejected", state)
            emit("System", "review", "The analysis was rejected; nothing was published.", "result")
            return self.runs.get(run_id)
        if not approved:
            raise WorkflowStateError("approve at least one course of action to finalize, or reject the analysis")
        emit("Brief Writer", "finalize", "Writing and signing the briefing.")
        record = self.briefings.publish(*self._briefing(run["question"], state, classification),
                                        started=None)
        state["briefing_id"] = record.id
        state["step"] = "finalized"
        self.runs.save(run_id, "finalized", state)
        emit("Brief Writer", "finalize", f"Published briefing {record.id} ({record.format}, "
                                         f"{record.classification}).", "result", {"briefing_id": record.id})
        return self.runs.get(run_id)

    # The Brief Writer -------------------------------------------------------------------------------------
    def _briefing(self, question: str, state: dict[str, Any], minimum: str | None) -> tuple[Briefing, BriefingRequest]:
        src = state["sources"]
        cited: dict[int, int] = {}  # run source number -> briefing source number

        def stmts(items, paragraph=0) -> list[Statement]:
            out = []
            for s in items:
                nums = []
                for n in s.get("citations", []):
                    if 1 <= n <= len(src):
                        cited.setdefault(n, len(cited) + 1)
                        nums.append(cited[n])
                text = s["text"].rstrip(".") + "." + ("" if s["kind"] == "fact" else " (assessment)")
                out.append(Statement(text, nums, 1.0 if nums else 0.0,
                                     _cls_of(src, s.get("citations", [])), paragraph))
            return out

        sections = [Section("situation", "Situation", "bullets", stmts(state["assessment"]))]
        approved = [c for c in state["coas"] if c.get("decision") == "approve"]
        coa_stmts: list[Statement] = []
        for i, c in enumerate(approved):
            coa_stmts.append(Statement(f"{c['title']}: {c['summary'].rstrip('.')}. Actions: "
                                       + "; ".join(c["actions"]) + ".", [], 0.0, "UNCLASSIFIED", i))
            coa_stmts += stmts(c["rationale"], i)
            coa_stmts += stmts(c["risks"], i)
            coa_stmts += [Statement(f"Caveat: {cv}", [], 0.0, "UNCLASSIFIED", i) for cv in c.get("caveats", [])]
        sections.append(Section("courses-of-action", "Recommended courses of action", "prose", coa_stmts))
        shown = {"research", "assessment", *(c["id"] for c in approved)}
        gaps = [i for i in state["issues"] if i["target"] in shown
                and (i["target"] == "research" or i["severity"] == "warning")]
        if gaps:
            sections.append(Section("gaps", "Gaps and caveats", "bullets",
                                    [Statement(i["text"], [], 0.0, "UNCLASSIFIED") for i in gaps]))
        note = state.get("review", {}).get("note")
        if note:
            sections.append(Section("analyst-note", "Analyst's note", "prose",
                                    [Statement(note, [], 0.0, "UNCLASSIFIED")]))
        sources = []
        for run_n, n in sorted(cited.items(), key=lambda kv: kv[1]):
            s = src[run_n - 1]
            sources.append(Source(n, s.get("chunk_id") or "", s.get("document_id") or "", s["title"],
                                  s.get("page"), None, s["text"], s.get("classification", "UNCLASSIFIED"),
                                  s.get("filename")))
        for sec in sections:
            sec.classification = cls.highest([st.classification for st in sec.statements] or ["UNCLASSIFIED"])
        overall = cls.highest([sec.classification for sec in sections] + ([cls.normalize(minimum)] if minimum
                                                                           else []))
        facts = [st for sec in sections for st in sec.statements if st.citations]
        now = datetime.now(UTC)
        request = BriefingRequest(topic=question, template="coa", classification=minimum,
                                  title=f"Course of action analysis: {question[:90]}")
        briefing = Briefing(
            id=str(uuid.uuid4()), title=request.title, topic=question, template="coa",
            template_name="Course of Action Analysis", classification=overall, as_of=now.date().isoformat(),
            horizon_days=None, created_at=now.isoformat(), model_id=f"workflow:{state.get('roles', 'rules-v1')}",
            sections=sections, sources=sources,
            reviewed_by=state.get("review", {}).get("reviewer") or "an analyst",
            verification=Verification(statements=len(facts), removed_uncited=sum(
                1 for i in state["issues"] if i["severity"] == "blocking" and i.get("statement")),
                weak_support=0, mean_support=1.0 if facts else 0.0))
        return briefing, request


class _SourceMerger:
    """Numbers sources across every research run in a workflow (each run numbers its own from 1)."""

    def __init__(self, store) -> None:
        self.store = store
        self.sources: list[dict[str, Any]] = []
        self._keys: dict[tuple, int] = {}
        self._doc_cls: dict[str, tuple[str, str | None]] = {}

    def add(self, result) -> str:
        mapping: dict[int, int] = {}
        for s in result.sources:
            key = (s.kind, s.chunk_id or s.event_id or "", s.text)
            if key not in self._keys:
                d = s.to_dict()
                d["n"] = len(self.sources) + 1
                if s.document_id:
                    d["classification"], d["filename"] = self._doc(s.document_id)
                self.sources.append(d)
                self._keys[key] = d["n"]
            mapping[s.n] = self._keys[key]
        return re.sub(r"\[(\d+)\]", lambda m: f"[{mapping.get(int(m.group(1)), 0)}]", result.text).replace("[0]", "")

    def _doc(self, document_id: str) -> tuple[str, str | None]:
        if document_id not in self._doc_cls:
            doc = self.store.get_document(document_id)
            self._doc_cls[document_id] = ((doc.classification, doc.metadata.get("filename")) if doc
                                          else ("UNCLASSIFIED", None))
        return self._doc_cls[document_id]


def _visible(clearance: str | None, owner: str | None) -> bool:
    """An analysis is its starter's, but reviewers see every run (they approve them), within their clearance."""
    p = current_principal()
    if not p.sees(clearance or "UNCLASSIFIED"):
        return False
    return p.can("workflows:review") or may_read_owned(owner, p)


def _signals(result) -> dict[str, Any]:
    """What a research answer found, for the Planner's follow-ups and the Critic's threshold checks."""
    signals, owners, gap_hours = set(), [], []
    for step in result.steps:
        data = step.get("data") or {}
        for a in data.get("anomalies", []):
            signals.add(a["type"])
        for g in data.get("gaps", []):
            signals.add("gap")
            gap_hours.append(float(g["hours"]))
        if step["name"] == "entity_profile":
            owners += [i["value"] for i in data.get("items", []) if i.get("label") in ("owned by", "operated by")]
    for s in result.sources:
        m = re.search(r"\((\d+(?:\.\d+)?) hours\)", s.text)
        if s.kind == "position" and m and s.n in result.cited:
            gap_hours.append(float(m.group(1)))
    return {"signals": sorted(signals), "owners": list(dict.fromkeys(owners)), "gap_hours": gap_hours}


def _cls_of(sources: list[dict[str, Any]], nums: list[int]) -> str:
    levels = [sources[n - 1].get("classification", "UNCLASSIFIED") for n in nums if 1 <= n <= len(sources)]
    return cls.highest(levels or ["UNCLASSIFIED"])


def _revise(assessment, coas, issues) -> tuple[list, list, str]:
    """The Editor: drop statements the Critic blocked, attach warnings as caveats, grade confidence."""
    blocked = {(i["target"], i.get("statement")) for i in issues if i["severity"] == "blocking"}
    dropped = 0
    new_assessment = []
    for s in assessment:
        if ("assessment", s["text"]) in blocked:
            dropped += 1
        else:
            new_assessment.append(s)
    for c in coas:
        keep = [s for s in c["rationale"] if (c["id"], s["text"]) not in blocked]
        dropped += len(c["rationale"]) - len(keep)
        c["rationale"] = keep
        c["caveats"] = [i["text"] for i in issues if i["target"] == c["id"] and i["severity"] == "warning"]
        facts = [s for s in keep if s["kind"] == "fact" and s["citations"]]
        unsupported = any(i["target"] == c["id"] and i["severity"] == "blocking" and not i.get("statement")
                          for i in issues)
        distinct = {n for s in facts for n in s["citations"]}
        c["confidence"] = ("unsupported" if unsupported or not facts else
                           "high" if len(distinct) >= 2 and not c["caveats"] else "medium" if facts else "low")
    parts = []
    if dropped:
        parts.append(f"Removed {dropped} statement(s) the Critic could not verify.")
    caveated = [c["id"] for c in coas if c["caveats"]]
    if caveated:
        parts.append(f"Added caveats to {', '.join(caveated)}.")
    weak = [c["id"] for c in coas if c["confidence"] == "unsupported"]
    if weak:
        parts.append(f"Marked {', '.join(weak)} as unsupported.")
    return new_assessment, coas, " ".join(parts)
