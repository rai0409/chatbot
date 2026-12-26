"""Synthetic end-to-end requests. No real credentials, model, service or user data."""
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

import config
from rag_core import answer_cache, answer_evidence, retrieval
import test_document_revocation_fixture as fixtures
from test_document_revocation_fixture import Ledger, ROWS
from webapi import chat_support
from webapi.routers import chat_source

scenario = fixtures.scenario
PATHS = ("/chat", "/chat/stream")


def _no_amber(output):
    for marker in ("amber-body", "amber-continuation", "amber-file.pdf", "doc-A"):
        assert marker not in output


@pytest.mark.parametrize("marker", ["amber-body", "amber-file.pdf"])
def test_leak_check_rejects_synthetic_text_and_metadata(marker):
    with pytest.raises(AssertionError):
        _no_amber(json.dumps({"debug": [marker]}))


def _payload(response):
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        assert "event: error" not in response.text
        events = response.text.split("event: final\ndata: ")
        assert len(events) == 2, response.text
        return json.loads(events[1].split("\n\n")[0])
    return response.json()


def _answer(case, path, chunk, *, hit=False):
    before = len(case.calls)
    response = case.post(path)
    payload = _payload(response)
    assert len(case.calls) - before == (0 if hit else 1)
    expected = ROWS[chunk]
    assert expected["text"] in payload["answer_text"]
    citation, = payload["citations"]
    assert citation["chunk_id"] == chunk and citation["source_doc"] == expected["source_doc"]
    assert citation["source_pages"] == [1]
    if chunk == "b1" and case.calls[-1] == ["b1"]:
        _no_amber(response.text)
    rid = payload["request_id"]
    record = answer_evidence.lookup_evidence_diagnostic(rid, case.tenant)
    assert record and record["served_from_cache"] is hit
    return rid


def _hidden(case, key, **params):
    denied = case.source(key, **params)
    missing = case.source("not-present", **params)
    assert denied.status_code == missing.status_code == 404
    assert denied.json() == missing.json() == {"detail": "source not found"}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("prefer_b", [False, True], ids=["merged-citation", "uncited-selected"])
def test_revoke_one_document_without_changing_question_subject_or_content(scenario, path, prefer_b, caplog):
    case = scenario
    case.prefer_b = prefer_b
    first = "b1" if prefer_b else "a1"
    rid = _answer(case, path, first)
    assert case.calls == [["a1", "a2", "b1"]]
    cached = _answer(case, path, first, hit=True)
    evidence = answer_evidence.lookup_evidence_diagnostic(cached, "default")
    assert evidence["origin_request_id"] == rid
    assert set(evidence["selected_context_chunk_ids"]) == {"a1", "a2", "b1"}
    assert evidence["cited"][0]["member_chunk_ids"] == (["b1"] if prefer_b else ["a1", "a2"])
    for key in ("a1", "a2", "b1"):
        source = case.source(key, request_id=rid, number=1)
        assert source.status_code == 200 and source.json()["text"] == ROWS[key]["text"]
        assert source.json()["cited"] is ((key == "b1") == prefer_b)
        if key == first:
            assert source.json()["stale"] is False
    caplog.clear()
    case.ledger.set_read("default", "alice", "doc-A", False)
    answer_evidence.clear_recent()  # disk lookup, including the original answer and its cache hit
    for key in ("a1", "a2"):
        for params in ({}, {"number": 1}, {"request_id": rid}, {"request_id": cached, "number": 1},
                       {"request_id": "missing"}):
            _hidden(case, key, **params)
    assert case.source("b1").json()["text"] == ROWS["b1"]["text"]
    rid_b = _answer(case, path, "b1")
    assert case.calls[-1] == ["b1"]
    _answer(case, path, "b1", hit=True)
    verified = case.source("b1", request_id=rid_b, number=1).json()
    assert verified["text"] == ROWS["b1"]["text"] and verified["cited"] and verified["stale"] is False
    _no_amber(caplog.text)
    case.ledger.set_read("default", "alice", "doc-A", True)
    _answer(case, path, first)
    assert case.calls[-1] == ["a1", "a2", "b1"]
    assert case.source("a1", request_id=rid).json()["text"] == ROWS["a1"]["text"]


def test_same_scope_and_document_name_do_not_grant_access(scenario):
    case = scenario
    rid = _answer(case, "/chat", "a1")
    _hidden(case, "unknown")
    _hidden(case, "other")
    case.subject = "bob"
    _hidden(case, "a1", request_id=rid)
    _answer(case, "/chat/stream", "b1")
    assert case.calls[-1] == ["b1"]
    assert case.source("other", tenant_id="other").status_code == 403
    case.tenant, case.subject = "other", "alice"
    _hidden(case, "other")
    case.ledger.set_read("other", "alice", "doc-A", True)
    _hidden(case, "a1")
    _answer(case, "/chat", "other")
    assert case.calls[-1] == ["other"]
    assert case.source("other").json()["text"] == ROWS["other"]["text"]


@pytest.mark.parametrize("problem", ["anonymous", "unlisted", "offline", "generation"])
def test_unknown_access_cannot_reuse_a_warm_answer(scenario, problem):
    case = scenario
    rid = _answer(case, "/chat", "a1")
    _answer(case, "/chat/stream", "a1", hit=True)
    if problem in ("anonymous", "unlisted"):
        case.subject = None if problem == "anonymous" else "unlisted"
    else:
        case.ledger.fault = problem
    _hidden(case, "a1", request_id=rid)
    _hidden(case, "b1")
    for path in PATHS:
        response = case.post(path)
        _no_amber(response.text)
        assert "blue-body" not in response.text and "blue-file.pdf" not in response.text
        if problem == "unlisted":
            assert not _payload(response)["citations"]
        else:
            assert response.status_code == 403
    assert not any(case.calls[1:])


def test_reloaded_authority_and_prior_cache_entries(scenario, monkeypatch):
    case = scenario
    rid = _answer(case, "/chat", "a1")
    _answer(case, "/chat", "a1", hit=True)
    case.ledger = Ledger()
    case.ledger.set_read("default", "alice", "doc-B", True)
    answer_evidence.clear_recent()
    _hidden(case, "a1", request_id=rid)
    _answer(case, "/chat/stream", "b1")
    assert case.calls[-1] == ["b1"]
    # Legacy value with no server evidence, even if found under the current key.
    old = {"answer_text": ROWS["a1"]["text"], "citations": [],
           "profile_validation": {"passed": True, "skipped": False}}
    get = Mock(return_value=old)
    monkeypatch.setattr(answer_cache, "get", get)
    _answer(case, "/chat", "b1")
    get.assert_called_once()


def test_minimal_neither_uses_nor_replaces_compat_value(scenario, monkeypatch):
    case = scenario
    _answer(case, "/chat", "a1")
    _answer(case, "/chat", "a1", hit=True)
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    for method in ("get", "put"):
        monkeypatch.setattr(answer_cache, method, Mock(side_effect=AssertionError("minimal used cache")))
    _answer(case, "/chat/stream", "a1")
    case.ledger.set_read("default", "alice", "doc-A", False)
    _answer(case, "/chat", "b1")
    assert case.calls[-1] == ["b1"]
    answer_cache.get.assert_not_called()
    answer_cache.put.assert_not_called()


def test_source_collection_and_approved_fallback_require_current_grant(scenario, monkeypatch, tmp_path):
    case = scenario
    stage = "synthetic_stage"
    path = Path(retrieval.collection_corpus_path(stage))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**ROWS["a1"], "text": "staging-only"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(chat_support.ingestion_jobs, "staging_collection_status", lambda *a, **kw: {"allowed": True})
    _hidden(case, "a1", collection=stage)
    case.ledger.set_read("default", "alice", "doc-A", True, stage)
    assert case.source("a1", collection=stage).json()["text"] == "staging-only"
    case.ledger.set_read("default", "alice", "doc-A", False, stage)
    _hidden(case, "a1", collection=stage)
    assert case.source("a1").json()["text"] == ROWS["a1"]["text"]
    # Approved pair exists in the approved store, but has no stable, authorized document ID.
    qa = {"qa_id": "pair", "question": "synthetic?", "approved_answer": "restricted-pair",
          "approved_citations": [{"source_doc": "amber-file.pdf", "source_pages": [1], "title": "FAQ"}],
          "tenant_id": "default", "doc_version": "v1", "status": "approved"}
    qa_path = tmp_path / "approved.jsonl"
    qa_path.write_text(json.dumps(qa) + "\n", encoding="utf-8")
    monkeypatch.setattr(config, "APPROVED_QA_PATH", str(qa_path))
    monkeypatch.setattr(config, "APPROVED_QA_ENABLED", True)
    key = "approved_qa_pair:pair"
    assert "restricted-pair" in chat_source._approved_source_row(key, "default")["text"]
    _hidden(case, key)


def _after_restart(root):
    """New interpreter, fresh in-memory caches and authority, same synthetic corpus and audit file."""
    root = Path(root)
    with pytest.MonkeyPatch.context() as patch, fixtures.synthetic_case(patch, root) as case:
        case.ledger.set_read("default", "alice", "doc-A", False)
        old = json.loads((root / "prior.json").read_text(encoding="utf-8"))
        rid = old[answer_cache.ORIGIN_FIELD]["request_id"]
        from_disk = answer_evidence.lookup_evidence_diagnostic(rid, case.tenant)
        assert from_disk and from_disk["cited"][0]["chunk_id"] == "a1"
        _hidden(case, "a1", request_id=rid, number=1)
        # Simulate a remote store returning the entire prior answer despite the changed cache key.
        get = Mock(return_value=old)
        patch.setattr(answer_cache, "get", get)
        _answer(case, "/chat/stream", "b1")
        assert case.calls == [["b1"]]
        get.assert_called_once()


def test_prior_evidence_and_cache_across_interpreter_restart(scenario, tmp_path):
    rid = _answer(scenario, "/chat", "a1")
    _answer(scenario, "/chat/stream", "a1", hit=True)
    (_, old), = answer_cache._CACHE.values()
    assert old[answer_cache.ORIGIN_FIELD]["request_id"] == rid
    (tmp_path / "prior.json").write_text(json.dumps(old), encoding="utf-8")
    home, scratch = tmp_path / "home", tmp_path / "tmp"
    home.mkdir()
    scratch.mkdir()
    env = {"HOME": str(home), "TMPDIR": str(scratch), "PATH": os.defpath, "APP_ENV": "development",
           "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "OMP_NUM_THREADS": "1",
           "OPENBLAS_NUM_THREADS": "1", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    script = ("import sys; sys.path.insert(0, 'tests'); "
              "from test_document_revocation_http import _after_restart; _after_restart(sys.argv[1])")
    subprocess.run([sys.executable, "-c", script, str(tmp_path)], cwd=Path(__file__).resolve().parents[1],
                   env=env, timeout=90, check=True)
