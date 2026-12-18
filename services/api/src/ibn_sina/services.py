"""Wires configured components together. One ``Services`` per process (or per test)."""

from __future__ import annotations

from dataclasses import dataclass

from ibn_sina.briefing.artifacts import LocalArtifactStore
from ibn_sina.briefing.generator import BriefingGenerator
from ibn_sina.briefing.service import BriefingService
from ibn_sina.briefing.signing import BriefingSigner
from ibn_sina.briefing.writers import BriefingWriter, writer_for
from ibn_sina.config import Settings
from ibn_sina.embeddings import Embedder, build_embedder
from ibn_sina.ingest import Ingestor
from ibn_sina.llm import LLM, build_llm
from ibn_sina.rag.pipeline import RagPipeline
from ibn_sina.retrieval import HybridRetriever, Reranker, build_reranker
from ibn_sina.store import Store, build_store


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

    def close(self) -> None:
        self.store.close()


def build_services(settings: Settings, *, store: Store | None = None, embedder: Embedder | None = None,
                   llm: LLM | None = None, reranker: Reranker | None = None, check_schema: bool = True,
                   writer: BriefingWriter | None = None, pdf: bool | None = None) -> Services:
    embedder = embedder or build_embedder(settings)
    store = store or build_store(settings)
    if check_schema:
        store.init(embedder.name, embedder.dimensions)
    reranker = reranker if reranker is not None else build_reranker(settings)
    llm = llm or build_llm(settings)
    retriever = HybridRetriever(store, embedder, reranker, settings.candidates, settings.rrf_k)
    signer = BriefingSigner(settings.briefing_signing_key or None, settings.briefing_signing_password or None,
                            settings.data_dir) if settings.briefing_sign else None
    briefings = BriefingService(
        store, BriefingGenerator(store, retriever, writer or writer_for(llm)),
        LocalArtifactStore(settings.data_dir), signer, watermark=settings.briefing_watermark, pdf=pdf,
    )
    return Services(
        settings=settings, store=store, embedder=embedder, reranker=reranker, llm=llm,
        ingestor=Ingestor(store, embedder, settings.chunk_tokens, settings.chunk_overlap_tokens),
        retriever=retriever,
        pipeline=RagPipeline(store, retriever, llm, settings.top_k, settings.history_turns),
        briefings=briefings,
    )
