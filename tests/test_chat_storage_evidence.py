"""Synthetic checks for the evidence storage boundary."""
import copy
import json

import pytest

import config
from rag_core import answer_evidence as ev, audit_log


@pytest.fixture
def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    monkeypatch.setenv("AUDIT_EVIDENCE_ENABLED", "1")
    monkeypatch.setenv("EVIDENCE_LOOKUP_CACHE_SIZE", "3")
    ev.clear_recent()
    yield
    ev.clear_recent()


@pytest.mark.parametrize("size", [12, 32])
def test_minimal_projection_survives_reload_and_scope_checks(storage, size):
    rid = ev.new_request_id()[:size]
    scope = "acl:" + "b" * 32
    generation = "a" * 32
    raw_id = "/restricted/CANARY.pdf#3"
    row_hash = ev.sha256_text("CANARY source")
    payload = {"answer_text": "CANARY answer", "answer_mode": "CANARY",
               "citations": [{"number": 1, "chunk_id": raw_id, "source_doc": "CANARY.pdf",
                              "member_chunk_ids": [raw_id, "CANARY source"], "source_pages": [3],
                              "chunk_sha256": row_hash, "supporting_sentences": ["CANARY"]}]}
    trace = {"active_generation_id": generation, "request_id": "CANARY",
             "selected_context_chunk_ids": [raw_id],
             "cited": [{"chunk_id": raw_id, "source_row_sha256": row_hash,
                        "doc_checksum": "CANARY", "index_generation": generation}]}
    originals = copy.deepcopy((payload, trace))
    built = ev.build_evidence(request_id=rid, tenant_id="tenant", payload=payload, trace=trace,
                              access_scope=scope, collection="CANARY", trace_id="CANARY")
    assert (payload, trace) == originals
    assert "CANARY" not in json.dumps(built)
    built.update(unknown={"value": "CANARY"}, client_trace_id="CANARY")
    built["cited"][0].update(source_doc="CANARY", other={"answer": "CANARY"})
    original = copy.deepcopy(built)
    assert ev.record_evidence(built)
    assert original == built
    assert "CANARY" not in ev.evidence_path().read_text()
    assert "CANARY" not in json.dumps(ev._RECENT)
    assert audit_log.verify_chain(ev.evidence_path())["ok"]
    for disk in [False, True]:
        if disk:
            ev.clear_recent()
        assert ev.lookup_evidence(rid, "other", access_scope=scope) is None
        assert ev.lookup_evidence(rid, "tenant", access_scope="") is None
        result = ev.lookup_evidence(rid, "tenant", access_scope=scope)
        assert result["client_trace_id"] is None and result["answer_sha256"] == ev.sha256_text("CANARY answer")
        assert result["active_generation_id"] == generation
        assert result["collection"] == ev.evidence_chunk_id(result, "CANARY")
        citation = ev.cited_entry(result, chunk_id=raw_id)
        assert citation == ev.cited_entry(result, number=1) == ev.cited_entry(result, chunk_id="CANARY source")
        assert set(citation) == ev._CITED_FIELDS
        assert citation["source_pages"] == [3] and citation["source_doc"] is None
        assert citation["index_generation"] == generation and citation["source_row_sha256"] == row_hash
        citation["member_chunk_ids"].append("CANARY")
        assert "CANARY" not in json.dumps(ev._RECENT)


@pytest.mark.parametrize("change", [
    {"request_id": "unsafe/path"}, {"access_scope": "raw-address"}, {"tenant_id": "unsafe/path"},
    {"cited": [{"number": {"text": "secret"}}]}, {"cited": [{"source_pages": [True]}]},
    {"cited": [{"chunk_id": {"value": "secret"}}]}, {"answer_sha256": "raw answer"},
])
def test_unsafe_fields_do_not_enter_audit_or_recent(storage, change):
    rec = ev.build_evidence(request_id=ev.new_request_id(), tenant_id="tenant", payload={})
    rec.update(change)
    assert not ev.record_evidence(rec)
    assert not ev._RECENT and not ev.evidence_path().exists()


def test_legacy_snapshot_is_neither_modified_nor_reused_as_minimal(storage, monkeypatch):
    monkeypatch.setenv("CHAT_STORAGE_MODE", "compat")
    payload = {"citations": [{"number": 1, "chunk_id": "c1", "source_doc": "old.pdf"}]}
    rec = ev.build_evidence(request_id=ev.new_request_id(), tenant_id="t", payload=payload,
                            cache_key_digest="key", access_scope="")
    assert ev.record_evidence(rec)
    origin = ev.origin_for_cache(rec)
    before = ev.evidence_path().read_bytes()
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    current = ev.build_evidence(request_id=ev.new_request_id(), tenant_id="t", payload=payload,
                                served_from_cache=True, origin=origin, trace_id="client")
    assert current["cited"][0]["source_doc"] is None
    assert current["client_trace_id"] is None
    assert ev.record_evidence(current)
    assert ev.evidence_path().read_bytes().startswith(before)
    assert audit_log.verify_chain(ev.evidence_path())["checked"] == 2
    params = dict(payload=payload, tenant_id="t", access_scope="", cache_key_digest="key")
    assert ev.valid_cache_origin(origin, **params)
    origin["evidence"]["cited"][0]["source_doc"] = None
    assert not ev.valid_cache_origin(origin, **params)
