"""Synthetic dispatch boundary tests. Never construct an external client."""
from types import SimpleNamespace as NS

import pytest

import config
from rag_core import document_policy as policy, llm, qa
from rag_grounded import Chunk


class Ledger:
    revoked = False

    def snapshot(self, tenant, subject):
        if self.revoked:
            return ("revoked", frozenset())
        return ("initial", frozenset({("", "A")}))


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    for name, value in dict(GROUNDING_VERIFY_ENABLED=True, GROUNDING_LLM_REJECT=True, LLM_ENABLED=True,
                            LLM_FEATURES=["generate", "verify", "rewrite"], CHAT_GENERATION_MODE="llm",
                            CHAT_COMPLETION_MAX_RETRIES=1, CHAT_COMPLETION_RETRY_BACKOFF_SECONDS=0,
                            RUNS_DIR=str(tmp_path)).items():
        monkeypatch.setattr(config, name, value)
    profile = NS(max_tokens=512, timeout_seconds=1, model="synthetic")
    def invoke(feature, tenant, callback, *, client, **kwargs):
        return callback(client, profile)
    monkeypatch.setattr(qa.llm_gateway, "invoke", invoke)
    monkeypatch.setattr(qa.llm_gateway, "invoke_stream", invoke)


@pytest.mark.parametrize("stream", [False, True])
def test_no_post_revoke_verify(enabled, monkeypatch, stream):
    ledger = Ledger()
    q = "パスワードの変更頻度は？"
    chunk = Chunk(id="a", text="パスワードは90日ごとに変更します。 amber-body", source_doc="amber-file.pdf", source_pages=(1,))
    state = qa._RetrievalTraceState(q, "faq", "faq", q, q, [], [chunk], [chunk], None, False)
    monkeypatch.setattr(qa, "_build_retrieval_trace", lambda *a, **kw: ({}, state, kw["started_at"]))
    calls = []
    def create(**kwargs):
        calls.append((ledger.revoked, "amber-body" in str(kwargs["messages"])))
        if not ledger.revoked:
            ledger.revoked = True
            answer = NS(content="- パスワードは90日ごとに変更します。 [S1]")
            return [NS(choices=[NS(delta=answer)])] if stream else NS(choices=[NS(message=answer)])
        return NS(choices=[NS(message=NS(content='{"supported": true}'))])
    client = NS(chat=NS(completions=NS(create=create)))
    with policy.bind(ledger, "default", "alice"), pytest.raises(PermissionError):
        if stream:
            list(qa.answer_query_stream(q, client=client))
        else:
            qa._answer_query_impl(q, client=client)
    assert calls == [(False, True)]


@pytest.mark.parametrize("feature", ["verify", "rewrite"])
def test_no_post_revoke_retry(enabled, feature):
    ledger = Ledger()
    calls = []
    def create(**kwargs):
        calls.append((ledger.revoked, "amber-body" in str(kwargs["messages"])))
        ledger.revoked = True
        raise TimeoutError("synthetic")
    client = NS(chat=NS(completions=NS(create=create)))
    with policy.bind(ledger, "default", "alice"), pytest.raises((TimeoutError, PermissionError)):
        llm.complete([{"role": "user", "content": "amber-body"}], feature=feature, client=client)
    assert calls == [(False, True)]
