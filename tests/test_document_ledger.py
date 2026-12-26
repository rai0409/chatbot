"""No database required; positive and transactional cases run in integration/."""
import pytest

from rag_core.document_policy import bind, current, readable_ids
from webapi.document_ledger import Ledger


@pytest.mark.parametrize("invalid", [None, "", "a" * 16, "F" * 64, " " + "e" * 64])
def test_audit_fingerprints_and_malformed_references_rejected(invalid):
    with pytest.raises(PermissionError):
        Ledger().snapshot("default", invalid)


def test_missing_policy_connection_fails_closed(monkeypatch):
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    with bind(Ledger(), "default", "e" * 64):
        assert not current("default")
        assert not readable_ids("default", "")
