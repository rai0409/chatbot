"""Synthetic storage transitions, without a Redis server or shared cache state."""
from collections import OrderedDict
from unittest.mock import Mock

import pytest

import config
from rag_core import answer_cache
from webapi import state_backend


@pytest.mark.parametrize("backend", ["local", "redis"])
@pytest.mark.parametrize("mode", ["minimal", "unknown"])
def test_restricted_read_write_bypasses_existing_cache(monkeypatch, backend, mode):
    monkeypatch.setattr(config, "ANSWER_CACHE_ENABLED", True)
    monkeypatch.setenv("ANSWER_CACHE_BACKEND", backend)
    monkeypatch.setenv("CHAT_STORAGE_MODE", "compat")
    local = OrderedDict()
    monkeypatch.setattr(answer_cache, "_CACHE", local)
    remote = {}
    redis = Mock()
    redis.get.side_effect = remote.get
    redis.set.side_effect = lambda key, value, ex: remote.update({key: value})
    factory = Mock(return_value=redis)
    monkeypatch.setattr(state_backend, "redis_client", factory)

    key = ("tenant", "question")
    old = {"answer_text": "earlier", "citations": [{"source_doc": "earlier.pdf"}]}
    answer_cache.put(key, old)
    assert answer_cache.get(key) == old
    before = (list(local.items()), dict(remote))
    factory.reset_mock()
    redis.reset_mock()
    with monkeypatch.context() as guard:
        guard.setenv("CHAT_STORAGE_MODE", mode)
        lock = Mock()
        guard.setattr(answer_cache, "_LOCK", lock)
        assert not answer_cache.enabled()
        assert answer_cache.get(key) is None
        answer_cache.put(key, {"answer_text": "replacement"})
        answer_cache.put(("tenant", "new question"), {"answer_text": "new"})
        assert not lock.mock_calls
        factory.assert_not_called()
        assert not redis.mock_calls
        assert (list(local.items()), remote) == before
    assert answer_cache.get(key) == old
    assert answer_cache.get(("tenant", "new question")) is None
