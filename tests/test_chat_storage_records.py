"""Storage ceiling and feedback joins for synthetic records."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import config
from rag_core import audit_log, records


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    monkeypatch.setattr(config, "RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(config, "RUNTIME_SETTINGS_DIR", "")
    monkeypatch.setattr(config, "RECORDS_DIR", "")
    monkeypatch.setattr(config, "RECORDS_HASH_SALT", "")
    monkeypatch.setattr(config, "RECORD_LEVEL_DEFAULT", "detailed")
    monkeypatch.setattr(config, "RECORD_LEVEL_MAX", "detailed")
    monkeypatch.setattr(config, "AUDIT_CHAT_ENABLED", True)


def test_lower_ceiling_and_opt_out_do_not_create_records(monkeypatch):
    monkeypatch.setattr(config, "RECORD_LEVEL_MAX", "off")
    assert records.record_interaction(tenant_id="a", user="visitor") is None
    assert not records.records_dir().exists()
    monkeypatch.setattr(config, "RECORD_LEVEL_MAX", "standard")
    records.set_level("off", by="admin", reason="test", tenant_id="a")
    assert records.record_interaction(tenant_id="a", user="visitor") is None
    assert not records.records_dir().exists()
    assert records.effective_level("b") == "anonymous"


def test_preserves_existing_requests_but_not_their_effect(monkeypatch):
    monkeypatch.setenv("CHAT_STORAGE_MODE", "compat")
    records.set_level("standard", by="admin", reason="test", tenant_id="a")
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    view = records.level_overview()
    assert view["tenants"]["a"] == {"requested": "standard", "effective": "anonymous"}
    assert view["global"] == "detailed" and view["effective"] == view["ceiling"] == "anonymous"
    with pytest.raises(records.RecordError):
        records.set_level("detailed", by="admin", reason="test", tenant_id="a")
    assert records.requested_level("a") == "standard"


@pytest.mark.parametrize("mode", ["minimal", "", "invalid"])
def test_new_rows_keep_only_approved_statistics(monkeypatch, mode):
    monkeypatch.setenv("CHAT_STORAGE_MODE", mode)
    marker = "sensitive-canary"
    row = records.record_interaction(
        tenant_id="a", user=marker, request_id="a" * 12, trace_id=marker,
        question=marker, answer_text=marker, citations=[{"source_doc": marker}],
        client_ip=marker, user_agent=marker, answer_mode="grounded", generation_mode="llm",
        source="stream", intent="faq", latency_ms=125)
    assert row["level"] == "anonymous" and row["user"] == records.pseudonym(marker)
    assert row["answer_mode"] == "grounded" and row["generation_mode"] == "llm"
    assert row["source"] == "stream" and row["intent"] == "faq" and row["latency_ms"] == 125
    assert row["citations_count"] == 1 and row["request_id"] == "a" * 12
    assert not {"trace_id", "question", "answer_text", "ip", "user_agent", "citations"} & row.keys()
    invalid = records.record_interaction(
        tenant_id="a", request_id=marker, answer_mode=marker, source=marker, guard_reason=marker,
        generation_mode=marker, intent={"secret": marker}, question_type=[marker], latency_ms=marker)
    assert invalid["request_id"] is None and invalid["guard_reason"] == "other"
    assert list(records.iter_records()) == [row, invalid]
    assert marker not in json.dumps(list(records.iter_records()))
    assert records.stats()["abstained"] == 1


def test_feedback_requires_the_request_id_and_same_tenant_after_switch(monkeypatch):
    key = "ab" * 16
    a, b = [records.record_interaction(tenant_id=t, request_id=key, trace_id="client") for t in ("a", "b")]
    for tenant, request, verdict in (("a", key, "good"), ("b", key, "bad"), ("a", "other", "bad")):
        assert audit_log.append_feedback_audit_event(
            {"tenant_id": tenant, "request_id": request, "feedback_type": verdict,
             "trace_id": key, "feedback_token": key})
    monkeypatch.setenv("CHAT_STORAGE_MODE", "compat")
    assert records.get_record(a["id"])["feedback"]["type"] == "good"
    assert records.get_record(b["id"])["feedback"]["type"] == "bad"
    assert records.stats(tenants=["a"])["feedback"] == {"good": 1}
    assert records.list_records(tenants=["b"], feedback="good")["total"] == 0


def test_retention_still_applies(monkeypatch):
    monkeypatch.setattr(config, "RECORDS_RETENTION_DAYS", 2)
    now = datetime.now(timezone.utc)
    records.record_interaction(tenant_id="a", user="visitor", now=now - timedelta(days=3))
    assert records.purge(now=now, dry_run=False, action="anonymize")["records_anonymized"] == 1
    assert "user" not in next(records.iter_records())
    assert records.purge(now=now, dry_run=False, action="delete")["files_deleted"] == 1
    assert not list(records.iter_records())


def test_unsafe_tenant_fails_before_file_creation():
    with pytest.raises(records.RecordError):
        records.record_interaction(tenant_id="unsafe/path", user="visitor")
    assert not records.records_dir().exists()
