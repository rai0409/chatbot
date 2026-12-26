"""Request-bound document reads. Writers publish a fresh generation with every change."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event
from typing import Iterator, Protocol

Snapshot = tuple[str, frozenset[tuple[str, str]]]


class Ledger(Protocol):
    def snapshot(self, tenant: str, subject: str) -> Snapshot: ...


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def _collection(value: object) -> bool:
    return type(value) is str and (value == "" or _identifier(value))


def _read(ledger: Ledger, tenant: str, subject: str) -> Snapshot | None:
    if not _identifier(tenant) or not _identifier(subject):
        return None
    try:
        view = ledger.snapshot(tenant, subject)
        if type(view) is not tuple or len(view) != 2:
            return None
        generation, grants = view
        if not _identifier(generation) or type(grants) is not frozenset:
            return None
        if all(type(key) is tuple and len(key) == 2 and _collection(key[0]) and _identifier(key[1])
               for key in grants):
            return view
    except Exception:  # noqa: BLE001  Deny access without exposing ledger errors.
        return None
    return None


@dataclass(frozen=True)
class _Binding:
    ledger: Ledger
    tenant: str
    subject: str
    view: Snapshot | None
    # Shared across copied contexts, including the parallel keyword lane.
    expired: Event = field(default_factory=Event)


_binding: ContextVar[_Binding | None] = ContextVar("document_policy", default=None)


def prepare(ledger: Ledger, tenant: str, subject: str):
    """Read on a worker thread, then enter the binding in the request context."""
    return _install(_Binding(ledger, tenant, subject, _read(ledger, tenant, subject)))


bind = prepare


@contextmanager
def _install(state: _Binding) -> Iterator[None]:
    token = _binding.set(state)
    try:
        yield
    finally:
        state.expired.set()
        _binding.reset(token)


def active() -> bool:
    return _binding.get() is not None


def current(tenant: str) -> bool:
    state = _binding.get()
    if state is None:
        return True
    if not _identifier(tenant) or tenant != state.tenant or state.expired.is_set():
        return False
    if state.view is None or _read(state.ledger, tenant, state.subject) != state.view:
        state.expired.set()
    return not state.expired.is_set()


def frame_scope(tenant: str) -> tuple[str, Snapshot]:
    """Conservatively bind every frame to the original full read set.

    This also covers inputs used for generation but omitted from citations and
    answers reused from this exact cache scope. Never refresh a mixed answer
    into a narrower scope. The reservation must revalidate it transactionally.
    """
    state = _binding.get()
    if state is None or state.tenant != tenant or state.expired.is_set() or state.view is None:
        raise PermissionError("document authorization unavailable")
    return state.subject, state.view


def scope() -> str | None:
    state = _binding.get()
    if state is None or not current(state.tenant) or state.view is None:
        return None
    generation, grants = state.view
    encoded = json.dumps(["document-read-v1", state.tenant, state.subject, generation, sorted(grants)],
                         separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def allows(row: dict, collection: str | None = None) -> bool:
    state = _binding.get()
    if state is None:
        return True
    name = "" if collection is None else collection
    if not _collection(name) or not isinstance(row, dict) or not current(row.get("tenant_id")):
        return False
    label = row.get("collection")
    if label is not None and (not _collection(label) or label != name):
        return False
    uid = row.get("document_uid")
    return _identifier(uid) and state.view is not None and (name, uid) in state.view[1]


def readable_ids(tenant: str, collection: str | None) -> list[str]:
    state = _binding.get()
    name = "" if collection is None else collection
    if state is None or not current(tenant) or not _collection(name) or state.view is None:
        return []
    return sorted(uid for label, uid in state.view[1] if label == name)


def require_current() -> None:
    """Stop processing an in-flight answer (including a model retry)."""
    state = _binding.get()
    if state is not None and not current(state.tenant):
        raise PermissionError("document authorization unavailable")


def allows_indexed(row: dict, collection: str | None, *, vector_text: str | None = None) -> bool:
    """Check the raw keyword or Qdrant row before transforming it into a hit."""
    state = _binding.get()
    if not allows(row, collection):
        return False
    if state is None or not getattr(state.ledger, "require_authenticated_rows", False):
        return True
    from rag_core.document_index import authentic

    if vector_text is not None:
        if "text" in row or not authentic(dict(row, text=vector_text), "vector"):
            return False
    elif not authentic(row, "keyword"):
        return False
    generation = row.get("index_generation")
    if not _identifier(generation):
        return False
    try:
        latest = state.ledger.index_generation(state.tenant, row["document_uid"], collection or "")
    except Exception:  # noqa: BLE001  Expire the shared binding on any generation lookup failure.
        state.expired.set()
        return False
    return latest == generation
