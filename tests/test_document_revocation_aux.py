"""No provider receives a new request for expired evidence, even on retry."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import config
from rag_core import document_policy, llm, qa
from test_document_revocation_fixture import Ledger


def test_expired_evidence_never_enters_grounding(monkeypatch):
    ledger = Ledger()
    ledger.set_read("default", "alice", "doc-A", True)
    verify = Mock()
    monkeypatch.setattr(qa.grounding, "verify_answer", verify)
    monkeypatch.setattr(config, "GROUNDING_VERIFY_ENABLED", True)
    monkeypatch.setattr(qa, "validate_output", lambda *args: True)
    monkeypatch.setattr(qa, "_generated_answer_type_supported", lambda *args: True)
    with document_policy.bind(ledger, "default", "alice"):
        ledger.set_read("default", "alice", "doc-A", False)
        with pytest.raises(PermissionError):
            qa._finalize_generated_answer("amber-body", "synthetic", [], "other")
    verify.assert_not_called()


@pytest.mark.parametrize("feature", ["verify", "rewrite"])
@pytest.mark.parametrize("when", ["before", "retry", "wrong_tenant"])
def test_check_each_auxiliary_attempt(monkeypatch, feature, when):
    ledger = Ledger()
    ledger.set_read("default", "alice", "doc-A", True)
    monkeypatch.setattr(llm, "check", lambda *args: SimpleNamespace(allowed=True))
    monkeypatch.setattr(config, "CHAT_COMPLETION_MAX_RETRIES", 1)
    monkeypatch.setattr(config, "CHAT_COMPLETION_RETRY_BACKOFF_SECONDS", 0)
    attempts = []

    def create(**kwargs):
        attempts.append(kwargs["messages"])
        ledger.set_read("default", "alice", "doc-A", False)
        raise TimeoutError("synthetic")

    def invoke(feature, tenant, call, **kwargs):
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        return call(client, SimpleNamespace(max_tokens=64, timeout_seconds=1, model="synthetic"))

    monkeypatch.setattr(llm.llm_gateway, "invoke", invoke)
    with document_policy.bind(ledger, "default", "alice"):
        if when == "before":
            ledger.set_read("default", "alice", "doc-A", False)
        with pytest.raises(PermissionError):
            llm.complete([{"content": "amber-body"}], feature=feature,
                         tenant_id="other" if when == "wrong_tenant" else "default")
    assert len(attempts) == int(when == "retry")
