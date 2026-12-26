"""Request barriers and untrusted legacy material in the isolated experiment."""
import asyncio
from threading import Event
from unittest.mock import Mock

import pytest

import config
import test_document_revocation_fixture as fixtures
from rag_core import answer_cache, document_policy, retrieval
from webapi import conversation_store
from webapi.api_auth import ApiAuthContext
from webapi.routers import chat

scenario = fixtures.scenario


@pytest.mark.parametrize("next_event", ["delta", "final"])
def test_inflight_sse_stops_at_the_next_boundary(scenario, monkeypatch, next_event):
    waiting, release = Event(), Event()
    audit = Mock()
    monkeypatch.setattr(chat, "append_audit_event", audit)

    def stream(question, **kwargs):
        answer = scenario.generate(question, **kwargs)
        yield "delta", {"text": "already sent amber-body"}
        waiting.set()
        assert release.wait(10)
        if next_event == "delta":
            yield "delta", {"text": "amber-continuation"}
        yield "final", answer

    async def observe():
        auth = ApiAuthContext(authenticated=True, key_fingerprint="synthetic")
        object.__setattr__(auth, "groups", ("shared",))
        with document_policy.bind(scenario.ledger, "default", "alice"):
            response = chat.chat_stream(chat.ChatRequest(question="synthetic"), auth)
            body = response.body_iterator
            first = await anext(body)
            assert "already sent amber-body" in first and "event: delta" in first
            pending = asyncio.create_task(anext(body, None))
            try:
                assert await asyncio.to_thread(waiting.wait, 10)
                scenario.ledger.set_read("default", "alice", "doc-A", False)
            finally:
                release.set()
            assert await pending is None
            assert not [chunk async for chunk in body]

    monkeypatch.setattr(chat, "answer_query_stream", stream)
    asyncio.run(observe())
    assert scenario.calls == [["a1", "a2", "b1"]]
    assert not answer_cache._CACHE
    audit.assert_not_called()


def test_normal_inflight_revocation_precedes_audit_and_cache(scenario, monkeypatch):
    def generate(*args, **kwargs):
        answer = scenario.generate(*args, **kwargs)
        scenario.ledger.set_read("default", "alice", "doc-A", False)
        return answer

    audit = Mock()
    monkeypatch.setattr(chat, "append_audit_event", audit)
    monkeypatch.setattr(chat, "answer_query_with_trace", generate)
    res = scenario.post("/chat")
    assert res.status_code == 403 and "amber" not in res.text
    assert scenario.calls == [["a1", "a2", "b1"]]
    assert not answer_cache._CACHE
    audit.assert_not_called()


def test_unverifiable_legacy_history_hidden_deletion_preserved(scenario, monkeypatch):
    monkeypatch.setenv("CONVERSATION_HISTORY_ENABLED", "1")
    conversation_store.append_turn("default", "synthetic", "old", question="synthetic", answer_text="amber-body")
    assert conversation_store.get_thread("default", "synthetic", "old")[0]["answer_text"] == "amber-body"
    scenario.ledger.set_read("default", "alice", "doc-A", False)
    for url in ["/chat/threads", "/chat/threads/old"]:
        response = scenario.client.get(url)
        assert response.status_code == 404 and "amber" not in response.text
    assert scenario.client.delete("/chat/threads/old").json()["deleted"] is True
    assert not conversation_store.get_thread("default", "synthetic", "old")


def test_search_and_approved_shortcuts(scenario, monkeypatch):
    def keyword(query, **kwargs):
        return retrieval.keyword_retrieve(query, kwargs["top_k"], tenant_id=kwargs["tenant_id"])

    monkeypatch.setattr(chat, "_embedding_client", lambda: None)
    monkeypatch.setattr(chat, "retrieve_chunks", keyword)
    monkeypatch.setattr(config, "APPROVED_QA_ENABLED", True)
    forbidden = Mock(side_effect=AssertionError("unscoped approved answer"))
    for name in ["lookup_approved_qa_exact", "_approved_qa_lookup", "_approved_exact_chat_lookup"]:
        monkeypatch.setattr(chat, name, forbidden)
    for allowed in [True, False, True]:
        scenario.ledger.set_read("default", "alice", "doc-A", allowed)
        result = scenario.client.post("/search", json={"query": "synthetic", "top_k": 10})
        assert result.status_code == 200
        assert ("amber-body" in result.text) is allowed
        assert ("amber-file.pdf" in result.text) is allowed
        assert "blue-body" in result.text and "blue-file.pdf" in result.text
        for route in ["/chat", "/chat/stream"]:
            reply = scenario.post(route)
            assert reply.status_code == 200
            assert ("amber-body" if allowed else "blue-body") in reply.text
    forbidden.assert_not_called()


def test_missing_evidence_cannot_revive_a_legacy_entry(scenario, monkeypatch):
    monkeypatch.setenv("AUDIT_EVIDENCE_ENABLED", "0")
    scenario.ledger.set_read("default", "alice", "doc-A", False)
    lookup = Mock(return_value={"answer_text": "amber-body", "profile_validation": {"passed": True}})
    monkeypatch.setattr(answer_cache, "get", lookup)
    for route in ["/chat", "/chat/stream"]:
        response = scenario.post(route)
        assert response.status_code == 200 and "amber" not in response.text and "blue-body" in response.text
    lookup.assert_not_called()


def test_shared_group_cannot_inspect_another_subjects_evidence(scenario):
    scenario.prefer_b = True
    rid = scenario.post("/chat").json()["request_id"]
    assert scenario.source("b1", request_id=rid).json()["evidence_found"]
    scenario.subject = "bob"
    other = scenario.source("b1", request_id=rid).json()
    assert "blue-body" in other["text"] and not other["evidence_found"]
    scenario.subject = "alice"
    scenario.ledger.set_read("default", "alice", "doc-A", False)
    later = scenario.source("b1", request_id=rid).json()
    assert "blue-body" in later["text"] and not later["evidence_found"]
