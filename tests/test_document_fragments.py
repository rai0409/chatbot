"""Event bytes and reservation lifetime at the ASGI edge and Node receiver."""
import base64
import json
import subprocess

import pytest

from test_document_delivery import RecordingLedger, run
from webapi import document_app
from webapi.document_ledger import Capacity
from webapi.routers.chat import _sse_event


def event(name, payload):
    return _sse_event(name, payload).encode()


def terminal(kind, size, label):
    name = "approved" if kind == "approved" else "final"
    data = dict(answer_text="", citations=[dict(source_doc="example.pdf", number=2)],
                answer_mode="approved_exact" if name == "approved" else "grounded")
    prefix = event(name, data).index(b'""') + 1
    pad = "x" * (3071 - prefix) if size == 8193 else ""
    data["answer_text"] = pad + "🧭" + label + " e\u0301\n[1]"
    data["answer_text"] += "x" * (size - len(event(name, data)))
    encoded = event(name, data)
    assert len(encoded) == size
    if size == 8193:
        assert encoded[3071:3075] == "🧭".encode()
    return encoded, data


def deliver(monkeypatch, bodies, ledger=None):
    ledger = ledger or RecordingLedger()
    monkeypatch.setattr(document_app, "Ledger", lambda: ledger)
    return run(ledger, bodies)


def receive(cases):
    rows = [dict(wire=base64.b64encode(wire).decode("ascii"), complete=complete, stop=stop)
            for wire, complete, stop in cases]
    check = subprocess.run(["node", "tests/fixtures/document_receiver.cjs"],
                           input=json.dumps(rows), capture_output=True, text=True, timeout=30)
    assert check.returncode == 0, check.stderr
    assert int(check.stdout) == 3 * len(rows)


META = event("meta", {})
DELTA = event("delta", {"text": "仮 provisional"})
ERROR = event("error", {})


@pytest.mark.parametrize("size", [4095, 4096, 4097, 8193])
@pytest.mark.parametrize("kind", ["normal", "cached", "approved"])
def test_complete_event_and_receiver(monkeypatch, kind, size):
    cases = []
    for label in ("合成", "synthetic", "合成 synthetic"):
        last, payload = terminal(kind, size, label)
        # Cache hit emits a single final. Real hit detection uses the PG gate.
        events = [META, DELTA, last] if kind == "normal" else [last]
        ledger = RecordingLedger()
        sent = deliver(monkeypatch, events, ledger)
        expected = [body[i:i + 3072] for body in events for i in range(0, len(body), 3072)]
        assert sent == expected and b"".join(sent) == b"".join(events)
        lifetime = []
        for i, body in enumerate(expected, 1):
            lifetime.extend([("reserve", len(body)), ("confirm", i), ("send", i), ("returned", i), ("finish", i)])
        assert ledger.events == lifetime and len(ledger.streams) == 1 and not ledger.active
        cases.append((b"".join(sent), payload, None))
    receive(cases)


def test_unfinished_deltas_and_fragment_closures(monkeypatch):
    last, _ = terminal("normal", 8193, "合成 synthetic")
    start = META + DELTA
    aborted = [(start, None, mode) for mode in (None, "broken", "abort", "local")]
    aborted.extend([(start + last[:100], None, None), (start + ERROR, None, None)])
    for cutoff in (3072, 6144):
        ledger = RecordingLedger()
        finish = ledger.finish

        def change_after_send(ticket):
            if ticket == 2 + cutoff // 3072:
                ledger.fault = "pending"
            return finish(ticket)

        ledger.finish = change_after_send
        sent = deliver(monkeypatch, [META, DELTA, last, ERROR, last], ledger)
        assert b"".join(sent) == start + last[:cutoff]
        assert ledger.count == len(sent) + 1 and ledger.active is None
        aborted.append((b"".join(sent), None, None))
    aborted.append((start + last[:-1], None, None))
    receive(aborted)


@pytest.mark.parametrize("capacity_available", [True, False])
def test_only_capacity_can_retry_and_wait_is_bounded(monkeypatch, capacity_available):
    ledger = RecordingLedger()
    reserve = ledger.reserve
    attempts = []

    def refused(*args):
        attempts.append(args)
        if len(attempts) <= 2 or not capacity_available:
            raise Capacity
        return reserve(*args)

    monkeypatch.setattr(document_app, "_CAPACITY_RETRIES", 2)
    ledger.reserve = refused
    sent = deliver(monkeypatch, [DELTA], ledger)
    assert len(attempts) == 3 and len(set(attempts)) == 1
    assert sent == ([DELTA] if capacity_available else [])
    assert ledger.count == int(capacity_available)
