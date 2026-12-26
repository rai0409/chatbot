"""Explicit barriers on both sides of admission, closure and outer ASGI sends."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event, Lock
import time

from fastapi.testclient import TestClient
import pytest

from integration import document_http_pg as http
from integration.delivery_measure_pg import worker, inspect_state, LIMIT
from integration.document_ledger_pg import verified
from webapi import document_app
from webapi.document_ledger import Ledger

world = http.world


def padded(monkeypatch):
    original = http.chat._sse_event

    def sized(name, payload):
        event = original(name, payload)
        if name != "final" or not http.contains(event, "A"):
            return event
        # JSON trailing whitespace exercises both cuts without changing any key.
        n = 8193 - len(event.encode())
        assert n > 0
        return event[:-2] + " " * n + event[-2:]

    monkeypatch.setattr(http.chat, "_sse_event", sized)


def warm(c):
    assert all(http.DATES[k] in http._payload(http.ask(c.u))["answer_text"] for k in "AB")
    assert http.hit(http._payload(http.ask(c.u)))
    c.calls.clear()


def complete(response):
    assert response.status_code == 200 and len(response.content) == 8193
    assert response.content.count(b"event: final") == 1 and response.content.endswith(b"\n\n")
    payload = http._payload(response)
    assert all(http.DATES[k] in payload["answer_text"] for k in "AB")
    assert len(payload["citations"]) == 2


def restored(c):
    for client in (c.u, c.v):
        reply = http.ask(client, "/chat/stream")
        assert not http.contains(reply.text, "A") and http.DATES["B"] in http._payload(reply)["answer_text"]
    http.update("grant", c.ids["A"], c.user)
    assert http.DATES["A"] in http._payload(http.ask(c.u, "/chat/stream"))["answer_text"]


@pytest.mark.parametrize("streams", [2, 4, 8])
@pytest.mark.parametrize("interrupt", [False, True])
def test_contended(world, monkeypatch, streams, interrupt):
    c = world
    warm(c)
    padded(monkeypatch)
    arrivals, winner, resume = Barrier(streams, timeout=LIMIT), Event(), Event()
    seen, mutex, bodies = set(), Lock(), []
    reserve, confirm = document_app._reserve, document_app._confirmed
    phase = "before"
    timeline = []

    def mark(label, **kw):
        timeline.append(dict(event=label, ns=time.monotonic_ns(), **kw))

    async def queued(tenant, stream, size):
        with mutex:
            first = stream not in seen
            seen.add(stream)
        if first:
            arrivals.wait()
        return await reserve(tenant, stream, size)

    async def held(ticket):
        valid = await confirm(ticket)
        if valid and interrupt:
            assert phase == "before"
            mark("confirmed")
            winner.set()
            assert resume.wait(LIMIT)
        return valid

    async def observe(scope, receive, send):
        async def outer(message):
            body = message.get("body", b"")
            if body:
                assert len(body) <= 4096
                mark("entry", size=len(body), stage=phase)
                bodies.append((phase, len(body)))
            await send(message)
            if body:
                mark("return")
        await c.app(scope, receive, outer)

    def stream():
        with TestClient(observe, cookies=c.u.cookies) as client:
            return http.ask(client, "/chat/stream")

    with worker(c) as write, verified() as db, monkeypatch.context() as mp:
        db.commit()
        db.autocommit = True
        mp.setattr(document_app, "_reserve", queued)
        mp.setattr(document_app, "_confirmed", held)
        with ThreadPoolExecutor(streams) as pool:
            tasks = [pool.submit(stream) for _ in range(streams)]
            try:
                if interrupt:
                    assert winner.wait(LIMIT)
                    r, status, commits, _ = write()
                    assert status == "pending" and commits
                    state = inspect_state(db, c)
                    assert state["granted"] and state["pending"] == state["reservations"] == 1
                    assert state["size"] == 3072 and not bodies
                    per_doc = db.execute("""SELECT sum(byte_count) FROM doc_sends,
                        unnest(documents) AS doc GROUP BY tenant,subject,doc""").fetchall()
                    assert per_doc == [(3072,), (3072,)]
                    mark("P_visible", request=r, commits=commits, budget=state["size"])
                    phase = "pending"
            finally:
                resume.set()
            replies = [f.result(LIMIT) for f in tasks]
        assert len(seen) == streams and not c.calls
        assert not inspect_state(db, c)["reservations"]
        if interrupt:
            assert bodies == [("pending", 3072)]
            assert all(q.status_code == 200 and not q.content.endswith(b"\n\n") for q in replies)
            assert sum(len(q.content) for q in replies) == 3072
            _, status, commits, _ = write()
            assert status == "committed" and commits
            state = inspect_state(db, c)
            assert state == dict(pending=0, reservations=0, audits=1, granted=False, size=0)
            mark("C_visible", commits=commits)
        else:
            for response in replies:
                complete(response)
            assert len(bodies) >= streams * 3
            assert sum(n for _, n in bodies) == streams * 8193
    if interrupt:
        restored(c)
    http.record("contention", dict(streams=streams, interrupt=interrupt, events=timeline,
                                    sent=sum(n for _, n in bodies), unresolved=0))


@pytest.mark.parametrize("cut", [1, 2])
def test_between_fragments(world, monkeypatch, cut):
    c = world
    warm(c)
    padded(monkeypatch)
    original = document_app._finish
    pause, release = Event(), Event()
    sent, issued = [], []

    async def stop(ticket):
        ok = await original(ticket)
        if len(sent) == cut:
            assert ok
            pause.set()
            assert release.wait(LIMIT)
        return ok

    async def observe(scope, receive, send):
        async def outer(message):
            if message.get("body"):
                sent.append(len(message["body"]))
            await send(message)
        await c.app(scope, receive, outer)

    reserve = Ledger.reserve

    def track(*args):
        ticket = reserve(*args)
        issued.append(ticket)
        return ticket

    with worker(c) as write, monkeypatch.context() as mp, ThreadPoolExecutor(1) as pool:
        mp.setattr(document_app, "_finish", stop)
        mp.setattr(Ledger, "reserve", track)
        client = TestClient(observe, cookies=c.u.cookies)
        f = pool.submit(http.ask, client, "/chat/stream")
        try:
            assert pause.wait(LIMIT)
            r, status, commits, _ = write()
            assert status == "committed" and commits
            with verified() as db:
                assert inspect_state(db, c) == dict(pending=0, reservations=0, audits=1, granted=False, size=0)
        finally:
            release.set()
        result = f.result(LIMIT)
        client.close()
        assert len(issued) == cut and sent == [3072] * cut
        assert len(result.content) == 3072 * cut and not result.content.endswith(b"\n\n")
        if cut == 1:
            with pytest.raises(json.JSONDecodeError):
                json.loads(result.content.partition(b"data: ")[2].decode(errors="ignore"))
    restored(c)
    assert all(not c.db.confirm(t) and not c.db.finish(t) for t in issued)
    http.record("cuts", dict(cut=cut, request=r, commits=commits, post=0, sent=sent, reused=0))


@pytest.mark.parametrize("cross", [False, True])
def test_open_window(world, monkeypatch, cross):
    """Force a real request before closure. It need not bound earlier deliveries."""
    c = world
    warm(c)
    padded(monkeypatch)
    paused, resume = Event(), Event()
    original = document_app._confirmed
    log = []
    issued, sizes = [], []
    stage = "rp"

    def mark(event, **fields):
        log.append(dict(event=event, ns=time.monotonic_ns(), **fields))

    def pause():
        paused.set()
        assert resume.wait(LIMIT)

    async def checked(ticket):
        assert stage == "rp"
        issued.append(ticket)
        assert await original(ticket)
        mark("confirmed")
        if len(issued) == 3 and not cross:
            pause()
        return True

    async def observe(scope, receive, send):
        async def outer(msg):
            if msg.get("body"):
                n = len(msg["body"])
                mark("entry", stage=stage, size=n)
                sizes.append((stage, n))
                if len(sizes) == 2 and cross:
                    pause()
                await send(msg)
                mark("return", stage=stage)
            else:
                await send(msg)
        await c.app(scope, receive, outer)

    with worker(c) as write, monkeypatch.context() as mp, ThreadPoolExecutor(1) as pool:
        mp.setattr(document_app, "_confirmed", checked)
        client = TestClient(observe, cookies=c.u.cookies)
        r = write("barrier")
        mark("R_observed", received=r)
        f = pool.submit(http.ask, client, "/chat/stream")
        try:
            assert paused.wait(LIMIT)
            received, status, p, _ = write("proceed")
            assert received == r and status == "pending"
            with verified() as db:
                state = inspect_state(db, c)
                assert state["pending"] == state["reservations"] == 1
                assert state["size"] == (3072 if cross else 2049)
                assert state["granted"] and not state["audits"]
            mark("P_visible", commits=p, size=state["size"])
            stage = "pc"
        finally:
            resume.set()
        reply = f.result(LIMIT)
        client.close()
        _, status, end, _ = write()
        assert status == "committed" and end
        with verified() as db:
            assert inspect_state(db, c) == dict(pending=0, reservations=0, audits=1, granted=False, size=0)
        mark("C_visible", commits=end)
    assert sizes == [("rp", 3072), ("rp", 3072)] + ([] if cross else [("pc", 2049)])
    assert len(issued) == len(sizes)
    if cross:
        assert len(reply.content) == 6144 and not reply.content.endswith(b"\n\n")
    else:
        complete(reply)
    restored(c)
    http.record("open_window", dict(cross_p=int(cross), events=log, rp_new=len(issued), rp_bytes=6144,
                                     pc_new=0, pc_bytes=2049 * int(not cross), post_bytes=0,
                                     rp_ms=(p[-1][1]-r)/1e6, rc_ms=(end[-1][1]-r)/1e6))
