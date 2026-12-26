"""Local Qdrant and keyword index, synthetic delegated import and policy."""
import json
from uuid import uuid4

import pytest

import config
from rag_core import document_policy, embedder, retrieval, store
from scripts.ingest_canonical_jsonl import index_internal_document


class IndexLedger:
    require_authenticated_rows = True

    def __init__(self, path):
        self.path = path
        self.version = str(uuid4())
        self.documents = {}
        self.grants = set()

    def snapshot(self, tenant, subject):
        return self.version, frozenset(("", uid) for uid in self.grants)

    def reindex(self, tenant, actor, expected, uid, collection):
        assert actor == "manager" and self.version == expected
        self.version = self.documents[tenant, uid, collection] = str(uuid4())
        return self.version

    def index_generation(self, tenant, uid, collection):
        return self.documents.get((tenant, uid, collection))

    def write(self, uid, *rows, tenant="default"):
        index_internal_document(self, tenant, "manager", self.version, uid, rows,
                                keyword_path=self.path, client=object())

    def read(self):
        return document_policy.bind(self, "default", "reader")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "keyword.jsonl"
    monkeypatch.setattr(config, "INDEX_DIR", str(tmp_path))
    monkeypatch.setattr(config, "VECTORSTORE_DIR", str(tmp_path / "vectorstore"))
    monkeypatch.setattr(config, "ENABLE_HYBRID_RETRIEVAL", True)
    monkeypatch.setattr(config, "KEYWORD_INDEX_ENGINE", "inverted")
    monkeypatch.setattr(retrieval.index_generation, "active_collection", lambda: None)
    monkeypatch.setattr(retrieval.index_generation, "served_keyword_path", lambda: str(path))
    monkeypatch.setattr(embedder, "embed_documents", lambda texts, client: [[0., 1.] for _ in texts])
    monkeypatch.setenv("DOCUMENT_INDEX_KEY", uuid4().hex)
    return IndexLedger(path)


def row(**changes):
    return dict({"id": "01", "text": "needle synthetic", "source_doc": "same.pdf",
                 "source_pages": [2], "type": "pdf", "chunk_index": 0}, **changes)


def lanes():
    return (
        retrieval.vector_retrieve("needle", None, 8, query_embedding=[0., 1.]),
        retrieval.keyword_retrieve("needle", 8),
        retrieval.hybrid_retrieve("needle", None, 8, query_embedding=[0., 1.]),
    )


def test_rename_resplit_same_name_and_new_registration(ledger):
    first, second, recreated = (str(uuid4()) for _ in range(3))
    ledger.grants.add(first)
    ledger.write(first, row())
    ledger.write(second, row())
    with ledger.read():
        assert retrieval.chunk_row(first + ":01")["source_doc"] == "same.pdf"
        assert retrieval.chunk_row(second + ":01") is None
        for hits in lanes():
            assert [hit.metadata["document_uid"] for hit in hits] == [first]
    saved = ledger.path.read_bytes()
    ledger.write(first, row(id="02", source_doc="new.pdf"), row(id="03", source_doc="new.pdf", chunk_index=1))
    assert set(store.get_vectorstore().get(include=[])["ids"]) == {first + ":02", first + ":03", second + ":01"}
    with ledger.path.open("ab") as f:
        f.write(saved)
    with ledger.read():
        assert retrieval.chunk_row(first + ":01") is None
        assert retrieval.chunk_row(first + ":02")["source_doc"] == "new.pdf"
        for hits in lanes():
            assert {hit.metadata["id"] for hit in hits} == {first + ":02", first + ":03"}
    ledger.grants.clear()
    ledger.write(recreated, row())
    ledger.grants.add(second)
    with ledger.read():
        assert retrieval.chunk_row(recreated + ":01") is None
        for hits in lanes():
            assert [hit.metadata["document_uid"] for hit in hits] == [second]


@pytest.mark.parametrize("changes", [
    {"text": "replacement"}, {"display_text": "different"}, {"title": "different"},
    {"source_doc": "different"}, {"_document_proof": None},
])
def test_modified_and_unsigned_records_denied_in_both_indexes(ledger, changes):
    uid = str(uuid4())
    ledger.grants.add(uid)
    ledger.write(uid, row())
    keyword = json.loads(ledger.path.read_text())
    ledger.path.write_text(json.dumps(dict(keyword, **changes)))
    col = store.get_vectorstore()
    old = col.get()
    meta = dict(old["metadatas"][0], **changes)
    text = meta.pop("text", old["documents"][0])
    col.upsert(ids=old["ids"], documents=[text], embeddings=[[0., 1.]], metadatas=[meta])
    with ledger.read():
        assert retrieval.chunk_row(uid + ":01") is None
        assert not any(lanes())


@pytest.mark.parametrize("changes", [
    {"type": "email"}, {"id": "email:mail:hdead"}, {"document_uid": str(uuid4())},
    {"tenant_id": "other"}, {"collection": "stage"}, {"_document_proof": "untrusted"},
])
def test_reject_untrusted_registration_fields_and_private_mail(ledger, changes):
    with pytest.raises(ValueError):
        ledger.write(str(uuid4()), row(**changes))
    assert not ledger.documents


def test_no_legacy_or_cross_tenant_inheritance(ledger, monkeypatch):
    uid = str(uuid4())
    ledger.grants.add(uid)
    ledger.write(uid, row(), tenant="other")
    with ledger.read():
        assert retrieval.chunk_row(uid + ":01") is None
        assert not any(lanes())
    monkeypatch.delenv("DOCUMENT_INDEX_KEY")
    with pytest.raises(ValueError):
        ledger.write(str(uuid4()), row())


def test_competing_writer_rejected_before_allocating_generation(ledger, monkeypatch):
    from rag_core.index_generation import LockTimeout
    from scripts import ingest_canonical_jsonl as ingest

    uid = str(uuid4())
    ledger.grants.add(uid)
    original = ingest.ingest_canonical_rows

    def overlap(*args, **kwargs):
        generation = ledger.version
        with pytest.raises(LockTimeout):
            ledger.write(uid, row(id="second"))
        assert ledger.version == generation
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ingest, "ingest_canonical_rows", overlap)
        ledger.write(uid, row())
    ledger.write(uid, row(id="second"))
    with ledger.read():
        for hits in lanes():
            assert [hit.metadata["id"] for hit in hits] == [uid + ":second"]
