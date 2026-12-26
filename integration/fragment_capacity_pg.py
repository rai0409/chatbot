"""Real reservations spanning permission changes. Private PG runner only."""
from uuid import uuid4

import pytest

from integration import document_ledger_pg as pg
from webapi.document_ledger import Capacity, Ledger, PendingChange

pair = pg.pair


def test_all_affected_generations_and_subjects(pair):
    a, b = pair
    db = Ledger()

    def reserve(size, subject=pg.USER, tenant=pg.T):
        return db.reserve(tenant, subject, db.snapshot(tenant, subject), str(uuid4()), size)

    for invalid in (0, -1, 4097, True, 1.0):
        with pytest.raises(ValueError):
            reserve(invalid)
    old = reserve(3071)
    assert db.confirm(old)
    pg.update("grant", a, pg.OTHER)
    with pytest.raises(Capacity):
        reserve(2)
    last = reserve(1)
    assert db.confirm(last) and last.view[0] != old.view[0]
    other = reserve(3072, pg.OTHER)
    assert db.confirm(other)
    remote = reserve(4096, pg.FOREIGN, "other")
    assert db.confirm(remote)
    with pytest.raises(PendingChange):
        pg.update("private", a)
    assert db.snapshot(pg.T, pg.USER)[1] == {("", b)}
    # The unquoted dependency B has 1 KiB left across generations.
    remainder = reserve(1024)
    assert db.confirm(remainder)
    with pytest.raises(Capacity):
        reserve(1)
    with pg.verified() as conn:
        assert conn.execute(
            """SELECT sum(byte_count) FROM doc_sends WHERE tenant=%s
               AND confirmed AND %s::uuid=ANY(documents)""", (pg.T, a),
        ).fetchone() == (6144,)
    assert db.finish(remainder)
    assert db.finish(last) and db.finish(old)
    free = reserve(4096)
    assert db.confirm(free)
    assert db.finish(other) and db.finish(remote)
    assert pg.update("private", a) != last.view[0]
    assert db.finish(free)
    with pg.verified() as conn:
        assert conn.execute("SELECT count(*) FROM doc_sends").fetchone() == (0,)
