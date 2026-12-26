"""ASGI frame ordering with a recording ledger. Real PG exercises live in integration/."""
import asyncio
from contextlib import nullcontext
from uuid import UUID

import pytest

from rag_core import document_policy
from webapi import document_app
from webapi.routers.chat import _sse_event


class RecordingLedger:
    view = ("revision", frozenset({("", "cited"), ("", "uncited")}))
    fault = None

    def __init__(self):
        self.events = []
        self.streams = set()
        self.active = None
        self.count = 0

    def snapshot(self, tenant, subject):
        return self.view

    def reserve(self, tenant, subject, view, stream, size):
        self.events.append(("reserve", size))
        assert (tenant, subject, view) == ("default", "reader", self.view)
        self.streams.add(stream)
        assert UUID(stream).version == 4
        assert self.active is None
        self.count += 1
        self.active = self.count
        if self.fault == "reserve":
            raise ConnectionError
        return self.active

    def confirm(self, ticket):
        self.events.append(("confirm", ticket))
        assert ticket == self.active
        if self.fault == "confirm":
            raise ConnectionError
        return self.fault != "pending"

    def finish(self, ticket):
        self.events.append(("finish", ticket))
        assert ticket == self.active
        if self.fault == "finish":
            raise ConnectionError
        self.active = None
        return self.fault != "unknown"


@pytest.fixture
def recorder(monkeypatch):
    ledger = RecordingLedger()
    monkeypatch.setattr(document_app, "Ledger", lambda: ledger)
    return ledger


def frame(name):
    return _sse_event(name, {"text": "合成", "citations": ["cited"]}).encode()


def run(ledger, bodies, *, bound=True, tenant="default", media=b"text/event-stream; charset=utf-8", on_send=None):
    received = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", media)]})
        for data in bodies:
            await send({"type": "http.response.body", "body": data, "more_body": True})
        await send({"type": "http.response.body"})

    async def observe(message):
        data = message.get("body")
        if data:
            ledger.events.append(("send", ledger.active))
            if on_send:
                await on_send()
            received.append(data)
            ledger.events.append(("returned", ledger.active))

    state = {"document_tenant": tenant} if tenant else {}
    with document_policy.bind(ledger, "default", "reader") if bound else nullcontext():
        asyncio.run(document_app._Delivery(app)({"type": "http", "state": state}, None, observe))
    return received


@pytest.mark.parametrize("kinds", [("meta", "delta", "delta", "final"), ("final",), ("approved",), ("meta", "error")])
def test_each_frame_owns_one_reservation_until_send_returns(recorder, kinds):
    frames = list(map(frame, kinds))
    assert run(recorder, frames) == frames
    assert len(recorder.streams) == 1 and recorder.active is None
    events = []
    for n, data in enumerate(frames, 1):
        events.extend([("reserve", len(data)), ("confirm", n), ("send", n), ("returned", n), ("finish", n)])
    assert recorder.events == events


@pytest.mark.parametrize("tenant,bound", [("default", False), ("other", True), (None, True)])
def test_unknown_sse_context_cannot_send(recorder, tenant, bound):
    assert not run(recorder, [frame("final")], bound=bound, tenant=tenant)
    assert not recorder.events


def test_json_and_empty_bodies_do_not_reserve(recorder):
    assert run(recorder, [b"{}"], media=b"application/json") == [b"{}"]
    assert not run(recorder, [b""])
    assert not recorder.streams


@pytest.mark.parametrize("fault", ["pending", "reserve", "confirm", "finish", "unknown"])
def test_failed_reservation_never_retried_or_followed_by_old_final(recorder, fault):
    recorder.fault = fault
    first = frame("delta")
    received = run(recorder, [first, frame("final")])
    assert received == ([first] if fault in ("finish", "unknown") else [])
    assert recorder.count == 1
    assert (recorder.active is not None) == (fault in ("reserve", "finish"))


@pytest.mark.parametrize("error", [asyncio.CancelledError, TimeoutError, OSError])
def test_uncertain_send_is_never_released(recorder, error):
    async def interrupted():
        raise error

    with pytest.raises(error):
        run(recorder, [frame("delta"), frame("final")], on_send=interrupted)
    assert recorder.events[-1] == ("send", 1)
    assert recorder.active == 1


def test_timeout_cannot_release_even_if_cancellation_suppressed(recorder, monkeypatch):
    monkeypatch.setattr(document_app, "_SEND_TIMEOUT_SECONDS", 0)

    async def interrupted():
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            return

    assert run(recorder, [frame("delta"), frame("final")], on_send=interrupted) == [frame("delta")]
    assert recorder.events[-1] == ("returned", 1) and recorder.active == 1


def test_retained_binding_does_not_outlive_request(recorder):
    from contextvars import copy_context

    with document_policy.bind(recorder, "default", "reader"):
        snapshot = copy_context()
        assert document_policy.frame_scope("default") == ("reader", recorder.view)
    with pytest.raises(PermissionError):
        snapshot.run(document_policy.frame_scope, "default")
