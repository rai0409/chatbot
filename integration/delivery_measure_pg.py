"""Synchronized outer-ASGI comparison, run alone on either isolated checkout.

U has no reservation. Its after_check is the comparable final-check barrier
for after_confirm. Times measure the test harness, including observation and
restart of the private operation. Timings do not establish commit ordering.
"""
import csv
import json
import math
import os
import select
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import psycopg
import pytest
from fastapi.testclient import TestClient

from integration import document_http_pg as fixture
from integration.document_ledger_pg import T, latest, verified
from webapi import document_app
from webapi.document_ledger import Ledger

world = fixture.world
CANDIDATE = hasattr(Ledger, "reserve")
PHASES = ["normal", "before_check", "after_check", "inside_send"]
if CANDIDATE:
    PHASES.extend(["after_reserve", "after_confirm"])
LIMIT = 15
SLOW_SECONDS = 0.05

# The child uses a separate process, pool and clock observations. Acknowledgement
# follows the write call and the real psycopg commit. No credentials in argv.
WRITER = """
import json, sys, time, psycopg
from webapi import document_ledger as dl
from webapi import state_backend
generation, uid, reader = json.loads(input())
ledger = dl.Ledger()
assert ledger.snapshot('default', reader)[0] == generation
execute, commit = psycopg.Connection.execute, psycopg.Connection.commit
def count(self, *args, **kwargs):
    global queries
    queries += 1
    return execute(self, *args, **kwargs)
def timed(self):
    begin = time.monotonic_ns()
    result = commit(self)
    commits.append((begin, time.monotonic_ns()))
    return result
psycopg.Connection.execute = count
psycopg.Connection.commit = timed
print('{}', flush=True)
for line in sys.stdin:
    queries, commits = 0, []
    received = time.monotonic_ns()
    if json.loads(line) == "barrier":
        print(json.dumps(received), flush=True)
        assert json.loads(input()) == "proceed"
    try:
        ledger.change('default', 'a'*64, generation, 'revoke', uid, reader)
    except getattr(dl, 'PendingChange', ()):
        status = 'pending'
    else:
        status = 'committed'
    print(json.dumps([received, status, commits, queries]), flush=True)
state_backend.close_all()
"""


@contextmanager
def worker(case):
    proc = subprocess.Popen([sys.executable, "-c", WRITER], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)

    def request(payload=None):
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        assert select.select([proc.stdout], [], [], LIMIT)[0], "writer timeout"
        return json.loads(proc.stdout.readline())

    try:
        assert request([latest(), case.ids["A"], case.user]) == {}
        yield request
        proc.stdin.close()
        assert proc.wait(LIMIT) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(LIMIT)
        proc.stdin.close()
        proc.stdout.close()


def save(data):
    root = Path(os.environ["OUT"])
    raw = root / "race.jsonl"
    with raw.open("a") as f:
        print(json.dumps(data), file=f)
    rows = [json.loads(line) for line in raw.read_text().splitlines()]
    summary = []
    for phase in PHASES:
        trials = [r for r in rows if r["phase"] == phase]
        if not trials:
            continue
        out = dict(variant=data["variant"], phase=phase, trials=len(trials),
                   unfinished=sum(r["commit_ms"] is None for r in trials))
        for key in ("pending", "already_sending", "pre_frames", "pre_bytes", "post_frames", "post_bytes",
                    "unresolved", "false_success"):
            out[key] = sum(r[key] for r in trials)
        for key in ("commit_ms", "response_ms", "sql"):
            values = sorted(r[key] for r in trials if r[key] is not None)
            stats = [statistics.median(values), values[math.ceil(.95 * len(values))-1], max(values)] if values else [None]*3
            for metric, n in zip(("median", "p95", "max"), stats):
                out[key + "_" + metric] = round(n, 3) if n is not None else ""
        summary.append(out)
    with (root / "comparison.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=summary[0].keys())
        w.writeheader()
        w.writerows(summary)


@pytest.fixture(params=["ja", "en", "mixed"], autouse=True)
def language(monkeypatch, request):
    original = fixture.row
    if request.param == "en":
        monkeypatch.setattr(fixture, "DATES", dict(A="April 5", B="July 9", E="August 3"))

    def localized(k):
        row = original(k)
        date = fixture.DATES[k]
        if request.param == "en":
            row["text"] = f"Training applications close on {date}. Include the reference code. marker-{k}."
        elif request.param == "mixed":
            row["text"] = f"合成研修の申請期限は{date}です。Include the reference code. marker-{k}."
        return row

    monkeypatch.setattr(fixture, "row", localized)
    return request.param


def inspect_state(db, c):
    granted = db.execute("SELECT EXISTS(SELECT FROM doc_readers WHERE tenant=%s AND uid=%s AND subject=%s)",
                         (T, c.ids["A"], c.user)).fetchone()[0]
    audits = db.execute("SELECT count(*) FROM doc_changes WHERE action='revoke'").fetchone()[0]
    pending, reservations, size = 0, 0, 0
    if CANDIDATE:
        pending = db.execute("SELECT count(*) FROM doc_pending").fetchone()[0]
        reservations, size = db.execute("SELECT count(*), coalesce(sum(byte_count),0) FROM doc_sends").fetchone()
    return dict(granted=granted, audits=audits, pending=pending, reservations=reservations, size=int(size))


@pytest.mark.parametrize("phase", PHASES)
def test_commit_order(world, monkeypatch, tmp_path, language, phase):
    c = world
    if language == "en":
        # Keep the same deterministic gateway double and localize its template.
        monkeypatch.setattr(fixture, "QUESTION", "When do training applications close?")
        invoke = fixture.qa.llm_gateway.invoke

        def translate(text):
            return text.replace("合成研修の申請期限は", "Training applications close on ").replace("です。", ".")

        def english(feature, *args, **kwargs):
            response = invoke(feature, *args, **kwargs)
            if feature == "generate":
                message = response.choices[0].message
                message.content = translate(message.content)
            return response

        def stream_english(*args, **kwargs):
            for piece in invoke(*args, **kwargs):
                yield translate(piece)

        monkeypatch.setattr(fixture.qa.llm_gateway, "invoke", english)
        monkeypatch.setattr(fixture.qa.llm_gateway, "invoke_stream", stream_english)
        rules = tmp_path / "profiles/default/exported/validation_rules.json"
        profile = json.loads(rules.read_text())
        profile["rules"][0]["answer_must_contain_all"] = ["applications", "July 9"]
        rules.write_text(json.dumps(profile))
    first = fixture._payload(fixture.ask(c.u))
    assert all(fixture.DATES[k] in first["answer_text"] for k in "AB")
    assert fixture.hit(fixture._payload(fixture.ask(c.u)))
    c.calls.clear()
    d = dict(variant="candidate" if CANDIDATE else "U", phase=phase, language=language, pending=0,
             already_sending=0, pre_frames=0, pre_bytes=0, post_frames=0, post_bytes=0, unresolved=0,
             false_success=0, commit_ms=None, response_ms=None, sql=0, events=[])
    paused, resume = Event(), Event()
    received_parts = []
    stage = "before"
    origin = time.monotonic_ns()

    def mark(event, stamp=None, **kw):
        d["events"].append(dict(event=event, ns=(stamp or time.monotonic_ns())-origin, **kw))

    def stop(at):
        if phase == at and not paused.is_set():
            paused.set()
            assert resume.wait(LIMIT)

    authorized = document_app._authorized

    async def check(tenant):
        stop("before_check")
        ok = await authorized(tenant)
        mark("checked", ok=ok)
        stop("after_check")
        return ok

    async def outer(scope, receive, send):
        async def observed(message):
            entry = time.monotonic_ns()
            if message["type"] != "http.response.body" or not message.get("body"):
                return await send(message)
            # A cached A+B final can now span multiple nonempty ASGI bodies.
            body = message["body"]
            assert len(body) <= 4096
            if not received_parts:
                text = body.decode(errors="ignore")
                assert fixture.contains(text, "A") and fixture.contains(text, "B")
            received_parts.append(body)
            mark("send_entry", entry, size=len(body), stage=stage)
            if stage == "pending":
                d["pre_frames"] += 1
                d["pre_bytes"] += len(body)
            elif stage == "committed":
                d["post_frames"] += 1
                d["post_bytes"] += len(body)
            else:
                assert stage == "before"
            if phase == "inside_send":
                d["already_sending"] += 1
                stop("inside_send")
            await send(message)
            mark("send_return")
        await c.app(scope, receive, observed)

    with worker(c) as revoke, verified() as db, monkeypatch.context() as patch:
        db.commit()
        db.autocommit = True
        execute = psycopg.Connection.execute

        def count(conn, *args, **kwargs):
            if conn is not db:
                d["sql"] += 1
            return execute(conn, *args, **kwargs)

        patch.setattr(psycopg.Connection, "execute", count)
        patch.setattr(document_app, "_authorized", check)
        if CANDIDATE:
            confirmed = document_app._confirmed

            async def confirm(ticket):
                assert stage == "before"
                mark("reserved")
                stop("after_reserve")
                ok = await confirmed(ticket)
                mark("confirmed", ok=ok)
                stop("after_confirm")
                return ok

            patch.setattr(document_app, "_confirmed", confirm)
        client = TestClient(outer, cookies=c.u.cookies)
        start = time.monotonic_ns()

        def stream():
            result = fixture.ask(client, "/chat/stream")
            d["response_ms"] = (time.monotonic_ns() - start) / 1e6
            return result

        def change(first_received=None):
            nonlocal stage
            stage = "unknown"
            received, status, commits, queries = revoke()
            mark("request" if first_received is None else "resume", received)
            assert commits
            for begin, end in commits:
                mark("commit_call", begin)
                mark("commit_return", end)
            d["sql"] += queries
            state = inspect_state(db, c)
            mark(status + "_observed", **state)
            d["unresolved"] = state["reservations"]
            if status == "pending":
                d["pending"] += 1
                assert state["pending"] == state["reservations"] == 1 and state["size"] > 0
                assert state["size"] <= 4096
                assert state["granted"] and state["audits"] == 0
            else:
                if state["pending"] or state["reservations"] or state["granted"] or state["audits"] != 1:
                    d["false_success"] += 1
                    pytest.fail("writer reported an uncommitted revocation")
                d["commit_ms"] = (commits[-1][1] - (first_received or received)) / 1e6
            stage = status
            return received

        try:
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(stream)
                try:
                    if phase == "normal":
                        future.result(LIMIT)
                    else:
                        assert paused.wait(LIMIT)
                    request = change()
                    if phase == "inside_send":
                        # Controlled slow receiver, after explicit commit/pending acknowledgement.
                        time.sleep(SLOW_SECONDS)
                finally:
                    resume.set()
                response = future.result(LIMIT)
            if stage == "pending":
                change(request)
            assert stage == "committed" and not d["unresolved"]
            assert response.status_code == 200 and not c.calls
            assert response.content == b"".join(received_parts)
            if phase == "normal":
                assert len(received_parts) == 2
                assert all(fixture.DATES[k] in fixture._payload(response)["answer_text"] for k in "AB")
            elif received_parts:
                assert len(received_parts) == 1 and len(response.content) == 3072
                assert not response.content.endswith(b"\n\n")
            assert d["pending"] == int(phase in ("after_reserve", "after_confirm", "inside_send") and CANDIDATE)
            assert d["post_frames"] == int(phase == "after_check" and not CANDIDATE)
            assert d["pre_frames"] == int(phase == "after_confirm")
            assert d["already_sending"] == int(phase == "inside_send")
            assert bool(response.content) == (phase in ("normal", "inside_send", "after_confirm")
                                               or (phase == "after_check" and not CANDIDATE))
        finally:
            client.close()
            save(d)
    refreshed = fixture.ask(c.u, "/chat/stream")
    assert fixture.DATES["B"] in fixture._payload(refreshed)["answer_text"]
    assert not fixture.contains(refreshed.text, "A")
    assert ("generate", "B") in c.calls and all("A" not in keys for _, keys in c.calls)
