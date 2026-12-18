from ibn_sina.embeddings import HashEmbedder
from ibn_sina.models import Chunk
from ibn_sina.retrieval import rrf_fuse
from ibn_sina.store.base import Hit


def _hit(cid: str, score: float = 1.0) -> Hit:
    return Hit(Chunk(cid, "d", 0, cid, 1), "T", score)


def test_hash_embedder_is_normalised_and_similar_texts_are_close():
    e = HashEmbedder(512)
    a, b, c = e.embed_documents(["dark vessel AIS gap", "AIS gap for a dark vessel", "per diem travel"])
    dot = lambda x, y: sum(i * j for i, j in zip(x, y, strict=True))  # noqa: E731
    assert abs(dot(a, a) - 1) < 1e-6
    assert dot(a, b) > dot(a, c)


def test_rrf_rewards_agreement():
    fused = rrf_fuse({"vector": [_hit("a"), _hit("b"), _hit("c")], "lexical": [_hit("b"), _hit("d")]}, k=60)
    ids = [s.chunk.id for s in fused]
    assert ids[0] == "b"
    assert set(ids) == {"a", "b", "c", "d"}
    assert fused[0].scores["lexical_rank"] == 1 and fused[0].scores["vector_rank"] == 2


def test_hybrid_retrieval_finds_the_right_document(loaded_services):
    passages = loaded_services.retriever.retrieve("per diem for domestic travel", 3)
    assert passages[0].document_title == "MSMA Travel and Procurement Rules"


def test_lexical_search_matches_stemmed_terms(loaded_services):
    hits = loaded_services.store.lexical_search("escorted visitors", 3)
    assert hits and hits[0].document_title == "MSMA Port Access Procedures"
