"""Wires configured components together. One ``Services`` per process (or per test)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ibn_sina.agent import ResearchAgent, build_runner
from ibn_sina.anomalies import AnomalyService, make_namer
from ibn_sina.briefing.artifacts import build_artifact_store
from ibn_sina.briefing.generator import BriefingGenerator
from ibn_sina.briefing.service import BriefingService
from ibn_sina.briefing.signing import BriefingSigner
from ibn_sina.briefing.writers import BriefingWriter, writer_for
from ibn_sina.config import Settings
from ibn_sina.embeddings import Embedder, build_embedder
from ibn_sina.entities.extract import EntityExtractor, build_extractor
from ibn_sina.entities.retrieval import GraphRetriever
from ibn_sina.entities.service import EntityService
from ibn_sina.entities.store import GraphStore, MemoryGraphStore
from ibn_sina.ingest import Ingestor
from ibn_sina.llm import LLM, build_llm
from ibn_sina.positions import MemoryPositionStore, PositionStore
from ibn_sina.rag.pipeline import RagPipeline
from ibn_sina.retrieval import HybridRetriever, Reranker, build_reranker
from ibn_sina.security.audit import AuditLog, MemoryAuditStore, PgAuditStore
from ibn_sina.security.auth import Authenticator
from ibn_sina.security.policy import Policy
from ibn_sina.store import Store, build_store
from ibn_sina.workflows import WorkflowService, build_roles, build_workflow_store


@dataclass
class Services:
    settings: Settings
    store: Store
    embedder: Embedder
    reranker: Reranker | None
    llm: LLM
    ingestor: Ingestor
    retriever: HybridRetriever
    pipeline: RagPipeline
    briefings: BriefingService
    entities: EntityService
    positions: PositionStore
    anomalies: AnomalyService
    agent: ResearchAgent
    workflows: WorkflowService
    policy: Policy
    auth: Authenticator
    audit: AuditLog
    safety: Any = None

    def close(self) -> None:
        self.store.close()


def build_services(settings: Settings, *, store: Store | None = None, embedder: Embedder | None = None,
                   llm: LLM | None = None, reranker: Reranker | None = None, check_schema: bool = True,
                   writer: BriefingWriter | None = None, pdf: bool | None = None,
                   entity_extractor: EntityExtractor | None = None, agent_runner: Any | None = None,
                   workflow_roles: Any | None = None) -> Services:
    from ibn_sina.security import guards

    if settings.environment == "production":
        import logging

        from ibn_sina import readiness

        for w in readiness.enforce(settings):
            logging.getLogger("ibn_sina").warning("%s", w)
    if settings.air_gap:
        problems = guards.check_settings(settings)
        if problems:
            raise ValueError("air-gap mode: " + "; ".join(problems))
        guards.enforce()
    guards.configure(settings.pii_redaction, settings.injection_guard)
    embedder = embedder or build_embedder(settings)
    store = store or build_store(settings)
    if check_schema:
        store.init(embedder.name, embedder.dimensions)
    reranker = reranker if reranker is not None else build_reranker(settings)
    llm = llm or build_llm(settings)
    retriever = HybridRetriever(store, embedder, reranker, settings.candidates, settings.rrf_k)
    entities = EntityService(store, build_graph_store(store), entity_extractor or build_extractor(settings), llm,
                             linker=_linker(settings))
    if settings.graph_retrieval:
        retriever.extra.append(GraphRetriever(entities, store, settings.graph_retrieval_max_document_share))
    ingestor = Ingestor(store, embedder, settings.chunk_tokens, settings.chunk_overlap_tokens)
    if settings.entities_enabled:
        ingestor.listeners.append(entities.index_document)
    signer = BriefingSigner(settings.briefing_signing_key or None, settings.briefing_signing_password or None,
                            settings.data_dir, trust_roots=settings.briefing_trust_roots or None,
                            timestamp_url=settings.briefing_timestamp_url or None
                            ) if settings.briefing_sign else None
    briefings = BriefingService(
        store, BriefingGenerator(store, retriever, writer or writer_for(llm)),
        build_artifact_store(settings, store), signer, watermark=settings.briefing_watermark, pdf=pdf,
    )
    positions = build_position_store(store)
    anomalies = AnomalyService(positions, make_namer(entities))
    agent = ResearchAgent(store, retriever, entities, positions, agent_runner or build_runner(settings, llm),
                          settings.top_k, settings.history_turns, anomalies=anomalies)
    policy = Policy.load(settings.policy_file)
    audit = AuditLog(PgAuditStore(store.pool) if getattr(store, "pool", None) is not None else MemoryAuditStore())
    from ibn_sina.security.revocation import build_revocations

    revocations = build_revocations(store)
    agent.audit = audit
    workflows = WorkflowService(build_workflow_store(store), agent, workflow_roles or build_roles(settings, entities),
                                briefings, store)
    workflows.audit = audit
    briefings.audit = audit
    pipeline = RagPipeline(store, retriever, llm, settings.top_k, settings.history_turns)
    pipeline.audit = audit
    from ibn_sina.security.safety import build_safety

    safety = build_safety(settings)
    pipeline.safety = agent.safety = workflows.safety = safety
    return Services(
        settings=settings, store=store, embedder=embedder, reranker=reranker, llm=llm,
        ingestor=ingestor,
        retriever=retriever,
        pipeline=pipeline,
        briefings=briefings,
        entities=entities,
        positions=positions,
        anomalies=anomalies,
        agent=agent,
        workflows=workflows,
        policy=policy,
        auth=_authenticator(settings, policy, revocations),
        audit=audit,
        safety=safety,
    )


def build_graph_store(store: Store) -> GraphStore:
    pool = getattr(store, "pool", None)
    if pool is not None:
        from ibn_sina.entities.pgstore import PgGraphStore

        return PgGraphStore(pool)
    return MemoryGraphStore()


def build_position_store(store: Store) -> PositionStore:
    pool = getattr(store, "pool", None)
    if pool is not None:
        from ibn_sina.positions import PgPositionStore

        return PgPositionStore(pool)
    return MemoryPositionStore()


def _linker(settings: Settings):
    if settings.entity_linker == "wikidata":
        from ibn_sina.entities.linker import USER_AGENT, WikidataLinker

        return WikidataLinker(settings.wikidata_url, user_agent=settings.wikidata_user_agent or USER_AGENT)
    return None


def _authenticator(settings, policy, revocations) -> Authenticator:
    auth = Authenticator(settings, policy)
    auth.revocations = revocations
    return auth
