"""Synthetic chat storage boundaries, including switches with old data present."""
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import config
from rag_core import answer_cache, answer_evidence, audit_log
from webapi import conversation_store as history, main
from webapi.routers import chat


@pytest.fixture
def limited(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RUNS_DIR", str(tmp_path))
    monkeypatch.setattr(config, "AUDIT_CHAT_ENABLED", True)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    monkeypatch.setenv("CONVERSATION_HISTORY_ENABLED", "true")
    monkeypatch.setenv("CONVERSATION_CONTEXT_ENABLED", "true")
    monkeypatch.delenv("API_AUTH_ENABLED", raising=False)
    return TestClient(main.app)


@pytest.mark.parametrize("mode", ["plain", "hash", "mask", "drop"])
def test_chat_boundary_precedes_chain(limited, monkeypatch, mode):
    monkeypatch.setenv("AUDIT_QUESTION_MODE", mode)
    token = audit_log._ACTOR.set({"key_fingerprint": "canary"})
    try:
        audit_log.append_audit_event("chat", {
            "tenant_id": "default", "request_id": "a" * 12, "question": "canary",
            "trace_id": "canary", "normalized_query": "canary", "actor": {"role": "canary"},
            "intent": "canary", "guard_reason": "canary", "review_reason": "canary",
            "error": "canary", "cited_source_docs": ["canary"], "citations_count": 1,
        })
        audit_log.append_audit_event("other", {"detail": "canary"})
    finally:
        audit_log._ACTOR.reset(token)
    path = audit_log._audit_path("chat")
    row = json.loads(path.read_text())
    assert "canary" not in path.read_text() and "question" not in row
    assert row["request_id"] == "a" * 12 and row["citations_count"] == 1
    assert audit_log.verify_chain(path)["ok"]
    assert json.loads(audit_log._audit_path("other").read_text())["actor"]["key_fingerprint"] == "canary"


def test_history_disabled_even_with_thread_and_cache(limited, monkeypatch):
    monkeypatch.setattr(config, "ANSWER_CACHE_ENABLED", True)
    monkeypatch.setattr(config, "APPROVED_QA_ENABLED", False)
    monkeypatch.setattr(chat, "ensure_openai_client", lambda **kw: None)
    trap = Mock(side_effect=AssertionError("forbidden storage access"))
    monkeypatch.setattr(history, "get_thread", trap)
    monkeypatch.setattr(answer_cache, "build_key", trap)
    monkeypatch.setattr(answer_cache, "get", trap)
    monkeypatch.setattr(answer_cache, "put", trap)
    fail = Mock(side_effect=RuntimeError("exception-canary"))
    monkeypatch.setattr(chat, "answer_query_with_trace", fail)
    monkeypatch.setattr(chat, "answer_query_stream", fail)
    body = {"question": "question-canary", "thread_id": "t1"}
    assert limited.get("/chat/threads").status_code == 404
    assert limited.post("/chat/threads", json=body).status_code == 404
    assert limited.post("/chat", json=body).status_code == 500
    assert "event: error" in limited.post("/chat/stream", json=body).text
    assert fail.call_count == 2
    trap.assert_not_called()
    assert "canary" not in audit_log._audit_path("chat").read_text()


@pytest.mark.parametrize("pg", [True, False])
def test_direct_writes_stop_before_storage(limited, monkeypatch, pg, tmp_path):
    monkeypatch.setattr(history, "_pg", lambda: pg)
    conn = Mock(side_effect=AssertionError("PG connection"))
    monkeypatch.setattr(history, "_pg_conn", conn)
    for append in (history.append_turn, history._pg_append_turn):
        with pytest.raises(ValueError, match="disabled"):
            append("default", "owner", "t1", question="q", answer_text="a", answer_mode=None,
                   abstained=False, citations_count=0)
    conn.assert_not_called()
    assert not (tmp_path / "conversations").exists()


def test_old_turn_can_still_be_redacted_and_deleted(limited, monkeypatch):
    monkeypatch.setenv("CHAT_STORAGE_MODE", "compat")
    assert limited.post("/chat/threads", json={"thread_id": "t1", "question": "q",
                        "answer_text": "old", "source_docs": ["old.pdf"], "citations_count": 1}).status_code == 200
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    assert history.redact_source_doc("default", "old.pdf") == 1
    assert history.get_thread("default", "anonymous", "t1")[0]["answer_text"] == history.REDACTED_NOTICE
    assert limited.delete("/chat/threads/t1").json()["deleted"]
    assert history.get_thread("default", "anonymous", "t1") == []


def test_direct_evidence_sink_rejects_invalid_identity(limited):
    assert not audit_log.append_evidence_audit_event({"request_id": "raw/path", "question": "canary"})
    assert not answer_evidence.evidence_path().exists()


def test_scoped_feedback_requires_linked_evidence(limited, monkeypatch):
    from rag_core import records, runtime_settings
    from webapi.api_auth import ApiAuthContext
    from webapi.rate_limit import require_api_auth_rate_limited

    tenant = "team.dev"
    assert runtime_settings.TENANT_RE.fullmatch(tenant)
    monkeypatch.setattr(config, "RECORD_LEVEL_DEFAULT", "standard")
    monkeypatch.setattr(config, "RECORDS_DIR", "")
    monkeypatch.setenv("RETRIEVAL_ACL_SCOPED", "1")
    monkeypatch.delenv("FEEDBACK_TOKEN_SECRET", raising=False)
    principal = ApiAuthContext(authenticated=True, tenant_authorization_enabled=True, allowed_tenants=frozenset({tenant}))
    object.__setattr__(principal, "groups", ("a",))
    monkeypatch.setitem(main.app.dependency_overrides, require_api_auth_rate_limited, lambda: principal)
    rid = answer_evidence.new_request_id()
    row = records.record_interaction(tenant_id=tenant, request_id=rid, trace_id="client")
    audit_log.append_audit_event("chat", {"tenant_id": tenant, "request_id": rid})
    assert json.loads(audit_log._audit_path("chat").read_text())["tenant_id"] == tenant
    proof = answer_evidence.build_evidence(request_id=rid, tenant_id=tenant, payload={"answer_text": "text"},
                                           access_scope=answer_cache.access_scope_digest(principal))
    assert answer_evidence.record_evidence(proof)
    try:
        body = {"request_id": rid, "tenant_id": tenant, "feedback_token": "client"}
        for scope, rating, expected in (("a", "good", True), ("b", "bad", False)):
            object.__setattr__(principal, "groups", (scope,))
            response = limited.post("/chat/feedback", json={**body, "feedback_type": rating})
            assert response.json()["linked"] is expected
        assert records.get_record(row["id"])["feedback"]["type"] == "good"
        object.__setattr__(principal, "groups", ("a",))
        monkeypatch.setenv("CHAT_STORAGE_MODE", "compat")
        delayed = limited.post("/chat/threads", json={"question": "q", "answer_text": "text",
                              "tenant_id": tenant, "request_id": rid, "thread_id": "delayed"})
        assert delayed.status_code == 404
    finally:
        answer_evidence.clear_recent()
