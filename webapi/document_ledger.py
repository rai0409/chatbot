"""Private document authority. Callers supply server-verified subject references.

A tenant row serializes delegated mutations. The change record and generation
are written in the same transaction. Success is returned only after commit.
A stale retry must be reconciled by the caller, never retried automatically.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from uuid import UUID, uuid4

from rag_core.document_policy import Snapshot
from webapi import state_backend


FRAGMENT_BYTES = 4096
MIXED_BUDGET = 3 * FRAGMENT_BYTES // 4


class Capacity(Exception):
    """A known refusal before reservation. No ticket was created."""


class StaleGeneration(Exception):
    """The observed tenant revision has been superseded."""


class PendingChange(RuntimeError):
    """The matching closure committed, but revocation has NOT committed."""


@dataclass(frozen=True, repr=False)
class Ticket:
    tenant: str
    subject: str
    stream: str
    reservation: str
    owner_pid: int
    owner: UUID
    view: Snapshot

    def owned(self):
        return self.owner_pid == os.getpid() and self.owner == _owner


_owner = uuid4()


def _reset_owner():
    global _owner
    _owner = uuid4()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_owner)


def _check_subject(subject: str) -> None:
    if type(subject) is not str or not re.fullmatch(r"[a-f0-9]{64}", subject):
        raise PermissionError("invalid subject reference")


def _check_uid(uid: str) -> None:
    if type(uid) is not str or str(UUID(uid)) != uid or UUID(uid).version != 4:
        raise ValueError("invalid document reference")


def _lock(conn, tenant):
    # All paths first lock the existing tenant. A fresh statement *after*
    # any wait must see the winning transaction, even if generation is
    # unchanged (a reservation or closure). Refuse long-lived snapshots.
    row = conn.execute(
        """SELECT generation::text FROM doc_tenants WHERE tenant=%s
           AND current_setting('transaction_isolation')='read committed'
           FOR UPDATE""", (tenant,),
    ).fetchone()
    if not row:
        raise PermissionError("document authority unavailable")
    return row[0]


def _authorize(conn, tenant, actor):
    """Read delegation and the optional closure together, after the tenant lock."""
    _check_subject(actor)
    row = conn.execute(
        """SELECT p.expected::text, p.actor, p.action, p.uid::text, p.subject
           FROM doc_members m LEFT JOIN doc_pending p USING (tenant)
           WHERE m.tenant=%s AND m.subject=%s AND m.active AND m.delegated""", (tenant, actor),
    ).fetchone()
    if row is None:
        raise PermissionError("delegation required")
    return row if row[0] is not None else None


def _snapshot(conn, tenant, subject):
    _check_subject(subject)
    rows = conn.execute(
        """SELECT t.generation::text, d.collection, d.uid::text
           FROM doc_tenants t JOIN doc_members m USING (tenant)
           LEFT JOIN doc_pending p ON p.tenant=t.tenant AND (p.subject IS NULL OR p.subject=m.subject)
           LEFT JOIN doc_registry d ON d.tenant=t.tenant AND d.origin='internal'
             AND d.uid IS DISTINCT FROM p.uid
             AND (d.visibility='public' OR (d.visibility='restricted' AND EXISTS (
               SELECT 1 FROM doc_readers r
               WHERE r.tenant=t.tenant AND r.uid=d.uid AND r.subject=m.subject)))
           WHERE t.tenant=%s AND m.subject=%s AND m.active AND NOT pg_is_in_recovery()
             AND p.action IS DISTINCT FROM 'suspend'""", (tenant, subject),
    ).fetchall()
    if not rows:
        raise PermissionError("document authority unavailable")
    return rows[0][0], frozenset((label, uid) for _, label, uid in rows if uid is not None)


def _receipted(conn, tenant, current, request):
    # Only an exact retry of a drained closure can retrieve its result.
    # A later change (e.g. regrant) always makes this request stale.
    row = conn.execute(
        """SELECT r.expected::text, c.actor, c.action, c.uid::text, c.subject
           FROM doc_receipts r JOIN doc_changes c USING (tenant,generation)
           WHERE r.tenant=%s AND r.generation=%s""", (tenant, current),
    ).fetchone()
    return row == request


def _busy(conn, tenant, uid, subject):
    return conn.execute(
        """SELECT 1 FROM doc_sends WHERE tenant=%s
           AND (%s::uuid IS NULL OR %s::uuid=ANY(documents))
           AND (%s::text IS NULL OR subject=%s) LIMIT 1""", (tenant, uid, uid, subject, subject),
    ).fetchone() is not None


def _record(conn, tenant, actor, action, uid=None, subject=None):
    generation, = conn.execute(
        """WITH changed AS (
               UPDATE doc_tenants SET generation=gen_random_uuid()
               WHERE tenant=%s RETURNING tenant, generation
           )
           INSERT INTO doc_changes (tenant, generation, actor, action, uid, subject)
           SELECT tenant, generation, %s, %s, %s, %s FROM changed
           RETURNING generation::text""",
        (tenant, actor, action, uid, subject),
    ).fetchone()
    return generation


class Ledger:
    require_authenticated_rows = True

    def snapshot(self, tenant: str, subject: str) -> Snapshot:
        """One fresh primary statement per decision, including empty read sets."""
        _check_subject(subject)
        with state_backend.postgres() as conn:
            return _snapshot(conn, tenant, subject)

    def reserve(self, tenant, subject, view: Snapshot, stream: str, byte_count: int) -> Ticket:
        """One durable reservation; a lost commit response never returns a ticket."""
        _check_uid(stream)
        if type(byte_count) is not int or not 0 < byte_count <= FRAGMENT_BYTES:
            raise ValueError("invalid protected body size")
        with state_backend.postgres() as conn:
            _lock(conn, tenant)
            captured = _snapshot(conn, tenant, subject)
            if captured != view:
                raise PermissionError("stale document view")
            # The tenant lock serializes admission, including across workers.
            # Charge each dependency separately, spanning *all* generations.
            docs = sorted(uid for _, uid in captured[1])
            # Across streams, leave room for a new view after a partial
            # closure. Charges blocked by that closure count towards the hard
            # limit but do not consume the new view's mixed-answer allowance.
            budget = MIXED_BUDGET if len(docs) > 1 else FRAGMENT_BYTES
            if byte_count > budget:
                raise Capacity
            row = conn.execute(
                """INSERT INTO doc_sends
                   (tenant,subject,stream,byte_count,generation,documents,owner_pid,owner)
                   SELECT %s,%s,%s,%s,%s,%s::uuid[],%s,%s
                   WHERE NOT EXISTS (
                     SELECT 1 FROM doc_sends s
                     CROSS JOIN unnest(s.documents) AS d(uid)
                     LEFT JOIN doc_pending p ON p.tenant=s.tenant
                       AND (p.subject IS NULL OR p.subject=s.subject) AND p.uid=ANY(s.documents)
                     WHERE s.tenant=%s AND s.subject=%s AND d.uid=ANY(%s::uuid[])
                     GROUP BY d.uid HAVING sum(s.byte_count) > %s
                        OR sum(s.byte_count) FILTER (WHERE p.tenant IS NULL) > %s
                   ) RETURNING reservation::text""",
                (tenant, subject, stream, byte_count, captured[0], docs, os.getpid(), _owner,
                 tenant, subject, docs, FRAGMENT_BYTES - byte_count, budget - byte_count),
            ).fetchone()
            if row is None:
                raise Capacity
            reservation, = row
        return Ticket(tenant, subject, stream, reservation, os.getpid(), _owner, captured)

    def confirm(self, ticket: Ticket) -> bool:
        """One-shot transition. The owner must abandon the send on any uncertainty."""
        if not ticket.owned():
            return False
        with state_backend.postgres() as conn:
            _lock(conn, ticket.tenant)
            try:
                if _snapshot(conn, ticket.tenant, ticket.subject) != ticket.view:
                    return False
            except PermissionError:
                return False
            updated = conn.execute(
                """UPDATE doc_sends SET confirmed=true
                   WHERE tenant=%s AND subject=%s AND stream=%s AND reservation=%s
                   AND owner_pid=%s AND owner=%s AND generation=%s
                   AND documents=%s::uuid[] AND NOT confirmed""",
                (ticket.tenant, ticket.subject, ticket.stream, ticket.reservation,
                 ticket.owner_pid, ticket.owner, ticket.view[0],
                 sorted(uid for _, uid in ticket.view[1])),
            )
            return updated.rowcount == 1

    def finish(self, ticket: Ticket) -> bool:
        """Only the local owner, after send returned or before it was ever started."""
        if not ticket.owned():
            return False
        with state_backend.postgres() as conn:
            _lock(conn, ticket.tenant)
            removed = conn.execute(
                """DELETE FROM doc_sends WHERE tenant=%s AND subject=%s AND stream=%s
                   AND reservation=%s AND owner_pid=%s AND owner=%s""",
                (ticket.tenant, ticket.subject, ticket.stream, ticket.reservation,
                 ticket.owner_pid, ticket.owner),
            )
            return removed.rowcount == 1

    def register(self, tenant, actor, expected, origin="unknown", collection="") -> str:
        """Private import boundary. Never take origin or a UID from uploaded fields."""
        with state_backend.postgres() as conn:
            current = _lock(conn, tenant)
            pending = _authorize(conn, tenant, actor)
            if current != expected or pending:
                raise StaleGeneration("tenant policy changed or closing")
            uid, = conn.execute(
                """INSERT INTO doc_registry (tenant, origin, collection)
                   VALUES (%s,%s,%s) RETURNING uid::text""", (tenant, origin, collection),
            ).fetchone()
            _record(conn, tenant, actor, "register", uid)
        return uid

    def index_generation(self, tenant, uid, collection="") -> str | None:
        _check_uid(uid)
        with state_backend.postgres() as conn:
            row = conn.execute(
                """SELECT index_generation::text FROM doc_registry
                   WHERE tenant=%s AND uid=%s AND collection=%s AND origin='internal'
                     AND visibility <> 'deleted' AND NOT pg_is_in_recovery()""",
                (tenant, uid, collection),
            ).fetchone()
        return row[0] if row else None

    def reindex(self, tenant, actor, expected, uid, collection="") -> str:
        return self._commit(tenant, actor, expected, "reindex", uid, None, collection)

    def change(self, tenant, actor, expected, action, uid=None, subject=None) -> str:
        if action == "reindex":
            raise ValueError("use the private index writer")
        return self._commit(tenant, actor, expected, action, uid, subject)

    def _commit(self, tenant, actor, expected, action, uid, subject, collection=""):
        with state_backend.postgres() as conn:
            result = self._change(conn, tenant, actor, expected, action, uid, subject, collection)
        if result is None:
            raise PendingChange("waiting for document sends")
        return result

    def _change(self, conn, tenant, actor, expected, action, uid=None, subject=None, collection=""):
        """Caller owns commit/rollback. None means closure only, never success."""
        current = _lock(conn, tenant)
        request = (expected, actor, action, uid, subject)
        pending = _authorize(conn, tenant, actor)
        if type(expected) is not str or current != expected:
            if action != "reindex" and _receipted(conn, tenant, current, request):
                return current
            raise StaleGeneration("tenant policy changed")
        if pending and pending != request:
            raise StaleGeneration("tenant policy closing")
        if action == "suspend" and uid is None:
            _check_subject(subject)
        else:
            _check_uid(uid)
            row = conn.execute(
                """SELECT visibility, collection FROM doc_registry WHERE tenant=%s AND uid=%s
                   AND origin='internal' AND visibility <> 'deleted'""", (tenant, uid),
            ).fetchone()
            if row is None or (action == "reindex" and collection != row[1]):
                raise PermissionError("document unavailable")
            if action in ("grant", "revoke"):
                _check_subject(subject)
                if row[0] != "restricted":
                    raise PermissionError("restricted document required")
            elif action not in ("public", "restricted", "private", "delete", "reindex") or subject is not None:
                raise ValueError("unsupported mutation")

        closing = action in ("suspend", "revoke", "delete", "private", "reindex") or (
            action == "restricted" and row[0] == "public"
        )
        if closing and _busy(conn, tenant, uid, subject):
            if not pending:
                conn.execute(
                    """INSERT INTO doc_pending (tenant, expected, actor, action, uid, subject)
                       VALUES (%s,%s,%s,%s,%s,%s)""", (tenant, *request),
                )
            return None

        if action == "suspend":
            updated = conn.execute(
                "UPDATE doc_members SET active=false WHERE tenant=%s AND subject=%s AND active",
                (tenant, subject),
            )
            if updated.rowcount != 1:
                raise PermissionError("member unavailable")
            conn.execute("DELETE FROM doc_readers WHERE tenant=%s AND subject=%s", (tenant, subject))
        elif action in ("public", "restricted", "private", "delete"):
            visibility = "deleted" if action == "delete" else action
            if row[0] != visibility:
                # Neither reclassification nor restoring a private document revives old grants.
                conn.execute("DELETE FROM doc_readers WHERE tenant=%s AND uid=%s", (tenant, uid))
            conn.execute(
                "UPDATE doc_registry SET visibility=%s WHERE tenant=%s AND uid=%s",
                (visibility, tenant, uid),
            )
        elif action in ("grant", "revoke"):
            if action == "grant":
                granted = conn.execute(
                    """INSERT INTO doc_readers (tenant, uid, subject)
                       SELECT tenant, %s, subject FROM doc_members
                       WHERE tenant=%s AND subject=%s AND active
                       ON CONFLICT DO NOTHING""", (uid, tenant, subject),
                )
                if not granted.rowcount:
                    raise PermissionError("member unavailable or already granted")
            else:
                conn.execute(
                    "DELETE FROM doc_readers WHERE tenant=%s AND uid=%s AND subject=%s",
                    (tenant, uid, subject),
                )
        generation = _record(conn, tenant, actor, action, uid, subject)
        if action == "reindex":
            conn.execute(
                "UPDATE doc_registry SET index_generation=%s WHERE tenant=%s AND uid=%s",
                (generation, tenant, uid),
            )
        if pending:
            conn.execute("DELETE FROM doc_pending WHERE tenant=%s", (tenant,))
            conn.execute("INSERT INTO doc_receipts (tenant, expected, generation) VALUES (%s,%s,%s)",
                         (tenant, expected, generation))
        return generation
