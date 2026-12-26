"""Explicit PG gate. Each pause is synchronized; each read checks committed state."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from uuid import uuid4

import psycopg
import pytest

from integration import document_ledger_pg as fixtures
from integration.document_ledger_pg import T, USER, OTHER, ADMIN, FOREIGN, latest, update, verified
from webapi.document_ledger import Ledger, StaleGeneration, PendingChange
from webapi import state_backend

pair = fixtures.pair


def reserve(db, subject=USER):
    return db.reserve(T, subject, db.snapshot(T, subject), str(uuid4()), 41)


def counts():
    with verified() as conn:
        return conn.execute(
            """SELECT (SELECT count(*) FROM doc_sends), (SELECT count(*) FROM doc_pending),
               (SELECT count(*) FROM doc_changes), (SELECT count(*) FROM doc_receipts)"""
        ).fetchone()


@pytest.mark.parametrize("action", ["private", "delete", "restricted", "suspend", "revoke", "reindex"])
def test_all_closures(pair, action):
    a, b = pair
    db = Ledger()
    if action == "restricted":
        update("public", a)
    uid = None if action == "suspend" else a
    subject = USER if action in ("suspend", "revoke") else None
    old = db.snapshot(T, USER)
    g = old[0]

    def attempt():
        if action == "reindex":
            return db.reindex(T, ADMIN, g, a)
        return db.change(T, ADMIN, g, action, uid, subject)

    before = counts()[2]
    ticket = reserve(db)
    with pytest.raises(PendingChange):
        attempt()
    assert counts() == (1, 1, before, 0)
    assert latest() == g
    with pytest.raises(PermissionError):
        db.reserve(T, USER, old, str(uuid4()), 1)
    assert not db.confirm(ticket)
    if action == "suspend":
        with pytest.raises(PermissionError):
            db.snapshot(T, USER)
    else:
        assert db.snapshot(T, USER) == (g, {("", b)})
        assert not db.confirm(replace(ticket, view=db.snapshot(T, USER)))
        b_only = reserve(db)
        assert db.confirm(b_only) and db.finish(b_only)
    other = reserve(db, OTHER)
    assert db.confirm(other) and db.finish(other)
    assert db.snapshot("other", FOREIGN)[1] == set()
    with pytest.raises(StaleGeneration):
        db.change(T, ADMIN, g, "private", b)
    with pytest.raises(StaleGeneration):
        db.register(T, ADMIN, g, "internal")
    assert db.finish(ticket)
    changed = attempt()
    assert latest() == changed != g
    if action != "reindex":
        assert attempt() == changed
    assert counts() == (0, 0, before + 1, 1)
    assert not db.confirm(ticket) and not db.finish(ticket)


def test_pending_final_rollback_retry_and_regrant(pair):
    a, b = pair
    db = Ledger()
    g = update("grant", a, OTHER)
    other = reserve(db, OTHER)
    t = reserve(db)
    assert db.confirm(t)
    args = T, ADMIN, g, "revoke", a, USER
    with pytest.raises(PendingChange):
        db.change(*args)
    assert db.confirm(other)
    assert db.snapshot(T, OTHER)[1] == {("", a), ("", b)}
    assert db.finish(t)
    before = counts()
    with pytest.raises(RuntimeError, match="abort"), state_backend.postgres() as conn:
        assert db._change(conn, *args) != g
        raise RuntimeError("abort")
    assert counts() == before
    assert db.snapshot(T, USER) == (g, {("", b)})
    done = db.change(*args)
    assert done != g
    assert db.finish(other)
    with pytest.raises(StaleGeneration):
        db.change(T, ADMIN, g, "grant", a, USER)
    update("grant", a, USER)
    with pytest.raises(StaleGeneration):
        db.change(*args)
    assert db.snapshot(T, USER)[1] == {("", a), ("", b)}
    assert not db.confirm(t)
    with pytest.raises(PermissionError):
        db.reserve(T, USER, t.view, str(uuid4()), 10)
    assert counts()[:2] == (0, 0)


def test_owner_binding_and_two_streams(pair):
    a, _ = pair
    db = Ledger()
    t = reserve(db)
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.reserve(T, USER, t.view, t.stream, 1)
    for wrong in (replace(t, owner=uuid4()), replace(t, owner_pid=-1), replace(t, stream=str(uuid4()))):
        assert not db.confirm(wrong) and not db.finish(wrong)
    assert db.confirm(t) and not db.confirm(t)
    t2 = reserve(db)
    assert db.confirm(t2)
    with pytest.raises(PendingChange):
        update("revoke", a, USER)
    assert db.finish(t)
    with pytest.raises(PendingChange):
        update("revoke", a, USER)
    assert db.finish(t2)
    assert update("revoke", a, USER) != t.view[0]
    assert counts()[:2] == (0, 0)


def test_queued_reservation_observes_closure_after_tenant_lock(pair, monkeypatch):
    from webapi import document_ledger

    a, _ = pair
    db = Ledger()
    t = reserve(db)
    waiting = Event()
    original = document_ledger._lock

    def competing(conn, tenant):
        waiting.set()
        return original(conn, tenant)

    with ThreadPoolExecutor(1) as pool:
        with state_backend.postgres() as conn:
            assert db._change(conn, T, ADMIN, t.view[0], "revoke", a, USER) is None
            monkeypatch.setattr(document_ledger, "_lock", competing)
            blocked = pool.submit(db.reserve, T, USER, t.view, str(uuid4()), 1)
            assert waiting.wait(15)
        with pytest.raises(PermissionError):
            blocked.result(15)
    assert counts()[:2] == (1, 1)
    assert db.finish(t)
    assert update("revoke", a, USER) != t.view[0]
    assert counts()[:2] == (0, 0)
