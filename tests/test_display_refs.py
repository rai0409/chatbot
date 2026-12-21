"""Single-worker publication, deadlines and identity binding."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from webapi import display_refs as refs


TARGET = refs.Target("org", "actor", "db", "generation", 1, 2, "chunk", "binding")


@pytest.fixture
def table(monkeypatch):
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(refs, "monotonic", clock)
    return refs.DisplayRefs(), clock


def publish(store, count=1):
    batch = store.prepare([TARGET] * count)
    assert len(batch) == count and all(store.lookup(token) is None for token in batch)
    store.commit(batch)
    return list(batch)


def test_deadline_is_exclusive_and_fixed(table):
    store, clock = table
    token, = publish(store)
    clock.return_value = 899.999
    assert store.lookup(token) == TARGET
    clock.return_value = 900
    assert store.lookup(token) is None
    assert not store.matches(token, TARGET)


def test_expired_before_publication(table):
    store, clock = table
    batch = store.prepare([TARGET, TARGET])
    clock.return_value = 900
    with pytest.raises(RuntimeError):
        store.commit(batch)
    assert not store._entries


def test_capacity_and_reclamation(table):
    store, clock = table
    old = publish(store, 4095)
    clock.return_value = 1
    with pytest.raises(RuntimeError):
        store.prepare([TARGET, TARGET])
    last, = publish(store)
    with pytest.raises(RuntimeError):
        store.prepare([TARGET])
    assert len(store._entries) == 4096
    assert all(store.matches(token, TARGET) for token in old + [last])
    clock.return_value = 900
    fresh = publish(store, 2)
    assert set(store._entries) == {last, *fresh}
    assert store.matches(last, TARGET)


@pytest.mark.parametrize("fault", ["existing", "within_batch", "generator", "malformed"])
def test_batch_failure_keeps_previous(table, monkeypatch, fault):
    store, _ = table
    old, = publish(store)
    before = store._entries.copy()
    first = refs.secrets.token_urlsafe(32)
    second = {"existing": old, "within_batch": first,
              "generator": RuntimeError(), "malformed": ""}[fault]
    generate = Mock(side_effect=[first, second])
    monkeypatch.setattr(refs.secrets, "token_urlsafe", generate)
    with pytest.raises(RuntimeError):
        store.prepare([TARGET, TARGET])
    assert generate.call_count == 2 and all(c.args == (32,) for c in generate.call_args_list)
    assert store._entries == before and store.lookup(first) is None
    assert store.matches(old, TARGET)


@pytest.mark.parametrize("name", [
    "tenant_id", "principal_id", "authority_id", "generation_id", "membership_revision",
    "policy_revision", "chunk_id", "binding_id",
])
def test_each_binding_field(table, name):
    store, _ = table
    token, = publish(store)
    current = replace(TARGET, **{name: 3 if name.endswith("revision") else "changed"})
    assert not store.matches(token, current)
    assert store.matches(token, TARGET)
    store.clear()
    assert store.lookup(token) is None
