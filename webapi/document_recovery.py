"""Linux supervisor for the isolated document runner's non-delegating senders.

The runtime retains the original pidfd across monitor restarts. Only the
spawned process and its threads may send; no transferred queues or forked
senders. Losing that handle loses authority to retire that owner's sends.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import multiprocessing
from multiprocessing.reduction import DupFd
import os
import select
import time
from threading import Lock
from uuid import UUID, uuid4

from webapi import document_ledger as ledger, state_backend


class _Pidfd:
    """Do not let a stale launch refer to a recycled descriptor number."""

    def __init__(self, fd):
        self._lock = Lock()
        self._fd = fd

    def close(self):
        with self._lock:
            fd, self._fd = self._fd, -1
            if fd >= 0:
                os.close(fd)

    def duplicate(self):
        with self._lock:
            return os.dup(self._fd)

    def __reduce__(self):
        # A restarted monitor receives the retained handle, never a reopened PID.
        with self._lock:
            if self._fd < 0:
                raise RuntimeError("expired handle")
            return _restore, (DupFd(self._fd),)


def _restore(fd):
    return _Pidfd(fd.detach())


@dataclass(frozen=True, repr=False)
class _Launch:
    pid: int
    owner: UUID
    handle: _Pidfd

    def exited(self, wait_ms):
        if not 0 <= wait_ms <= 15000:
            raise ValueError("invalid monitor budget")
        try:
            dup = self.handle.duplicate()
            try:
                poller = select.poll()
                poller.register(dup, select.POLLIN)
                return any(mask & select.POLLIN for _, mask in poller.poll(wait_ms))
            finally:
                os.close(dup)
        except OSError:
            return False


def _start(channel, target, args):
    with channel:
        if not channel.poll(15):
            return
        nonce = channel.recv()
        channel.send((nonce, os.getpid(), ledger._owner))
        if not channel.poll(15) or channel.recv() != nonce:
            return
    target(*args)


@contextmanager
def managed_sender(target, args):
    """Bind this launch before it is allowed to touch any reservation."""
    ctx = multiprocessing.get_context("spawn")
    host, child = ctx.Pipe()
    process = ctx.Process(target=_start, args=(child, target, args), daemon=True)
    process.start()
    child.close()
    fd = None
    try:
        fd = _Pidfd(os.pidfd_open(process.pid))
        nonce = uuid4()
        with host:
            host.send(nonce)
            if not host.poll(15):
                raise TimeoutError("no worker acknowledgement")
            echoed, pid, owner = host.recv()
            if echoed != nonce or pid != process.pid or not isinstance(owner, UUID):
                raise RuntimeError("unverified worker")
            process.launch = _Launch(pid, owner, fd)
            host.send(nonce)
        yield process
    finally:
        host.close()
        if fd is not None:
            fd.close()
        if process.is_alive():
            process.kill()
        process.join(15)
        if process.exitcode is None:
            raise TimeoutError("worker termination unconfirmed")


@dataclass(frozen=True, repr=False)
class Outcome:
    state: str
    generation: str | None = None
    retired: int = 0
    exit_ns: int | None = None
    retired_ns: int | None = None


def supervise(request, launch=None, wait_ms=0, *, collection=""):
    """Bounded event handler. A single outcome covers a specific closure only.

    Called on pending, worker exit, monitor restart or PG restoration. A live
    sender can also drain its own reservation while the supervisor waits.
    A failed/unknown transaction must be re-observed, not reported as success.
    """
    tenant, actor, expected, action, uid, subject = request
    exited = isinstance(launch, _Launch) and launch.exited(wait_ms)
    exit_ns = time.monotonic_ns() if exited else None
    retired = 0
    retired_ns = None
    try:
        with state_backend.postgres() as conn:
            current = ledger._lock(conn, tenant)
            intent = (expected, actor, action, uid, subject)
            if current != expected or ledger._authorize(conn, tenant, actor) != intent:
                # Never reissue an old operation as a new change.
                if action != "reindex" and ledger._receipted(conn, tenant, current, intent):
                    ledger._authorize(conn, tenant, actor)
                    result = Outcome("committed", current)
                else:
                    result = Outcome("no_match")
            else:
                if exited:
                    # Match all generations closed by this action, but only
                    # this launch, tenant and impacted document/member range.
                    retired = conn.execute(
                        """DELETE FROM doc_sends WHERE tenant=%s AND owner_pid=%s AND owner=%s
                           AND (%s::uuid IS NULL OR %s::uuid=ANY(documents))
                           AND (%s::text IS NULL OR subject=%s)""",
                        (tenant, launch.pid, launch.owner, uid, uid, subject, subject),
                    ).rowcount
                    if retired:
                        retired_ns = time.monotonic_ns()
                # Reuse delegation, busy check, generation and audit in the
                # same transaction. Unknown owners remain fenced by PENDING.
                generation = ledger.Ledger()._change(conn, *request, collection)
                result = Outcome("committed" if generation else "recovery_required",
                                 generation, retired, exit_ns, retired_ns)
    except state_backend.StateBackendUnavailable:
        return Outcome("database_unavailable")
    return result
