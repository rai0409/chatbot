"""Fault injection confined to child processes and a verified disposable PG instance."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
import signal
import subprocess
import time

from fastapi.testclient import TestClient
import pytest
import psycopg

from integration.document_http_pg import (
    ADMIN, T, DATES, _payload, ask, configure_worker, contains, hit, latest, record, update, world,
)
from integration.document_ledger_pg import verified
from rag_core import store
from webapi.document_recovery import managed_sender, supervise
from webapi import document_app, state_backend
from webapi.document_ledger import Ledger, PendingChange

# Expose the fixture to pytest without resetting or sharing a worker connection.
__all__ = ["world"]
WAIT = 15


def _receive(pipe):
    assert pipe.poll(WAIT), "worker synchronization timeout"
    return pipe.recv()


def _worker(pipe, folder, mode, corpus, vectors, principal):
    """Spawned, never forked. Use the same verified subject through another login."""
    with pytest.MonkeyPatch.context() as mp:
        from integration.document_test_clock import anchor
        anchor(mp)
        app, client, _, _, subject, _, _, _, chunks = configure_worker(
            mp, folder, os.environ["DOCUMENT_INDEX_KEY"])
        assert principal == subject
        chunks.write_bytes(corpus)
        store.get_vectorstore().upsert(**vectors)
        initial = _payload(ask(client))
        if mode == "restart":
            assert DATES["B"] in initial["answer_text"] and not contains(str(initial), "A")
            response = ask(client, "/chat/stream")
            assert not contains(response.text, "A") and DATES["B"] in _payload(response)["answer_text"]
            pipe.send("B-only")
            return
        assert all(DATES[k] in initial["answer_text"] for k in "AB")
        assert hit(_payload(ask(client)))
        sent = []
        confirmed = document_app._confirmed

        def pause(label):
            pipe.send(label)
            assert _receive(pipe) == "continue"

        async def confirm(ticket):
            if mode in ("stopped", "kill_reserved"):
                pause("reserved")
            valid = await confirmed(ticket)
            if mode == "kill_confirmed":
                assert valid
                pause("confirmed")
            return valid

        mp.setattr(document_app, "_confirmed", confirm)
        if mode in ("reserve_unknown", "finish_lost", "finish_unknown"):
            reserve = Ledger.reserve
            finish = Ledger.finish

            def lose_reservation_reply(*args, **kwargs):
                reserve(*args, **kwargs)
                pause("reserved")
                raise ConnectionError("reservation response lost")

            def lose_completion(*args, **kwargs):
                if mode == "finish_unknown":
                    finish(*args, **kwargs)
                raise ConnectionError("completion unavailable")

            if mode == "reserve_unknown":
                mp.setattr(Ledger, "reserve", lose_reservation_reply)
            else:
                mp.setattr(Ledger, "finish", lose_completion)

        async def transport(scope, receive, send):
            async def observe(message):
                body = message.get("body", b"")
                if not body:
                    return await send(message)
                assert message["type"] == "http.response.body"
                assert len(body) <= 4096
                if not sent:
                    assert contains(body.decode(errors="ignore"), "A")
                sent.append(len(body))
                if mode == "dual" and len(sent) == 1:
                    # Deliver the full first chunk. Hold the smaller suffix so a
                    # second login can concurrently reserve a fresh delta.
                    assert len(body) == 3072
                    return await send(message)
                pause("entered")
                if mode == "disconnect":
                    raise OSError("disconnected")
                if mode == "cancel":
                    raise asyncio.CancelledError()
                await send(message)
            await app(scope, receive, observe)

        try:
            ask(TestClient(transport, cookies=client.cookies), "/chat/stream")
        except BaseException as exc:
            if mode not in ("disconnect", "cancel"):
                raise
            assert isinstance(exc, (OSError, RuntimeError, asyncio.CancelledError, ExceptionGroup)) or (
                type(exc).__name__ in ("ClientDisconnect", "CancelledError"))
        pipe.send(("returned", sent))
        assert _receive(pipe) == "exit"


@contextmanager
def worker(c, folder, mode):
    folder.mkdir()
    context = multiprocessing.get_context("spawn")
    host, remote = context.Pipe()
    with managed_sender(_worker, (
            remote, folder, mode, c.chunks.read_bytes(), store.get_vectorstore().get(include=["embeddings"]), c.user,
    )) as process, host:
        remote.close()
        yield process, host


def _reservations():
    with verified() as conn:
        return conn.execute("SELECT owner_pid, owner, reservation, byte_count FROM doc_sends").fetchall()


def _visible_b(c):
    for client in (c.u, c.v):
        result = ask(client, "/chat/stream")
        assert not contains(result.text, "A") and DATES["B"] in _payload(result)["answer_text"]


def _control(command):
    data = os.environ["C2F2_PGDATA"]
    args = ["-m", "fast"] if command == "stop" else ["-l", data + "/server.log"]
    subprocess.run(["pg_ctl", "-D", data, "-w", "-t", "10", *args, command], check=True, timeout=WAIT)


@pytest.mark.parametrize("mode", [
    "stopped", "kill_reserved", "kill_confirmed", "disconnect", "cancel", "reserve_unknown",
    "finish_lost", "finish_unknown", "database_down",
])
def test_recover(world, mode, tmp_path, monkeypatch):
    c = world
    g = latest()
    args = (T, ADMIN, g, "revoke", c.ids["A"], c.user)
    events = []

    def mark(label):
        events.append([label, time.monotonic_ns()])

    commit = psycopg.Connection.commit
    commits = []

    def timed(conn):
        start = time.monotonic_ns()
        result = commit(conn)
        commits.append((start, time.monotonic_ns()))
        return result

    monkeypatch.setattr(psycopg.Connection, "commit", timed)

    def capture(prefix):
        begin, end = commits[-1]
        events.extend([[prefix + "_call", begin], [prefix + "_return", end]])

    with worker(c, tmp_path / "sender", mode) as (child, pipe), ThreadPoolExecutor(1) as pool:
        stage = _receive(pipe)
        mark(stage)
        assert stage == ("reserved" if mode in ("stopped", "kill_reserved", "reserve_unknown")
                         else "confirmed" if mode == "kill_confirmed" else "entered")
        saved, = _reservations()
        assert saved[:2] == (child.pid, child.launch.owner)
        if mode == "stopped":
            os.kill(child.pid, signal.SIGSTOP)
            assert os.waitid(os.P_PID, child.pid, os.WSTOPPED).si_code == os.CLD_STOPPED
            mark("stop_confirmed")
        mark("request")
        with pytest.raises(PendingChange):
            c.db.change(*args)
        capture("pending")
        with verified() as conn:
            assert conn.execute("SELECT count(*) FROM doc_pending").fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM doc_changes WHERE action='revoke'").fetchone() == (0,)
            assert conn.execute("SELECT count(*) FROM doc_readers WHERE uid=%s", (c.ids["A"],)).fetchone() == (1,)
        mark("pending_visible")
        assert latest() == g
        assert supervise(args, child.launch).state == "recovery_required"
        assert all(uid != c.ids["A"] for _, uid in c.db.snapshot(T, c.user)[1])
        mark("monitor_requires_recovery")
        assert events[-1][1] - dict(events)["request"] < 5_000_000_000
        _visible_b(c)
        assert _reservations() == [saved]
        if mode == "stopped":
            # Deliberately exceed the test observer's 200ms response budget.
            assert not pipe.poll(0.2)
            with pytest.raises(PendingChange):
                c.db.change(*args)
            assert latest() == g and _reservations() == [saved]
            mark("deadline_elapsed_still_pending")
            os.kill(child.pid, signal.SIGCONT)
        # Arm the monitor before the exit event. No DB resources while
        # waiting on this launch's kernel handle.
        monitor = pool.submit(supervise, args, child.launch, WAIT * 1000)
        if mode.startswith("kill_"):
            child.kill()
        else:
            if mode == "database_down":
                state_backend.close_all()
                _control("stop")
                mark("pg_down")
            try:
                if mode == "database_down":
                    assert supervise(args).state == "database_unavailable"
                    mark("monitor_db_unavailable")
                pipe.send("continue")
                status, sizes = _receive(pipe)
                assert status == "returned"
                assert sizes == ([saved[3]] if stage == "entered" else [])
                mark("handler_return")
            finally:
                if mode == "database_down":
                    # Discard the failed pool in backoff before restarting this fixture.
                    state_backend.close_all()
                    _control("start")
                    mark("pg_restarted")
            assert latest() == g
            if mode not in ("finish_unknown", "stopped"):
                assert _reservations() == [saved]
                with pytest.raises(PendingChange):
                    c.db.change(*args)
            else:
                assert not _reservations()
            pipe.send("exit")
        child.join(WAIT)
        assert child.exitcode == (-signal.SIGKILL if mode.startswith("kill_") else 0)
        outcome = monitor.result(WAIT)
        capture("commit")
        assert outcome.state == "committed" and outcome.exit_ns
        events.append(["exit_confirmed", outcome.exit_ns])
        unresolved = outcome.retired
        assert unresolved == int(mode not in ("stopped", "finish_unknown"))
        if unresolved:
            events.append(["retired", outcome.retired_ns])
            assert outcome.exit_ns <= outcome.retired_ns < dict(events)["commit_call"]
        committed = outcome.generation
        assert not _reservations()
        assert latest() == committed != g
        mark("commit_visible")
        assert supervise(args, child.launch).generation == committed
        assert c.db.change(*args) == committed
        with verified() as conn:
            assert conn.execute("SELECT count(*) FROM doc_pending").fetchone() == (0,)
            assert conn.execute("SELECT count(*) FROM doc_changes WHERE action='revoke'").fetchone() == (1,)
        _visible_b(c)
    if mode.startswith("kill_"):
        with worker(c, tmp_path / "replacement", "restart") as (replacement, pipe):
            assert _receive(pipe) == "B-only"
            replacement.join(WAIT)
            assert replacement.exitcode == 0
            mark("replacement_checked")
    assert not _reservations()
    update("grant", c.ids["A"], c.user)
    assert DATES["A"] in _payload(ask(c.u, "/chat/stream"))["answer_text"]
    events.sort(key=lambda item: item[1])
    assert dict(events)["pending_return"] <= dict(events)["pending_visible"] < dict(events)["commit_call"]
    record("faults", dict(mode=mode, events=events, unresolved_at_exit=unresolved, unresolved_final=0,
                          automatic=True, monitor="recovery_required", p_unreached=False,
                          bytes_already_started=saved[3] if stage == "entered" else 0))


def test_unreachable_before_closure(world, tmp_path):
    c = world
    args = (T, ADMIN, latest(), "revoke", c.ids["A"], c.user)
    with worker(c, tmp_path / "preclose", "kill_reserved") as (child, pipe):
        assert _receive(pipe) == "reserved"
        saved, = _reservations()
        state_backend.close_all()
        _control("stop")
        try:
            start = time.monotonic_ns()
            with pytest.raises(state_backend.StateBackendUnavailable):
                c.db.change(*args)
            assert supervise(args, child.launch).state == "database_unavailable"
            r = ask(c.u, "/chat/stream")
            assert r.status_code == 403 and not contains(r.text, "A")
            warning = time.monotonic_ns()
            assert warning - start < 5_000_000_000
        finally:
            state_backend.close_all()
            _control("start")
        with verified() as conn:
            assert conn.execute("SELECT count(*) FROM doc_pending").fetchone() == (0,)
        assert latest() == args[2] and _reservations() == [saved]
        assert supervise(args, child.launch).state == "no_match"
        # No durable closure existed. Re-submit the original authorized intent.
        with pytest.raises(PendingChange):
            c.db.change(*args)
        _visible_b(c)
        child.kill()
        outcome = supervise(args, child.launch, WAIT * 1000)
        child.join(WAIT)
        assert outcome.retired == 1 and outcome.generation == latest() != args[2]
        assert not _reservations()
        _visible_b(c)
        record("supervision", dict(mode="database_down_before_p", p_unreached=True,
                                    monitor="database_unavailable", denied=True, events=[
                                        ["request", start], ["denied_observed", warning],
                                        ["commit_visible", time.monotonic_ns()]], unresolved_final=0))


def _observer(channel, request, launch):
    with channel:
        try:
            channel.send(supervise(request, launch).state)
            channel.send(supervise(request, launch, WAIT * 1000))
        finally:
            state_backend.close_all()


@contextmanager
def _monitor_process(request, launch):
    ctx = multiprocessing.get_context("spawn")
    host, remote = ctx.Pipe(False)
    proc = ctx.Process(target=_observer, args=(remote, request, launch))
    proc.start()
    remote.close()
    try:
        with host:
            assert _receive(host) == "recovery_required"
            yield proc, host
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(WAIT)
        assert proc.exitcode is not None


def test_restart_monitor_and_duplicate_recovery(world, tmp_path):
    from threading import Barrier

    c = world
    args = (T, ADMIN, latest(), "revoke", c.ids["A"], c.user)
    with worker(c, tmp_path / "sender", "kill_confirmed") as (child, pipe), ThreadPoolExecutor(2) as pool:
        assert _receive(pipe) == "confirmed"
        saved, = _reservations()
        start = time.monotonic_ns()
        with pytest.raises(PendingChange):
            c.db.change(*args)
        assert supervise(args).state == "recovery_required"
        _visible_b(c)
        warning = time.monotonic_ns()
        assert warning - start < 5_000_000_000
        with _monitor_process(args, child.launch) as (first, _):
            first.kill()
            first.join(WAIT)
            assert first.exitcode == -signal.SIGKILL
        assert _reservations() == [saved]
        assert supervise(args).state == "recovery_required"
        with _monitor_process(args, child.launch) as (second, control):
            other = pool.submit(supervise, args, child.launch, WAIT * 1000)
            child.kill()
            child.join(WAIT)
            assert child.exitcode == -signal.SIGKILL
            outcomes = [_receive(control), other.result(WAIT)]
            second.join(WAIT)
            assert second.exitcode == 0
        assert sum(t.retired for t in outcomes) == 1
        assert all(t.state == "committed" for t in outcomes)
        g = latest()
        assert g != args[2] and {t.generation for t in outcomes} == {g}
        assert not _reservations()
        _visible_b(c)
        done = time.monotonic_ns()
        # Stale monitor and delegated regrant contend on the same tenant.
        gate = Barrier(2, timeout=WAIT)

        def concurrent(fn, *params):
            gate.wait()
            return fn(*params)

        grant = pool.submit(concurrent, c.db.change, T, ADMIN, g, "grant", c.ids["A"], c.user)
        late = pool.submit(concurrent, supervise, args, child.launch)
        assert grant.result(WAIT) == latest() != g
        assert late.result(WAIT).state in {"committed", "no_match"}
        assert supervise(args, child.launch).state == "no_match"
        assert DATES["A"] in _payload(ask(c.u, "/chat/stream"))["answer_text"]
        with verified() as conn:
            assert conn.execute("SELECT count(*) FROM doc_changes WHERE action='revoke'").fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM doc_pending").fetchone() == (0,)
        record("supervision", dict(mode="monitor_restart", retirement_count=1,
                                    concurrent_monitors=2, stale_after_regrant="no_match",
                                    events=[["request", start], ["denied_observed", warning],
                                            ["commit_visible", done]], unresolved_final=0))


def test_pid_collision_and_missing_proof(world, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4
    from webapi import document_ledger as dl

    c = world
    with worker(c, tmp_path / "sender", "kill_reserved") as (child, pipe):
        assert _receive(pipe) == "reserved"
        child.kill()
        child.join(WAIT)
        assert child.exitcode == -signal.SIGKILL
        old, = _reservations()
        # Inject a PID collision ONLY in the new owner's ledger adapter.
        # A distinct interpreter boot UUID protects its current live ticket.
        with monkeypatch.context() as mp:
            mp.setattr(dl, "os", SimpleNamespace(getpid=lambda: child.pid))
            view = c.db.snapshot(T, c.user)
            # An old frame occupies this reader's budget. Use a different
            # member sharing public B, and stop B across both owners.
            other = c.db.snapshot(T, ADMIN)
            ticket = c.db.reserve(T, ADMIN, other, str(uuid4()), 10)
            assert c.db.confirm(ticket)
            assert ticket.owner_pid == old[0] and ticket.owner != old[1]
            args = (T, ADMIN, view[0], "private", c.ids["B"], None)
            start = time.monotonic_ns()
            with pytest.raises(PendingChange):
                c.db.change(*args)
            assert supervise(args).state == "recovery_required"
            assert len(_reservations()) == 2
            assert not c.db.snapshot(T, ADMIN)[1]
            warning = time.monotonic_ns()
            assert warning - start < 5_000_000_000
            result = supervise(args, child.launch)
            assert result.retired == 1 and result.state == "recovery_required"
            again = supervise(args, child.launch)
            assert again.retired == 0 and again.state == "recovery_required"
            live, = _reservations()
            assert live[:2] == (ticket.owner_pid, ticket.owner) and str(live[2]) == ticket.reservation
            assert c.db.finish(ticket)
            assert supervise(args).generation == latest() != view[0]
        assert not _reservations()
        record("supervision", dict(mode="simulated_pid_reuse", retired_old=1, retired_live=0,
                                    events=[["request", start], ["denied_observed", warning],
                                            ["commit_visible", time.monotonic_ns()]], unresolved_final=0))


def test_two_logins_two_tabs_cold_delta_and_cached_final(world, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    c = world
    paused, release = Event(), Event()
    frames = []

    async def transport(scope, receive, send):
        async def observed(message):
            body = message.get("body", b"")
            if body:
                text = body.decode()
                frames.append((text.splitlines()[0], len(body)))
                if "event: delta" in text:
                    assert contains(text, "A") and contains(text, "B")
                    paused.set()
                    assert release.wait(WAIT)
            await send(message)
        await c.app(scope, receive, observed)

    client = TestClient(transport, cookies=c.u.cookies)
    args = (T, ADMIN, latest(), "revoke", c.ids["A"], c.user)
    with worker(c, tmp_path / "second", "dual") as (child, pipe), ThreadPoolExecutor(1) as pool:
        assert _receive(pipe) == "entered"
        future = pool.submit(ask, client, "/chat/stream")
        try:
            assert paused.wait(WAIT)
            active = _reservations()
            assert sum(x[3] for x in active) <= 4096
            assert len(active) == 2 and {x[0] for x in active} == {os.getpid(), child.pid}
            assert next(x[3] for x in active if x[0] == os.getpid()) == frames[-1][1]
            with verified() as conn:
                assert conn.execute("SELECT count(DISTINCT stream) FROM doc_sends").fetchone() == (2,)
                assert conn.execute("""SELECT count(*) FROM pg_stat_activity
                    WHERE application_name='kuraden' AND state='idle in transaction'""").fetchone() == (0,)
            with pytest.raises(PendingChange):
                c.db.change(*args)
            pipe.send("continue")
            status, sizes = _receive(pipe)
            assert status == "returned" and sizes == [3072, next(x[3] for x in active if x[0] == child.pid)]
            pipe.send("exit")
            child.join(WAIT)
            assert child.exitcode == 0 and len(_reservations()) == 1
            with pytest.raises(PendingChange):
                c.db.change(*args)
            _visible_b(c)
        finally:
            release.set()
        assert future.result(WAIT).status_code == 200
        assert [kind for kind, _ in frames] == ["event: meta", "event: delta"]
        assert not _reservations()
        assert c.db.change(*args) == latest()
        _visible_b(c)
        record("tabs", dict(simultaneous=len(active), protected_bytes=sum(x[3] for x in active),
                            entered_before_request=2, old_final_after_delta=0, unresolved=0))
