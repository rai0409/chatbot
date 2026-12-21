"""Short-lived references owned by one display app's serial worker."""

from dataclasses import dataclass
import re
import secrets
from time import monotonic


def valid_ref(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None


@dataclass(frozen=True, slots=True, repr=False)
class Target:
    tenant_id: str
    principal_id: str
    authority_id: str
    generation_id: str
    membership_revision: int
    policy_revision: int
    chunk_id: str
    binding_id: str
    proof: object | None = None


@dataclass(frozen=True, slots=True, repr=False)
class _Entry:
    target: Target
    deadline: float


class DisplayRefs:
    def __init__(self):
        self._entries: dict[str, _Entry] = {}

    def prepare(self, targets):
        """Reserve nothing until JSON serialization and final authorization succeed."""
        now = monotonic()
        self._entries = {k: v for k, v in self._entries.items() if now < v.deadline}
        if len(self._entries) + len(targets) > 4096:
            raise RuntimeError("Reference limit reached")
        batch = {}
        for target in targets:
            token = secrets.token_urlsafe(32)
            if not valid_ref(token) or token in self._entries or token in batch:
                raise RuntimeError("Reference generation failed")
            batch[token] = _Entry(target, now + 900)
        return batch

    def commit(self, batch):
        # Allocate before publication so a failure cannot expose a partial batch.
        updated = self._entries | batch
        now = monotonic()
        if (len(updated) > 4096 or len(updated) != len(self._entries) + len(batch)
                or any(now >= item.deadline for item in batch.values())):
            raise RuntimeError("Invalid reference batch")
        self._entries = updated

    def lookup(self, token):
        item = self._entries.get(token)
        if item is None or monotonic() >= item.deadline:
            return None
        return item.target

    def matches(self, token, current: Target):
        return self.lookup(token) == current

    def clear(self):
        self._entries.clear()
