"""The question-answering pipeline: retrieve -> generate -> resolve citations -> persist."""

from __future__ import annotations

import time

from ibn_sina.llm import LLM
from ibn_sina.models import Answer, ChatTurn
from ibn_sina.rag.citations import resolve
from ibn_sina.retrieval import HybridRetriever
from ibn_sina.store.base import Store


class ConversationNotFound(KeyError):
    pass


class RagPipeline:
    def __init__(self, store: Store, retriever: HybridRetriever, llm: LLM, top_k: int = 6,
                 history_turns: int = 6) -> None:
        self.store, self.retriever, self.llm = store, retriever, llm
        self.top_k, self.history_turns = top_k, history_turns
        self.audit = None
        self.safety = None  # a SafetyCheck, set by build_services

    def ask(self, question: str, conversation_id: str | None = None, top_k: int | None = None,
            persist: bool = True) -> Answer:
        question = question.strip()
        if not question:
            raise ValueError("question is empty")
        started = time.perf_counter()

        history: list[ChatTurn] = []
        if persist:
            if conversation_id is None:
                from ibn_sina.security import user_id

                conversation_id = self.store.create_conversation(title=question[:120], user_id=user_id())
            elif not _may_continue(self.store, conversation_id):
                raise ConversationNotFound(conversation_id)  # someone else's reads as missing: no probing ids
            previous = self.store.get_messages(conversation_id)
            history = [ChatTurn(m.role, m.content) for m in previous if m.role in ("user", "assistant")]
            history = history[-2 * self.history_turns :]
            if history and history[0].role != "user":
                history = history[1:]

        refusal = self._screen_input(question, conversation_id, started, persist)
        if refusal is not None:
            return refusal
        from ibn_sina import telemetry

        with telemetry.span("rag.ask", **{"ibn_sina.question.chars": len(question),
                                          "ibn_sina.history.turns": len(history)}) as root:
            with telemetry.span("rag.retrieve", **{"ibn_sina.retrieval.top_k": top_k or self.top_k}) as s:
                passages = self.retriever.retrieve(question, top_k or self.top_k)
                s.set_attribute("ibn_sina.retrieval.hits", len(passages))
            system, model = telemetry.model_system(getattr(self.llm, "name", ""))
            with telemetry.span(f"chat {model}", **{"gen_ai.operation.name": "chat", "gen_ai.system": system,
                                                    "gen_ai.request.model": model}) as s:
                generation = self.llm.answer(question, passages, history)
                for k in ("input_tokens", "output_tokens"):
                    if isinstance((generation.usage or {}).get(k), int):
                        s.set_attribute(f"gen_ai.usage.{k}", generation.usage[k])
            telemetry.record_tokens(system, model, "chat", generation.usage)
            text, citations = resolve(generation.text, passages)
            root.set_attribute("ibn_sina.answer.citations", len(citations))
            root.set_attribute("ibn_sina.answer.grounded", bool(citations) and not generation.refused)
        telemetry.count("ibn_sina.answers", "Answers given", {"ibn_sina.surface": "chat",
                                                             "ibn_sina.answer.grounded": bool(citations)})
        from ibn_sina.security.guards import shown

        text = shown(text)
        safety = None
        if self.safety is not None and self.safety.enabled:
            from ibn_sina.security.safety import WITHHELD

            verdict = self.safety.check_output(question, text)
            safety = {"output": verdict.to_dict()}
            if not verdict.safe:
                self._record_block("output", conversation_id, verdict)
                text, citations = WITHHELD.format(why=verdict.why), []
                generation.refused = True
        latency_ms = int((time.perf_counter() - started) * 1000)
        answer = Answer(
            text=text, citations=citations, passages=passages, model_id=generation.model_id,
            grounded=bool(citations) and not generation.refused, latency_ms=latency_ms,
            token_usage=generation.usage, conversation_id=conversation_id, safety=safety,
        )
        if self.audit is not None:
            from ibn_sina.security.audit import digest

            self.audit.record("ai.chat", conversation_id, "ok" if answer.grounded else "ungrounded", {
                "question_sha256": digest(question), "answer_sha256": digest(text), "model": generation.model_id,
                "cited_chunks": [c.chunk_id for c in citations], "latency_ms": latency_ms})
        if persist and conversation_id:
            self.store.add_message(conversation_id, "user", question)
            answer.message_id = self.store.add_message(
                conversation_id, "assistant", text, citations=[c.as_dict() for c in citations],
                model_id=generation.model_id, latency_ms=latency_ms, token_usage=generation.usage,
            )
        return answer

    def _screen_input(self, question, conversation_id, started, persist):
        """The model safety check of the request; returns a refusal Answer when it blocks, else None."""
        if self.safety is None or not self.safety.enabled:
            return None
        from ibn_sina.security.safety import REFUSAL

        verdict = self.safety.check_input(question)
        if verdict.safe:
            return None
        self._record_block("input", conversation_id, verdict)
        text = REFUSAL.format(why=verdict.why)
        answer = Answer(text=text, citations=[], passages=[], model_id=verdict.classifier, grounded=False,
                        latency_ms=int((time.perf_counter() - started) * 1000), conversation_id=conversation_id,
                        safety={"input": verdict.to_dict()})
        if persist and conversation_id:
            self.store.add_message(conversation_id, "user", question)
            answer.message_id = self.store.add_message(conversation_id, "assistant", text, citations=[],
                                                       model_id=verdict.classifier)
        return answer


    def _record_block(self, stage, target, verdict):
        from ibn_sina import telemetry

        if self.audit is not None:
            self.audit.record("safety.blocked", target, "blocked", {"stage": stage, **verdict.to_dict()})
        telemetry.count("ibn_sina.safety.blocked", "Requests or answers blocked by the safety check",
                        {"ibn_sina.safety.stage": stage})


def _may_continue(store, conversation_id: str) -> bool:
    from ibn_sina.security import may_continue_owned

    owner = store.conversation_owner(conversation_id)
    return owner is not None and may_continue_owned(owner)
