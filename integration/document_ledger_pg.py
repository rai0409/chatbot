"""Explicitly run via integration/with_document_pg.sh in a clean environment."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier

import psycopg
import pytest

from webapi.document_ledger import Ledger, StaleGeneration
from webapi import state_backend

ADMIN, USER, OTHER, FOREIGN = (char * 64 for char in "abcd")
T = "default"


@contextmanager
def verified():
    """Refuse to initialize or reset anything except this runner's disposable cluster."""
    data = Path(os.environ["C2F2_PGDATA"])
    socket = data.parent / "socket"
    url = f"host={socket} port=5432 user=acl_fixture dbname=postgres"
    if (data.parent.parent != Path("/tmp") or not data.parent.name.startswith("document-pg.")
            or data.name != "data" or data.resolve() != data or socket.resolve() != socket
            or data.parent.stat().st_uid != os.getuid() or data.parent.stat().st_mode & 0o077
            or str(socket) != os.environ["C2F2_SOCKET"] or os.environ["POSTGRES_URL"] != url):
        raise RuntimeError("isolated fixture required")
    with psycopg.connect(url) as conn:
        info = conn.execute("""SELECT current_setting('data_directory'), current_setting('cluster_name'),
                               current_setting('listen_addresses'), inet_server_addr()""").fetchone()
        if info != (str(data), "isolated_document_fixture", "", None):
            raise RuntimeError("wrong instance")
        yield conn


def reset():
    with verified() as conn:
        conn.execute("TRUNCATE doc_sends, doc_pending, doc_receipts, doc_changes, doc_readers, doc_registry, doc_members, doc_tenants")


def seed(tenant, admin, *members):
    with verified() as conn:
        conn.execute("INSERT INTO doc_tenants (tenant) VALUES (%s)", (tenant,))
        for subject in (admin, *members):
            conn.execute(
                "INSERT INTO doc_members (tenant, subject, delegated) VALUES (%s,%s,%s)",
                (tenant, subject, subject == admin),
            )


def latest():
    return Ledger().snapshot(T, ADMIN)[0]


def update(action, uid=None, subject=None):
    return Ledger().change(T, ADMIN, latest(), action, uid, subject)


@pytest.fixture
def pair():
    reset()
    seed(T, ADMIN, USER, OTHER)
    seed("other", FOREIGN)
    a, b = [Ledger().register(T, ADMIN, latest(), "internal") for _ in range(2)]
    update("restricted", a)
    update("public", b)
    update("grant", a, USER)
    return a, b


def test_delegation_and_integrity(pair):
    a, b = pair
    ledger = Ledger()
    g = latest()
    assert ledger.snapshot(T, ADMIN)[1] == ledger.snapshot(T, OTHER)[1] == {("", b)}
    for actor, target in [(USER, OTHER), (OTHER, OTHER), (FOREIGN, USER), (ADMIN, FOREIGN)]:
        with pytest.raises(PermissionError):
            ledger.change(T, actor, g, "grant", a, target)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), verified() as conn:
        conn.execute("INSERT INTO doc_readers VALUES (%s,%s,%s)", (T, a, FOREIGN))
    with pytest.raises(psycopg.errors.ForeignKeyViolation), verified() as conn:
        conn.execute("INSERT INTO doc_readers VALUES (%s,%s,%s)", ("other", a, FOREIGN))
    assert g == latest()
    update("suspend", subject=USER)
    with pytest.raises(PermissionError):
        ledger.snapshot(T, USER)
    with pytest.raises(PermissionError):
        update("grant", a, USER)


def test_lifecycle_and_unknown(pair):
    a, b = pair
    ledger = Ledger()
    for origin in ["external", "unknown"]:
        uid = ledger.register(T, ADMIN, latest(), origin)
        for action in ["public", "restricted", "grant"]:
            with pytest.raises(PermissionError):
                update(action, uid, USER if action == "grant" else None)
        with pytest.raises(PermissionError):
            ledger.reindex(T, ADMIN, latest(), uid)
    assert not ledger.index_generation(T, a)
    first = ledger.reindex(T, ADMIN, latest(), a)
    assert ledger.index_generation(T, a) == first
    second = ledger.reindex(T, ADMIN, latest(), a)
    assert first != second == ledger.index_generation(T, a)
    with pytest.raises(PermissionError):
        ledger.reindex(T, ADMIN, latest(), a, "other")
    assert latest() == second
    for visibility in ["private", "restricted", "delete"]:
        update(visibility, a)
        assert ledger.snapshot(T, USER)[1] == {("", b)}
    with pytest.raises(PermissionError):
        update("public", a)
    assert ledger.index_generation(T, a) is None
    replacement = ledger.register(T, ADMIN, latest(), "internal")
    update("restricted", replacement)
    assert replacement != a and ledger.snapshot(T, USER)[1] == {("", b)}


def independent_reader(b):
    subprocess.run([sys.executable, "-c", """
import sys
from webapi.document_ledger import Ledger
generation, grants = Ledger().snapshot('default', 'b'*64)
assert generation == sys.argv[1] and grants == {('', sys.argv[2])}
""", latest(), b], check=True)


def test_rollback_retry_concurrent_commit_restart(pair):
    a, b = pair
    g = latest()
    ledger = Ledger()
    with pytest.raises(RuntimeError, match="abort"), state_backend.postgres() as conn:
        ledger._change(conn, T, ADMIN, g, "revoke", a, USER)
        assert ledger.snapshot(T, USER) == (g, {("", a), ("", b)})
        raise RuntimeError("abort")
    assert ledger.snapshot(T, USER) == (g, {("", a), ("", b)})
    barrier = Barrier(2)

    def race(_):
        barrier.wait(timeout=10)
        try:
            ledger.change(T, ADMIN, g, "revoke", a, USER)
            return True
        except StaleGeneration:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(race, range(2))) == [False, True]
    with pytest.raises(StaleGeneration):
        ledger.change(T, ADMIN, g, "grant", a, USER)
    with verified() as conn:
        assert conn.execute("SELECT generation::text FROM doc_changes WHERE action='revoke'").fetchall() == [(latest(),)]
    independent_reader(b)
    state_backend.close_all()
    data = os.environ["C2F2_PGDATA"]
    subprocess.run(["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"], check=True)
    try:
        subprocess.run([sys.executable, "-c", """
from webapi.document_ledger import Ledger
from rag_core.document_policy import bind, current
with bind(Ledger(), 'default', 'b'*64):
    assert not current('default')
"""], env=dict(os.environ, POSTGRES_POOL_TIMEOUT_SECONDS="0.3"), check=True)
    finally:
        subprocess.run(["pg_ctl", "-D", data, "-l", data + "/server.log", "-w", "start"], check=True)
    independent_reader(b)
    update("grant", a, USER)
    assert ledger.snapshot(T, USER)[1] == {("", a), ("", b)}


def test_stale_standby_and_long_snapshot_do_not_authorize(pair):
    """A frozen physical standby still has the old row; both ledger paths reject it."""
    a, b = pair
    with verified() as old:
        old.rollback()  # End the instance probe before selecting transaction isolation.
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        query = "SELECT uid::text FROM doc_readers WHERE tenant=%s AND subject=%s"
        assert old.execute(query, (T, USER)).fetchall() == [(a,)]
        root = Path(os.environ["C2F2_PGDATA"]).parent
        standby = root / "standby"
        socket = root / "secondary"
        socket.mkdir(mode=0o700)
        subprocess.run(["pg_basebackup", "-d", os.environ["POSTGRES_URL"], "-D", str(standby),
                        "-X", "stream", "--checkpoint=fast", "--no-password"], check=True)
        (standby / "standby.signal").touch()
        with (standby / "postgresql.conf").open("a") as config:
            config.write(f"unix_socket_directories = '{socket}'\nprimary_conninfo = ''\n")
        control = ["pg_ctl", "-D", str(standby), "-w"]
        try:
            subprocess.run([*control, "-l", str(root / "standby.log"), "start"], check=True)
            update("revoke", a, USER)
            assert old.execute(query, (T, USER)).fetchall() == [(a,)]
            independent_reader(b)
            subprocess.run([sys.executable, "-c", """
import os, psycopg, sys
from webapi.document_ledger import Ledger
from rag_core.document_policy import bind, current
with psycopg.connect(os.environ['POSTGRES_URL']) as conn:
    assert conn.execute('SELECT pg_is_in_recovery(), uid::text FROM doc_readers').fetchall() == [(True, sys.argv[1])]
try:
    Ledger().snapshot('default', 'b'*64)
except PermissionError:
    pass
else:
    raise AssertionError('standby accepted')
with bind(Ledger(), 'default', 'b'*64):
    assert not current('default')
""", a], env=dict(os.environ, POSTGRES_URL=f"host={socket} port=5432 user=acl_fixture dbname=postgres"),
                           check=True)
        finally:
            if (standby / "postmaster.pid").exists():
                subprocess.run([*control, "-m", "fast", "stop"], check=True)
