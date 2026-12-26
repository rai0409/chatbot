import pytest

from rag_core.chat_storage_policy import minimal_storage


@pytest.mark.parametrize("value, limited", [(None, False), ("compat", False), (" CoMPaT ", False),
                                            ("minimal", True), (" MINIMAL ", True), ("", True),
                                            ("  ", True), ("invalid", True)])
def test_process_ceiling(monkeypatch, value, limited):
    if value is None:
        monkeypatch.delenv("CHAT_STORAGE_MODE", raising=False)
    else:
        monkeypatch.setenv("CHAT_STORAGE_MODE", value)
    assert minimal_storage() is limited
