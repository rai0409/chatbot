"""Isolated load meter. Same source copied into both trees. No HTTP network.

The sole writer receives revoke after the leader announces its durable
reservation (parallel), on entry to send (slow), or after the complete
answer (normal). All four parallel workers meet before reserve. Only the
leader proceeds until R; followers race the writer at R, never waiting
for all grants. Confirmation is gated on an independent observation of P.
In slow mode send returns at the R+50 ms deadline, with observed overrun
recorded. Ambiguous COMMIT windows cannot pass. No failed id is retried.
"""
import csv
import json
import multiprocessing
import os
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

from integration import document_http_pg as h
from integration.document_ledger_pg import verified, ADMIN, T
from integration.document_test_clock import anchor
from webapi import document_app, state_backend
from webapi.document_ledger import PendingChange
from rag_core import store


world = h.world
SEED = 3404
LIMIT = 15
VERSION = os.environ.get("LOAD_VERSION")
CLOCK = time.monotonic_ns
PHASES = ("normal", "slow", "parallel")
LANGUAGES = ("ja", "en", "mixed")
FIELDS = (
    "variant phase trial language completed http401 rc_ms rp_ms wait_ms first_ms answer_ms "
    "sql sql_ms bytes sql_per_kib reservations pending p_bytes rp_new pc_new post_new "
    "rp_frames rp_bytes pc_frames pc_bytes post_frames post_bytes r_active r_active_bytes "
    "p_active p_active_bytes c_active c_active_bytes cross_p unresolved false_success reason "
    "p_count release_ms max_body"
).split()


@pytest.fixture(params=LANGUAGES, autouse=True)
def language(monkeypatch, request):
    if request.param == "en":
        monkeypatch.setattr(h, "DATES", dict(A="April 5", B="July 9", E="August 3"))
    base = h.row

    def row(k):
        result = base(k)
        date = h.DATES[k]
        if request.param == "en":
            result["text"] = f"Training applications close on {date}. Include the reference code. marker-{k}."
        if request.param == "mixed":
            result["text"] = f"合成研修の申請期限は{date}です。Include the reference code. marker-{k}."
        return result

    monkeypatch.setattr(h, "row", row)
    return request.param


def english_worker(mp, folder):
    mp.setattr(h, "QUESTION", "When do training applications close?")
    invoke = h.qa.llm_gateway.invoke

    def english(feature, *args, **kwargs):
        result = invoke(feature, *args, **kwargs)
        if feature == "generate":
            msg = result.choices[0].message
            msg.content = msg.content.replace("合成研修の申請期限は", "Training applications close on ").replace("です。", ".")
        return result

    mp.setattr(h.qa.llm_gateway, "invoke", english)
    path = folder / "profiles/default/exported/validation_rules.json"
    profile = json.loads(path.read_text())
    profile["rules"][0]["answer_must_contain_all"] = ["applications", "July 9"]
    path.write_text(json.dumps(profile))


def millis(ns):
    return round(ns / 1e6, 6)


def counters(mp, monitor=None):
    counter = dict(sql=0, ns=0, commits=[])
    execute, commit = psycopg.Connection.execute, psycopg.Connection.commit

    def count(conn, *args, **kw):
        if conn is monitor:
            return execute(conn, *args, **kw)
        begin = CLOCK()
        try:
            return execute(conn, *args, **kw)
        finally:
            counter["ns"] += CLOCK() - begin
            counter["sql"] += 1

    def observe(conn):
        start = CLOCK()
        result = commit(conn)
        if conn is not monitor:
            counter["commits"].append([start, CLOCK()])
        return result

    mp.setattr(psycopg.Connection, "execute", count)
    mp.setattr(psycopg.Connection, "commit", observe)
    return counter


def _receive(pipe, seconds=LIMIT):
    if not pipe.poll(seconds):
        raise TimeoutError
    return pipe.recv()


def _worker(channel, sync, index, folder, corpus, vectors, principal, language, dates):
    with pytest.MonkeyPatch.context() as mp:
        anchor(mp)
        mp.setattr(h, "DATES", dates)
        app, user, other, foreign, identity, _, _, calls, chunks = h.configure_worker(
            mp, folder, os.environ["DOCUMENT_INDEX_KEY"])
        if language == "en":
            english_worker(mp, folder)
        assert identity == principal
        chunks.write_bytes(corpus)
        store.get_vectorstore().upsert(**vectors)
        counter = counters(mp)
        original, confirmed = document_app._reserve, document_app._confirmed

        async def reserve(tenant, stream, size):
            if phase == "parallel" and not result["attempts"]:
                result["barrier"] = CLOCK()
                sync.aligned.wait(LIMIT)
                if not control and index != leader:
                    assert sync.received.wait(LIMIT)
            attempt = dict(start=CLOCK(), size=size)
            result["attempts"].append(attempt)
            try:
                return await original(tenant, stream, size)
            finally:
                attempt["end"] = CLOCK()

        async def confirm(ticket):
            when = CLOCK()
            attempt = result["attempts"][-1]
            attempt.update(reserved=when, commit=counter["commits"][-1])
            if phase == "parallel" and not control:
                if index == leader:
                    sync.trigger.set()
                assert sync.observed.wait(LIMIT)
            attempt["confirm"] = CLOCK()
            return await confirmed(ticket)

        async def outer(scope, receive, send):
            async def observed(message):
                start = CLOCK()
                body = message.get("body", b"")
                if message["type"] != "http.response.body" or not body:
                    return await send(message)
                event = dict(start=start, size=len(body))
                result["sends"].append(event)
                try:
                    if phase == "slow" and len(result["sends"]) == 1:
                        if control:
                            deadline = start + 50_000_000
                        else:
                            sync.trigger.set()
                            assert sync.received.wait(LIMIT)
                            deadline = sync.r.value + 50_000_000
                        remaining = deadline - CLOCK()
                        if remaining > 0:
                            time.sleep(remaining / 1e9)
                        event["released"] = CLOCK()
                    return await send(message)
                finally:
                    event["end"] = CLOCK()
            await app(scope, receive, observed)

        mp.setattr(document_app, "_reserve", reserve)
        mp.setattr(document_app, "_confirmed", confirm)
        with TestClient(outer, cookies=user.cookies) as client, TestClient(app, cookies=user.cookies) as prime:
            channel.send("ready")
            while True:
                item = _receive(channel, 900)
                if item is None:
                    break
                phase, leader, control, prepare = item
                result = dict(worker=index, attempts=[], sends=[], status=0, ok=False)
                try:
                    if prepare:
                        resp = h.ask(prime)
                        result["status"] = resp.status_code
                        assert resp.status_code == 200
                        assert all(d in h._payload(resp)["answer_text"] for d in [dates["A"], dates["B"]])
                    calls.clear()
                    counter.update(sql=0, ns=0, commits=[])
                    result["start"] = CLOCK()
                    response = h.ask(client, "/chat/stream")
                    result["end"] = CLOCK()
                    result.update(status=response.status_code, sql=counter["sql"], ns=counter["ns"])
                    assert response.status_code == 200 and not calls
                    if control or phase == "normal":
                        payload = h._payload(response)
                        assert all(dates[k] in payload["answer_text"] for k in "AB")
                        assert len(payload["citations"]) == 2 and h.hit(payload)
                    result["ok"] = True
                except Exception as error:  # noqa: BLE001  Report only the failure type and wake the waiting worker.
                    result["failure"] = type(error).__name__
                    sync.trigger.set()
                channel.send(result)
        for c in (user, other, foreign):
            c.close()
        store.reset_vectorstore_clients()
        state_backend.close_all()


@contextmanager
def pool(case, folder, language):
    ctx = multiprocessing.get_context("spawn")
    sync = SimpleNamespace(aligned=ctx.Barrier(4), received=ctx.Event(), trigger=ctx.Event(),
                           observed=ctx.Event(), r=ctx.Value("q", 0))
    processes, channels = [], []
    try:
        for index in range(4):
            area = folder / f"server-{index}"
            area.mkdir()
            parent, child = ctx.Pipe()
            worker = ctx.Process(target=_worker, args=(
                child, sync, index, area, case.chunks.read_bytes(),
                store.get_vectorstore().get(include=["embeddings"]), case.user, language, h.DATES))
            worker.start()
            child.close()
            processes.append(worker)
            channels.append(parent)
        for channel in channels:
            assert _receive(channel, 60) == "ready"
        yield sync, channels
        for channel in channels:
            channel.send(None)
        for p in processes:
            p.join(LIMIT)
            assert p.exitcode == 0
    finally:
        for p in processes:
            if p.is_alive():
                p.kill()
            p.join(LIMIT)
        for channel in channels:
            channel.close()


def inspect_state(conn, c):
    row = conn.execute("""
        SELECT EXISTS(SELECT FROM doc_readers WHERE tenant=%s AND uid=%s AND subject=%s),
               (SELECT count(*) FROM doc_pending), (SELECT count(*) FROM doc_sends),
               (SELECT coalesce(sum(byte_count),0)::bigint FROM doc_sends),
               (SELECT count(*) FROM doc_changes WHERE action='revoke')
    """, (T, c.ids["A"], c.user)).fetchone()
    return dict(granted=row[0], pending=row[1], active=row[2], size=row[3], audits=row[4], seen=CLOCK())


def _finish(rows, row):
    row["http401"] += sum(v["status"] == 401 for v in rows)
    if not all(v["ok"] for v in rows):
        row["reason"] = next(v.get("failure", "response") for v in rows if not v["ok"])
        raise AssertionError("invalid worker result")


def run_one(c, monitor, sync, channels, counts, row, log, control):
    phase = row["phase"]
    leader = (SEED + row["trial"]) % 4
    clients = channels if phase == "parallel" else [channels[leader]]
    before = log["before"] = inspect_state(monitor, c)
    generation, grants = c.db.snapshot(T, c.user)
    assert grants == {("", c.ids[k]) for k in "AB"}
    assert before["granted"] and not before["pending"] and not before["active"]
    sync.received.clear()
    sync.trigger.clear()
    sync.observed.clear()
    if control:
        for client in clients:
            client.send((phase, leader, True, True))
        full = log["control"] = [_receive(channel) for channel in clients]
        _finish(full, row)
    counts.update(sql=0, ns=0, commits=[])
    for client in clients:
        client.send((phase, leader, False, not control))
    if phase == "normal":
        streams = log["streams"] = [_receive(channel) for channel in clients]
        _finish(streams, row)
        full = streams
    else:
        assert sync.trigger.wait(LIMIT)
    request = (T, ADMIN, generation, "revoke", c.ids["A"], c.user)
    r = log["r"] = CLOCK()
    sync.r.value = r
    sync.received.set()
    try:
        committed = c.db.change(*request)
    except PendingChange:
        committed = None
    first_commit = log["p"] = counts["commits"][-1]
    pending = log["p_observed"] = inspect_state(monitor, c)
    row.update(pending=int(committed is None), rp_ms=millis(first_commit[1]-r),
               p_bytes=pending["size"], p_count=pending["active"])
    assert (committed is None) == (phase != "normal")
    if not committed:
        assert pending["pending"] == 1 and pending["granted"] and pending["active"] >= 1
        assert before["audits"] == pending["audits"]
        sync.observed.set()
        streams = log["streams"] = [_receive(channel) for channel in clients]
        _finish(streams, row)
        log["retry"] = CLOCK()
        committed = c.db.change(*request)
    final_commit = log["c"] = counts["commits"][-1]
    after = log["c_observed"] = inspect_state(monitor, c)
    row.update(unresolved=after["active"], rc_ms=millis(final_commit[1]-r),
               false_success=int(bool(after["pending"] or after["active"] or after["granted"]
                                      or after["audits"] != before["audits"] + 1)))
    assert not row["false_success"]
    log["writer"] = dict(counts, commits=counts["commits"].copy())
    if control or phase == "normal":
        row["first_ms"] = millis(min(v["sends"][0]["start"] - v["start"] for v in full))
        row["answer_ms"] = millis(max(v["end"] - v["start"] for v in full))
    sends = [event for stream in streams for event in stream["sends"]]
    attempts = [item for stream in streams for item in stream["attempts"]]
    times = [v["reserved"] for v in attempts if "reserved" in v]
    row.update(sql=counts["sql"] + sum(v["sql"] for v in streams),
               sql_ms=millis(counts["ns"] + sum(v["ns"] for v in streams)),
               bytes=sum(event["size"] for event in sends), reservations=len(times),
               wait_ms=millis(max(a.get("reserved", a["end"]) - a["start"] for a in attempts)),
               max_body=max((event["size"] for event in sends), default=0))
    if row["bytes"]:
        row["sql_per_kib"] = round(row["sql"] * 1024 / row["bytes"], 6)
    if phase == "slow":
        row["release_ms"] = millis(sends[0]["released"] - r)
    # The gates establish R and the two COMMIT boundaries. Parallel
    # reservations are ordered by independent P visibility (some replies
    # may return after P). No further grants may succeed after P.
    assert all(not (a <= s["start"] <= b or a <= s["end"] <= b)
               for a, b in [first_commit, final_commit] for s in sends)
    p, end = first_commit[1], final_commit[1]
    for name, lower, upper in (("rp", r, p), ("pc", p, end), ("post", end, CLOCK())):
        selected = [s for s in sends if lower <= s["start"] < upper]
        row[name + "_frames"] = len(selected)
        row[name + "_bytes"] = sum(s["size"] for s in selected)
    row["cross_p"] = sum(s["start"] < p < s["end"] for s in sends)
    for name, stamp in (("r", r), ("p", p), ("c", end)):
        active = [s for s in sends if s["start"] < stamp < s["end"]]
        row[name + "_active"] = len(active)
        row[name + "_active_bytes"] = sum(s["size"] for s in active)
    # Every worker is joined before C (or before R in normal mode).
    # No reservations can disappear before P in parallel because confirmation
    # waits for the observer. In slow mode the first send spans P.
    before_r = sum(t < r for t in times)
    row["post_new"] = sum(t >= end for t in times)
    row["pc_new"] = sum(t >= pending["seen"] for t in times) if phase == "normal" else (
        len(times) - pending["active"] - row["post_new"])
    row["rp_new"] = len(times) - before_r - row["pc_new"] - row["post_new"]
    assert row["pc_new"] == row["post_new"] == 0
    if phase == "parallel":
        assert all(v["barrier"] < r for v in streams)
        assert len(times) == pending["active"] and not sends
        assert before_r == 1 and all(v["attempts"][0]["start"] >= r for v in streams
                                     if v["worker"] != leader)
        assert all(a["confirm"] >= pending["seen"] for a in attempts if "reserved" in a)
        assert pending["size"] == sum(a["size"] for a in attempts if "reserved" in a)
    elif phase == "slow":
        assert len(times) == len(sends) == row["cross_p"] == 1
        assert times[0] < r and pending["size"] == sends[0]["size"]
    else:
        assert all(s["end"] < r for s in sends) and max(times) < r
    assert not row["post_frames"] and end >= p >= r
    assert all(v["end"] < final_commit[0] for v in streams)
    if VERSION == "candidate":
        assert max(row["p_bytes"], row["pc_bytes"], row["max_body"]) <= 4096
    c.db.change(T, ADMIN, committed, "grant", c.ids["A"], c.user)
    row["completed"] = 1


def append(out, row, log):
    with (out / "load.jsonl").open("a") as f:
        print(json.dumps(dict(**row, timeline=log), separators=(",", ":")), file=f)
    exists = (out / "load.csv").exists()
    with (out / "load.csv").open("a", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def test_load(world, tmp_path, monkeypatch, language):
    start, stop = int(os.environ.get("LOAD_START", 0)), int(os.environ.get("LOAD_STOP", 1000))
    assert VERSION in ("V", "candidate") and 0 <= start < stop <= 1000
    out = Path(os.environ["OUT"])
    journal = out / "started.jsonl"
    used = {tuple(json.loads(s)) for s in journal.read_text().splitlines()} if journal.exists() else set()
    todo = [trial for trial in range(start, stop) if LANGUAGES[trial % 3] == language]
    if not todo:
        return
    with pool(world, tmp_path, language) as (sync, channels), verified() as monitor:
        monitor.commit()
        monitor.autocommit = True
        counts = counters(monkeypatch, monitor)
        for phase in PHASES:
            pending = [n for n in todo if (VERSION, phase, n) not in used]
            if not pending:
                continue
            for n in [-1, *pending]:
                row = dict(variant=VERSION, phase=phase, trial=n, language=language,
                           completed=0, http401=0, false_success=0, reason="")
                log = {}
                if n >= 0:
                    with journal.open("a") as f:
                        print(json.dumps([VERSION, phase, n]), file=f)
                try:
                    run_one(world, monitor, sync, channels, counts, row, log, phase != "normal" and n < 36)
                except BaseException as error:
                    row["reason"] = row["reason"] or type(error).__name__
                    raise
                finally:
                    if n < 0:
                        with (out / "warmup.jsonl").open("a") as f:
                            print(json.dumps(dict(**row, timeline=log)), file=f)
                    else:
                        append(out, row, log)
