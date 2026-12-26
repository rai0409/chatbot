"""Synthetic, server-bound document permissions. No user input or production policy."""
import json
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import config
from rag_core import answer_cache, answer_evidence, retrieval
from schemas import AnswerResult, CitationOut
from webapi import main
from webapi.api_auth import ApiAuthContext
from webapi.rate_limit import require_api_auth_rate_limited
from webapi.routers import chat


class Ledger:
    """Test-only authority. Each write commits the grant and revision under one lock."""

    def __init__(self):
        self._lock = Lock()
        self._read = {}
        self._generation = uuid4().hex
        self.fault = None

    def set_read(self, tenant, subject, document_uid, allowed, collection=""):
        with self._lock:
            grants = self._read.setdefault((tenant, subject), set())
            (grants.add if allowed else grants.discard)((collection, document_uid))
            self._generation = uuid4().hex

    def snapshot(self, tenant, subject):
        with self._lock:
            if self.fault == "offline":
                raise ConnectionError("synthetic permission store unavailable")
            generation = "" if self.fault == "generation" else self._generation
            return generation, frozenset(self._read.get((tenant, subject), ()))


def test_synthetic_ledger_isolates_subject_tenant_collection_and_revision():
    ledger = Ledger()
    ledger.set_read("default", "alice", "doc-A", True)
    revision, rows = ledger.snapshot("default", "alice")
    assert rows == {("", "doc-A")}
    assert not ledger.snapshot("other", "alice")[1]
    assert not ledger.snapshot("default", "bob")[1]
    ledger.set_read("default", "alice", "doc-A", True, "stage")
    ledger.set_read("default", "alice", "doc-A", False)
    after, remaining = ledger.snapshot("default", "alice")
    assert rows == {("", "doc-A")} and remaining == {("stage", "doc-A")}
    assert revision != after != Ledger().snapshot("default", "alice")[0]


def _row(key, uid, source, text, tenant="default"):
    return {"id": key, "text": "synthetic " + text, "tenant_id": tenant, "source_doc": source,
            "document_uid": uid, "source_pages": [1], "type": "pdf", "searchable": 1}


ROWS = {
    "a1": _row("a1", "doc-A", "amber-file.pdf", "amber-body"),
    "a2": _row("a2", "doc-A", "amber-file.pdf", "amber-continuation"),
    "b1": _row("b1", "doc-B", "blue-file.pdf", "blue-body"),
    "other": _row("other", "doc-A", "amber-file.pdf", "foreign-body", "other"),
    "unknown": _row("unknown", "doc-X", "unlisted.pdf", "unlisted-body"),
}


class Scenario:
    tenant = "default"
    subject = "alice"
    prefer_b = False

    def __init__(self):
        self.ledger = Ledger()
        self.ledger.set_read("default", "alice", "doc-A", True)
        self.ledger.set_read("default", "alice", "doc-B", True)
        self.ledger.set_read("default", "bob", "doc-B", True)
        self.calls = []
        self.client = TestClient(main.app)

    async def auth(self):
        from rag_core.document_policy import bind

        # Deliberately identical legacy scope, even across the synthetic subjects.
        auth = ApiAuthContext(authenticated=True, key_fingerprint="synthetic",
                              tenant_authorization_enabled=True, allowed_tenants=frozenset([self.tenant]))
        object.__setattr__(auth, "groups", ("shared",))
        with bind(self.ledger, self.tenant, self.subject):
            yield auth

    def source(self, chunk_id, **params):
        return self.client.get("/chat/source", params={"chunk_id": chunk_id, "tenant_id": self.tenant, **params})

    def post(self, path):
        return self.client.post(path, json={"question": "synthetic", "tenant_id": self.tenant})

    def generate(self, question, **kw):
        # Deterministic generation double; real keyword retrieval, HTTP, cache and evidence.
        hits = retrieval.keyword_retrieve(question, 10, tenant_id=kw["tenant_id"])
        ids = sorted(hit.metadata["id"] for hit in hits)
        self.calls.append(ids)
        citations = []
        cited = []
        if ids:
            key = "b1" if self.prefer_b and "b1" in ids else ids[0]
            row = ROWS[key]
            members = [k for k in ids if ROWS[k]["document_uid"] == row["document_uid"]]
            digest = answer_evidence.sha256_text(row["text"])
            citations.append(CitationOut(number=1, source_doc=row["source_doc"], source_pages=[1],
                                         chunk_id=key, member_chunk_ids=members, chunk_sha256=digest))
            cited.append({"chunk_id": key, "source_row_sha256": digest})
            text = row["text"] + " [S1]"
        else:
            text = "No eligible document"
        result = AnswerResult(answer_text=text, answer_with_footnotes=text, intent="other",
                              guard_reason=None if ids else "no_answer", used_fallback=False,
                              citations=citations)
        return result, {"request_id": uuid4().hex, "normalized_query": question, "after_rerank": hits,
                        "answer_mode": "grounded", "selected_context_chunk_ids": ids,
                        "profile_validation": {"passed": True, "skipped": False}, "cited": cited}

    def stream(self, question, **kw):
        yield "final", self.generate(question, **kw)


@contextmanager
def synthetic_case(monkeypatch, tmp_path):
    chunks = tmp_path / "chunks.jsonl"
    if not chunks.exists():
        chunks.write_text("".join(json.dumps(row) + "\n" for row in ROWS.values()), encoding="utf-8")
    for key, value in dict(RETRIEVAL_ACL_SCOPED="1", KEYWORD_INDEX_PERSIST="false", READING_LANE_ENABLED="false",
                           KEYWORD_INDEX_REFRESH="sync", CHAT_STORAGE_MODE="compat", AUDIT_EVIDENCE_ENABLED="1",
                           ANSWER_CACHE_BACKEND="local").items():
        monkeypatch.setenv(key, value)
    for key, value in dict(CHUNKS_JSONL_PATH=str(chunks), RUNS_DIR=str(tmp_path / "runs"),
                           INDEX_DIR=str(tmp_path / "index"), VECTORSTORE_DIR=str(tmp_path / "vectorstore"),
                           VECTORSTORE_COLLECTION_NAME="synthetic_docs", APPROVED_QA_ENABLED=False,
                           ANSWER_CACHE_ENABLED=True, CHAT_USE_TENANT_PROFILE=False).items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(retrieval.ja_tokenizer, "active_tokenizer_name", lambda: "heuristic")
    monkeypatch.setattr(answer_cache, "_CACHE", OrderedDict())
    monkeypatch.setattr(answer_evidence, "_RECENT", OrderedDict())
    answer_cache.clear_state_memo()
    case = Scenario()
    monkeypatch.setattr(chat, "ensure_openai_client", lambda **kw: object())
    monkeypatch.setattr(chat, "answer_query_with_trace", case.generate)
    monkeypatch.setattr(chat, "answer_query_stream", case.stream)
    monkeypatch.setitem(main.app.dependency_overrides, require_api_auth_rate_limited, case.auth)
    try:
        yield case
    finally:
        case.client.close()
        answer_cache.clear_state_memo()


@pytest.fixture
def scenario(monkeypatch, tmp_path):
    with synthetic_case(monkeypatch, tmp_path) as case:
        yield case
