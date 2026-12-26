"""Test-process clock for the dedicated PG suite only.

Anchor real UTC once and advance by elapsed time. Backward host time steps can
make a just-issued synthetic JWT appear to come from the future. No leeway or
changes to claim validation. PostgreSQL and the OS keep their own clocks.
"""
import time

import pytest


def anchor(mp):
    utc, start = time.time(), time.monotonic()
    mp.setattr(time, "time", lambda: utc + (time.monotonic() - start))


@pytest.fixture(autouse=True)
def steady_utc(monkeypatch):
    anchor(monkeypatch)
