"""Synthetic, request-bound document authorization. No real user or production ACL."""
from contextvars import copy_context
import json
from uuid import uuid4

import pytest
from qdrant_client import QdrantClient

import config
from rag_core import document_policy as policy, qa, query_preprocess, retrieval as r
from rag_core.vector_backend import QdrantCollection


class Ledger:
    def __init__(self):
        self.view = ("generation-1", frozenset({("", "A"), ("", "B")}))
        self.unavailable = False

    def snapshot(self, tenant, subject):
        if self.unavailable:
            raise OSError("synthetic lookup failure")
        return self.view if (tenant, subject) == ("t", "s") else None

    def revoke_a(self):
        self.view = ("generation-2", frozenset({("", "B")}))


@pytest.mark.parametrize("view", [
    None, (), ("", frozenset()), (" ", frozenset()), (123, frozenset()),
    ("gen", {("", "B")}), ("gen", frozenset({"AB"})),
    ("gen", frozenset({("", "B"), ("", None)})), ("gen", frozenset({(" ", "B")})),
])
def test_invalid_or_missing_snapshot_never_recovers_mid_request(view):
    ledger = Ledger()
    ledger.view = view
    with policy.bind(ledger, "t", "s"):
        ledger.revoke_a()
        assert policy.active()
        assert not policy.current("t")
        assert policy.scope() is None
        assert not policy.allows({"tenant_id": "t", "document_uid": "B"})


def test_request_lifetime_namespace_and_failed_recheck():
    ledger = Ledger()
    row = {"tenant_id": "t", "document_uid": "B"}
    for subject in ("", None, "unknown"):
        with policy.bind(ledger, "t", subject):
            assert not policy.allows(row)
    with policy.bind(ledger, "t", "s"):
        copied = copy_context()
        assert policy.allows(row)
        assert not policy.allows(row, "alternate")
        assert not policy.allows(dict(row, collection="alternate"))
        assert not policy.allows(dict(row, tenant_id="other"))
        assert not policy.allows({"document_uid": "B"})
        assert not policy.allows({"tenant_id": "t", "source_doc": "B"})
        assert not policy.allows(dict(row, document_uid=["B"]))
        assert not policy.allows(dict(row, document_uid="unknown"))
        assert not policy.current("other")
        initial_scope = policy.scope()
        assert initial_scope
        ledger.unavailable = True
        assert not policy.current("t")
        ledger.unavailable = False
        assert not policy.allows(row)
        assert policy.scope() is None
    with policy.bind(ledger, "t", "s"):
        assert policy.scope() == initial_scope
        fresh = copy_context()
        ledger.view = ("generation-2", ledger.view[1])
        assert not policy.current("t")
    assert not copied.run(policy.allows, row)
    assert not fresh.run(policy.allows, row)
    with policy.bind(ledger, "t", "s"):
        assert policy.scope() and policy.scope() != initial_scope
        ended = copy_context()
    assert not ended.run(policy.allows, row)
    assert not policy.active()


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    # A occupies more than the initial BM25 pool and all dense widening
    # rounds for top_k=1. Its sibling B uses the very same file name.
    rows = [dict(id=f"a{i}", document_uid="A", text="needle foobarhidden", source_doc="same",
                 tenant_id="t", chunk_index=i, searchable=1) for i in range(205)]
    rows.extend([
        dict(rows[0], id="b", document_uid="B", text="needle permitted", chunk_index=0),
        dict(rows[0], id="other", document_uid="B", tenant_id="other", text="needle foreign"),
        dict(rows[0], id="legacy", document_uid="", text="needle missing"),
    ])
    path = tmp_path / "synthetic.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    monkeypatch.setattr(r.index_generation, "served_keyword_path", lambda: str(path))
    monkeypatch.setattr(r.index_generation, "active_collection", lambda: None)
    monkeypatch.setattr(config, "INDEX_DIR", str(tmp_path))
    monkeypatch.setattr(config, "VECTORSTORE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CHILD_RETRIEVAL_OVERSAMPLE", 2)
    monkeypatch.setattr(config, "ENABLE_HYBRID_RETRIEVAL", True)
    monkeypatch.setattr(config, "HYBRID_PARALLEL", True)
    monkeypatch.setattr(r.ja_tokenizer, "active_tokenizer_name", lambda: "heuristic")
    client = QdrantClient(":memory:")
    try:
        col = QdrantCollection("synthetic_" + uuid4().hex, client=client)
        col.upsert(ids=[row["id"] for row in rows], documents=[row["text"] for row in rows],
                   embeddings=[[0.0, 1.0] if row["id"] == "b" else [1.0, 0.0] for row in rows],
                   metadatas=[{k: v for k, v in row.items() if k != "text"} for row in rows])
        monkeypatch.setattr(r.store, "get_vectorstore", lambda **kwargs: col)
        yield col
    finally:
        client.close()


def dense():
    return r.vector_retrieve("needle", None, top_k=1, tenant_id="t", query_embedding=[1.0, 0.0])


@pytest.mark.parametrize("engine", ["inverted", "rank_bm25"])
def test_before_top_k_both_lanes_and_parallel_fusion(engine, monkeypatch, corpus):
    monkeypatch.setattr(config, "KEYWORD_INDEX_ENGINE", engine)
    ledger = Ledger()
    with policy.bind(ledger, "t", "s"):
        assert dense()[0].metadata["document_uid"] == "A"
        assert r.chunk_row("a0") and r.chunk_row("a1") and r.chunk_row("b")
        assert query_preprocess.correct_typos("foobarhidde", tenant_id="t")
    ledger.revoke_a()
    with policy.bind(ledger, "t", "s"):
        assert dense()[0].metadata["id"] == "b"
        assert r.chunk_row("a0") is None and r.chunk_row("a1") is None
        assert r.chunk_row("b")["text"] == "needle permitted"
        assert not query_preprocess.correct_typos("foobarhidde", tenant_id="t")
        assert r._index_for_collection(None).id_to_index == {"b": 0}
        keyword = r.keyword_retrieve("needle", 1, tenant_id="t")
        assert [hit.metadata["id"] for hit in keyword] == ["b"]
        fused = r.hybrid_retrieve("needle", None, 1, tenant_id="t", query_embedding=[1.0, 0.0])
        assert [hit.metadata["retrieval_source"] for hit in fused] == ["hybrid"]
        assert [hit.metadata["id"] for hit in fused] == ["b"]
        assert "foobarhidden" not in repr(fused)
        assert not r.keyword_retrieve("needle", 1, tenant_id="other")
    ledger.view = ("generation-3", frozenset({("", "A"), ("", "B")}))
    with policy.bind(ledger, "t", "s"):
        assert dense()[0].metadata["document_uid"] == "A"


def test_expansion_cannot_serve_a_from_b_or_foreign_tenant(corpus):
    ledger = Ledger()
    ledger.revoke_a()
    seed = r.RetrievedChunk("permitted", {"id": "b", "tenant_id": "t", "document_uid": "B",
                                          "parent_chunk_id": "a1", "chunk_index": 1}, 0.2)
    with policy.bind(ledger, "t", "s"):
        assert r.expand_parent_chunks([seed], tenant_id="t") == [seed]
        seed.metadata.pop("parent_chunk_id")
        hits = r.add_neighbor_chunks([seed], tenant_id="t")
        assert [hit.text for hit in hits] == ["permitted", "needle permitted"]


def test_revoke_during_qdrant_call(monkeypatch, corpus):
    ledger = Ledger()
    query = corpus.query

    def revoke(**kwargs):
        result = query(**kwargs)
        assert result["documents"][0][0] == "needle foobarhidden"
        ledger.revoke_a()
        return result

    monkeypatch.setattr(corpus, "query", revoke)
    with policy.bind(ledger, "t", "s"):
        assert dense() == []
        assert not policy.current("t")


def test_recheck_before_rerank_and_cross_encoder(monkeypatch):
    ledger = Ledger()
    ledger.revoke_a()
    hits = [r.RetrievedChunk(uid, {"id": uid, "tenant_id": "t", "document_uid": uid}, 0.2)
            for uid in ("A", "B")]
    monkeypatch.setattr(qa, "hybrid_retrieve", lambda *a, **kw: hits)
    monkeypatch.setattr(config, "CROSS_ENCODER_RERANK_ENABLED", True)
    called = []

    def rerank(question, chunks, **kwargs):
        called.append([ch.text for ch in chunks])
        ledger.unavailable = True
        return chunks

    monkeypatch.setattr(qa, "rerank_chunks", rerank)
    monkeypatch.setattr(qa, "cross_encoder_rerank", lambda *args: pytest.fail("revoked before CE"))
    with policy.bind(ledger, "t", "s"):
        assert qa._retrieve_and_rerank("needle", "needle", scoring_query="needle", client=None,
                                       top_k=2, intent="other", query_type="other", tenant_id="t") == ([], [], [])
    assert called == [["B"]]


def test_late_failure_during_fusion_discards_earlier_hits(monkeypatch):
    ledger = Ledger()
    hits = [r.RetrievedChunk(uid, {"id": uid, "tenant_id": "t", "document_uid": uid}, 0.2)
            for uid in ("A", "B")]
    monkeypatch.setattr(config, "ENABLE_HYBRID_RETRIEVAL", True)
    monkeypatch.setattr(r, "vector_retrieve", lambda *args, **kwargs: hits)
    monkeypatch.setattr(r, "keyword_retrieve", lambda *args, **kwargs: [])
    original = policy.allows
    checked = []

    def check(row, collection):
        checked.append(row["id"])
        if len(checked) == 2:
            ledger.unavailable = True
        return original(row, collection)

    monkeypatch.setattr(policy, "allows", check)
    with policy.bind(ledger, "t", "s"):
        assert r.hybrid_retrieve("needle", None, 2, tenant_id="t") == []
        assert len(checked) == 2
        assert not policy.current("t")
