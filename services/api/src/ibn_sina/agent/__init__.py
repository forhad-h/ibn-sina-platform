"""Phase 2: a research assistant that answers by calling tools over the documents, the entity graph and
upstream position feeds, then checks its answer against what the tools returned.

``ResearchAgent.run`` is the one entry point. It picks a runner (Claude's tool use, or the offline planner),
reports each step through ``emit`` (the streaming endpoint turns these into server-sent events), verifies the
answer and stores the turn with its tool calls.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ibn_sina.agent.runners import ClaudeRunner, OfflinePlanner
from ibn_sina.agent.tools import TOOL_SPECS, Source, Toolbox
from ibn_sina.agent.verify import verify
from ibn_sina.entities.service import EntityService
from ibn_sina.positions import PositionStore
from ibn_sina.rag.pipeline import ConversationNotFound
from ibn_sina.retrieval import HybridRetriever
from ibn_sina.store.base import Store

__all__ = ["AgentResult", "ResearchAgent", "TOOL_SPECS", "build_runner"]

Emit = Callable[[dict[str, Any]], None]


@dataclass
class AgentResult:
    text: str
    sources: list[Source]
    steps: list[dict[str, Any]]
    verification: dict[str, Any]
    model_id: str
    latency_ms: int = 0
    conversation_id: str | None = None
    message_id: str | None = None
    cited: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer": self.text,
            "sources": [s.to_dict() for s in self.sources],
            "cited": self.cited,
            "steps": _jsonable(self.steps),
            "verification": self.verification,
            "model_id": self.model_id,
            "latency_ms": self.latency_ms,
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
        }


class ResearchAgent:
    def __init__(self, store: Store, retriever: HybridRetriever, entities: EntityService, positions: PositionStore,
                 runner: Any, top_k: int = 6, history_turns: int = 6, anomalies: Any = None) -> None:
        self.store, self.retriever, self.entities, self.positions = store, retriever, entities, positions
        self.runner, self.top_k, self.history_turns = runner, top_k, history_turns
        self.anomalies = anomalies
        self.audit = None
        self.safety = None  # a SafetyCheck, set by build_services

    def run(self, question: str, conversation_id: str | None = None, persist: bool = True,
            emit: Emit | None = None) -> AgentResult:
        question = question.strip()
        if not question:
            raise ValueError("question is empty")
        emit = emit or (lambda _e: None)
        started = time.perf_counter()
        history: list[dict[str, Any]] = []
        if persist:
            if conversation_id is None:
                from ibn_sina.security import user_id

                conversation_id = self.store.create_conversation(title=question[:120], user_id=user_id())
            elif not _may_continue(self.store, conversation_id):
                raise ConversationNotFound(conversation_id)  # someone else's reads as missing: no probing ids
            turns = [m for m in self.store.get_messages(conversation_id) if m.role in ("user", "assistant")]
            turns = turns[-2 * self.history_turns:]
            if turns and turns[0].role != "user":
                turns = turns[1:]
            # Earlier answers go back without their [n] markers: those numbers belonged to earlier runs.
            history = [{"role": m.role, "content": re.sub(r"\[\d+\]", "", m.content)} for m in turns]
        emit({"type": "start", "conversation_id": conversation_id, "runner": self.runner.name})
        safety: dict[str, Any] = {}
        if self.safety is not None and self.safety.enabled:
            verdict = self.safety.check_input(question)
            safety["input"] = verdict.to_dict()
            if not verdict.safe:
                return self._refuse(question, conversation_id, persist, emit, started, verdict, "input")

        box = Toolbox(self.store, self.retriever, self.entities, self.positions, self.top_k, self.anomalies)
        tool_log: list[dict[str, Any]] = []
        from ibn_sina import telemetry

        with telemetry.span("agent.run", **{"ibn_sina.agent.runner": self.runner.name,
                                            "ibn_sina.question.chars": len(question)}) as s:
            text, model_id = self.runner.run(question, history, box, emit, tool_log)
            text, report = verify(text, box.sources, tool_log)
            s.set_attribute("ibn_sina.agent.tool_calls", len(tool_log))
            s.set_attribute("ibn_sina.answer.verified", bool(report.get("verified")))
            s.set_attribute("ibn_sina.answer.citations", len(report.get("cited") or []))
        telemetry.count("ibn_sina.answers", "Answers given", {"ibn_sina.surface": "agent",
                                                             "ibn_sina.answer.grounded": bool(report.get("cited"))})
        from ibn_sina.security.guards import shown

        text = shown(text)
        report["guarded_sources"] = [s.n for s in box.sources if s.guarded]
        if self.safety is not None and self.safety.enabled:
            verdict = self.safety.check_output(question, text)
            safety["output"] = verdict.to_dict()
            if not verdict.safe:
                from ibn_sina.security.safety import WITHHELD

                self._record_block("output", conversation_id, verdict)
                text, report["cited"], report["verified"] = WITHHELD.format(why=verdict.why), [], False
        if safety:
            report["safety"] = safety
        cited = report["cited"]
        latency_ms = int((time.perf_counter() - started) * 1000)
        result = AgentResult(text=text, sources=box.sources, steps=tool_log, verification=report,
                             model_id=model_id, latency_ms=latency_ms, conversation_id=conversation_id, cited=cited)
        if self.audit is not None:
            from ibn_sina.security.audit import digest

            self.audit.record("ai.agent", conversation_id, "verified" if report["verified"] else "unverified", {
                "question_sha256": digest(question), "answer_sha256": digest(text), "model": model_id,
                "tools": [{"name": t["name"], "input": t["input"], "error": t.get("error")} for t in tool_log],
                "cited": [{"n": src.n, "kind": src.kind, "chunk_id": src.chunk_id, "event_id": src.event_id}
                          for src in box.sources if src.n in cited], "latency_ms": latency_ms})
        if persist and conversation_id:
            self.store.add_message(conversation_id, "user", question)
            result.message_id = self.store.add_message(
                conversation_id, "assistant", text,
                citations=[{"marker": s.n, **s.to_dict()} for s in box.sources if s.n in cited],
                model_id=model_id, latency_ms=latency_ms,
                tool_calls=_jsonable([{k: v for k, v in t.items() if k != "data"} for t in tool_log]),
            )
        emit({"type": "answer", **result.to_dict()})
        return result

    def _refuse(self, question, conversation_id, persist, emit, started, verdict, stage) -> AgentResult:
        from ibn_sina.security.safety import REFUSAL

        self._record_block(stage, conversation_id, verdict)
        text = REFUSAL.format(why=verdict.why)
        result = AgentResult(text=text, sources=[], steps=[], model_id=verdict.classifier,
                             verification={"verified": False, "abstained": True, "cited": [],
                                           "safety": {stage: verdict.to_dict()}},
                             latency_ms=int((time.perf_counter() - started) * 1000), conversation_id=conversation_id)
        if persist and conversation_id:
            self.store.add_message(conversation_id, "user", question)
            result.message_id = self.store.add_message(conversation_id, "assistant", text, citations=[],
                                                       model_id=verdict.classifier)
        emit({"type": "answer", **result.to_dict()})
        return result

    def _record_block(self, stage, target, verdict) -> None:
        from ibn_sina import telemetry

        if self.audit is not None:
            self.audit.record("safety.blocked", target, "blocked", {"stage": stage, **verdict.to_dict()})
        telemetry.count("ibn_sina.safety.blocked", "Requests or answers blocked by the safety check",
                        {"ibn_sina.safety.stage": stage})


def build_runner(settings: Any, llm: Any) -> Any:
    kind = settings.agent_runner
    if kind == "auto":
        kind = {"anthropic": "anthropic", "vllm": "local"}.get(settings.llm_provider, "planner")
    if kind == "local":
        from ibn_sina.agent.runners import LocalToolRunner
        from ibn_sina.llm.openai_compat import local_client

        return LocalToolRunner(local_client(settings), settings.agent_max_steps)
    if kind == "anthropic":
        return ClaudeRunner(settings.anthropic_model, settings.anthropic_effort, settings.anthropic_max_tokens,
                            settings.agent_max_steps)
    return OfflinePlanner(llm)


def _jsonable(x: Any) -> Any:
    return json.loads(json.dumps(x, default=str))


def _may_continue(store, conversation_id: str) -> bool:
    from ibn_sina.security import may_continue_owned

    owner = store.conversation_owner(conversation_id)
    return owner is not None and may_continue_owned(owner)
