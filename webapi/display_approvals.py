"""Internal display-field approvals. A grant never substitutes for document ACLs.

Callers own authentication, role assignment, verified source values and clocks.
Only hashes of scoped plans and actor IDs are stored in the single-host ledger.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid


class ApprovalDenied(Exception):
    """Never include a value, identity or field contents in an error."""


def _must(value):
    if not value:
        raise ApprovalDenied("Display approval unavailable")


def _positive(n):
    return type(n) is int and 0 < n < 2**63


def _label(x):
    return (type(x) is str and 1 <= len(x) <= 512 and x.strip() == x and x != "*"
            and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", x))


def _hex(x, n=64):
    return type(x) is str and len(x) == n and re.fullmatch("[0-9a-f]+", x)


def _hash(obj):
    return sha256(json.dumps(obj, sort_keys=True, ensure_ascii=True,
                             allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _actor(value):
    _must(type(value) is str and re.fullmatch(r"oidc:v1:[0-9a-f]{64}", value))
    return _hash(["reviewer-v1", value])


@dataclass(frozen=True, slots=True, repr=False)
class FieldPlan:
    tenant_id: str
    authority_id: str
    generation_id: str
    binding_id: str
    column: int
    field_type: str
    start: int
    end: int
    value_sha256: str
    display_sha256: str
    policy_sha256: str
    detection_sha256: str

    def keys(self):
        _must(_label(self.tenant_id) and _label(self.generation_id))
        _must(_hex(self.authority_id, 32))
        for h in (self.binding_id, self.value_sha256, self.display_sha256,
                  self.policy_sha256, self.detection_sha256):
            _must(_hex(h))
        _must(type(self.field_type) is str and self.field_type in
              ("department", "receipt", "product_code", "lot_number", "serial_number"))
        _must(type(self.column) is int and 0 <= self.column < 2**31)
        _must(type(self.start) is int and _positive(self.end) and 0 <= self.start < self.end)
        # One current revision per registered column, even if its purpose changes.
        key = _hash(["field-v1", self.tenant_id, self.authority_id,
                     self.generation_id, self.binding_id, self.column])
        return key, _hash(["display-v1", asdict(self)])


@dataclass(frozen=True, slots=True, repr=False)
class Stamp:
    ledger_id: str
    slot: str
    plan_hash: str
    revision: int


_SCHEMA = """CREATE TABLE events(
 slot TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=1),
 plan_hash TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('request','approve','withdraw')),
 actor_hash TEXT NOT NULL, issued INTEGER NOT NULL, until_time INTEGER NOT NULL,
 PRIMARY KEY(slot,revision)) STRICT"""


def _path(p):
    _must(isinstance(p, Path) and p.is_absolute() and p.resolve() == p)
    _must(p.parent.is_dir() and p.parent.stat().st_uid == os.getuid()
          and not p.parent.stat().st_mode & 0o077)
    for suffix in ("-wal", "-shm", "-journal"):
        _must(not Path(str(p)+suffix).is_symlink())


def _authority(db):
    row = db.execute("SELECT ledger_id FROM identity_v1").fetchall()
    _must(len(row) == 1 and _hex(row[0][0], 32))
    return row[0][0]


def _connect(p, write):
    _path(p)
    st = p.stat()
    _must(p.is_file() and st.st_nlink == 1 and st.st_uid == os.getuid()
          and not st.st_mode & 0o077)
    return sqlite3.connect(p.as_uri()+("?mode=rw" if write else "?mode=ro"),
                           timeout=2, uri=True, isolation_level=None)


def initialize(path):
    """Provision once in a trusted private directory. Pin the returned ID externally."""
    try:
        _path(path)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        ident = uuid.uuid4().hex
        with closing(_connect(path, True)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE identity_v1(ledger_id TEXT PRIMARY KEY) STRICT")
            db.execute("INSERT INTO identity_v1 VALUES(?)", (ident,))
            db.execute(_SCHEMA)
            db.execute("COMMIT")
        return ident
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        raise ApprovalDenied("Cannot initialize approval store") from None


@dataclass(frozen=True, slots=True, repr=False)
class Ledger:
    path: Path
    ledger_id: str
    tenant: str
    authority_id: str
    submitters: frozenset[str]
    reviewers: frozenset[str]

    def __post_init__(self):
        _must(_hex(self.ledger_id, 32) and _hex(self.authority_id, 32) and _label(self.tenant))
        for group in (self.submitters, self.reviewers):
            _must(type(group) is frozenset)
            for actor in group:
                _actor(actor)
        _must(self.submitters.isdisjoint(self.reviewers))

    @contextmanager
    def _transaction(self, write):
        try:
            with closing(_connect(self.path, write)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                _must(_authority(db) == self.ledger_id)
                yield db
                db.execute("COMMIT")
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            raise ApprovalDenied("Display approval unavailable") from None

    def _keys(self, plan):
        _must(type(plan) is FieldPlan and plan.tenant_id == self.tenant
              and plan.authority_id == self.authority_id)
        return plan.keys()

    @staticmethod
    def _last(db, slot):
        return db.execute("SELECT revision,plan_hash,action,actor_hash,issued,until_time "
                          "FROM events WHERE slot=? ORDER BY revision DESC LIMIT 1",
                          (slot,)).fetchone()

    def change(self, plan, *, actor, action, expected_revision, now, until=None):
        """Trusted management path only. Times are integer UTC Unix seconds."""
        slot, digest = self._keys(plan)
        who = _actor(actor)
        _must(type(expected_revision) is int and 0 <= expected_revision < 2**63-1)
        _must(_positive(now) and type(action) is str)
        with self._transaction(True) as db:
            old = self._last(db, slot)
            _must(expected_revision == (old[0] if old else 0))
            _must(not old or now >= old[4])
            if action == "request":
                _must(actor in self.submitters and _positive(until) and now < until)
                _must(not old or old[2] == "withdraw" or now >= old[5])
            else:
                _must(actor in self.reviewers and until is None and old and old[1] == digest)
                until = old[5]
                if action == "approve":
                    _must(old[2] == "request" and old[3] != who and now < until)
                    _must(any(_actor(user) == old[3] for user in self.submitters))
                else:
                    _must(action == "withdraw" and old[2] in ("request", "approve"))
            revision = expected_revision + 1
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)",
                       (slot, revision, digest, action, who, now, until))
        return revision

    def snapshot(self, plans, *, now):
        """Resolve all requested fields in a single read snapshot, or refuse all."""
        _must(type(plans) is tuple and plans and _positive(now))
        stamps = []
        seen = set()
        with self._transaction(False) as db:
            for plan in plans:
                slot, digest = self._keys(plan)
                _must(slot not in seen)
                seen.add(slot)
                old = self._last(db, slot)
                _must(old and old[1] == digest and old[2] == "approve" and old[4] <= now < old[5])
                _must(any(_actor(user) == old[3] for user in self.reviewers))
                stamps.append(Stamp(self.ledger_id, slot, digest, old[0]))
        return tuple(stamps)

    def recheck(self, plans, stamps, *, now):
        _must(type(stamps) is tuple and all(
            type(s) is Stamp and _positive(s.revision) and _hex(s.ledger_id, 32)
            and _hex(s.slot) and _hex(s.plan_hash) for s in stamps))
        _must(self.snapshot(plans, now=now) == stamps)
