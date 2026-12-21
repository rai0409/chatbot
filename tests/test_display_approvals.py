import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import tempfile
import unittest
from pathlib import Path

from webapi.display_approvals import ApprovalDenied, FieldPlan, Ledger, initialize


A = "oidc:v1:" + "a"*64
B = "oidc:v1:" + "b"*64
C = "oidc:v1:" + "c"*64
P = FieldPlan("org", "0"*32, "gen1", "1"*64, 0, "department", 6, 11,
              "2"*64, "3"*64, "4"*64, "5"*64)


def make_ledger(tmp_path):
    root = tmp_path/"private"
    root.mkdir(mode=0o700)
    p = root/"approvals.sqlite"
    return Ledger(p, initialize(p), "org", "0"*32, frozenset({A}), frozenset({B}))


def request(db, plan=P, rev=0, now=100):
    return db.change(plan, actor=A, action="request", expected_revision=rev, now=now, until=200)


def approve(db, plan=P, rev=1, now=101):
    return db.change(plan, actor=B, action="approve", expected_revision=rev, now=now)


def withdraw(db, plan=P, rev=2, now=102):
    return db.change(plan, actor=B, action="withdraw", expected_revision=rev, now=now)


class TestApprovals(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ledger = make_ledger(Path(directory.name))

    def test_scope_and_types(self):
        ledger = self.ledger
        request(ledger)
        approve(ledger)
        for k, value in dict(tenant_id="lab", authority_id="a"*32, generation_id="gen2",
                             binding_id="b"*64, column=1, start=5, end=12, field_type="receipt",
                             value_sha256="6"*64, display_sha256="7"*64, policy_sha256="8"*64,
                             detection_sha256="9"*64).items():
            with self.assertRaises(ApprovalDenied):
                ledger.snapshot((replace(P, **{k: value}),), now=101)
        for k, v in (("column", False), ("column", 0.0), ("start", 6.0), ("end", 11.0),
                     ("end", 6), ("start", -1), ("column", -1), ("field_type", "free_text")):
            with self.assertRaises(ApprovalDenied):
                replace(P, **{k: v}).keys()
        with self.assertRaises(ApprovalDenied):
            ledger.snapshot((P, P), now=101)
        for t in (True, 101.0, 100, 200):
            with self.assertRaises(ApprovalDenied):
                ledger.snapshot((P,), now=t)
        stamps = ledger.snapshot((P,), now=199)
        for bad in (2.0, True, 3):
            with self.assertRaises(ApprovalDenied):
                ledger.recheck((P,), (replace(stamps[0], revision=bad),), now=199)


    def test_dual_control_and_replay(self):
        ledger = self.ledger
        with self.assertRaises(ApprovalDenied):
            replace(ledger, reviewers=frozenset({A}))
        for wrong in (True, 0.0, -1, 1):
            with self.assertRaises(ApprovalDenied):
                request(ledger, rev=wrong)
        assert request(ledger) == 1
        with self.assertRaises(ApprovalDenied):
            ledger.snapshot((P,), now=100)
        for user in (A, C):
            with self.assertRaises(ApprovalDenied):
                ledger.change(P, actor=user, action="approve", expected_revision=1, now=101)
        for db in (replace(ledger, submitters=frozenset()), replace(ledger, reviewers=frozenset({C}))):
            with self.assertRaises(ApprovalDenied):
                approve(db)
        with self.assertRaises(ApprovalDenied):
            approve(ledger, replace(P, display_sha256="e"*64))
        with self.assertRaises(ApprovalDenied):
            approve(ledger, rev=True)
        assert approve(ledger) == 2
        with self.assertRaises(ApprovalDenied):
            approve(ledger)
        with self.assertRaises(ApprovalDenied):
            request(ledger, rev=2, now=103)
        with self.assertRaises(ApprovalDenied):
            replace(ledger, reviewers=frozenset()).snapshot((P,), now=109)
        with self.assertRaises(ApprovalDenied):
            withdraw(ledger, now=100)


    def test_revocation_and_restore(self):
        ledger = self.ledger
        plans = tuple(replace(P, column=i, field_type=kind) for i,kind in
                      enumerate(("department","receipt","product_code","lot_number","serial_number")))
        for p in plans:
            request(ledger, p)
            approve(ledger, p)
        stamps=ledger.snapshot(plans, now=101)
        replace(ledger).recheck(plans, stamps, now=101)
        for i,p in enumerate(plans):
            assert withdraw(ledger,p) == 3
            with self.assertRaises(ApprovalDenied):
                ledger.snapshot(plans, now=102)
            assert request(ledger,p,rev=3,now=103)==4
            assert approve(ledger,p,rev=4,now=104)==5
            with self.assertRaises(ApprovalDenied):
                ledger.recheck((p,), (stamps[i],), now=105)
        assert [x.revision for x in ledger.snapshot(plans, now=105)]==[5]*len(plans)
        with self.assertRaises(ApprovalDenied):
            ledger.recheck(plans, stamps, now=105)
        assert P.tenant_id.encode() not in ledger.path.read_bytes()
        assert A.encode() not in ledger.path.read_bytes()


    def test_expiry_and_cancel(self):
        ledger = self.ledger
        request(ledger)
        with self.assertRaises(ApprovalDenied):
            approve(ledger, now=200)
        assert withdraw(ledger, rev=1, now=201)==2
        with self.assertRaises(ApprovalDenied):
            ledger.change(P, actor=A, action="request", expected_revision=2, now=202, until=202)


    def test_identity_and_storage(self):
        ledger = self.ledger
        with self.assertRaises(ApprovalDenied):
            initialize(ledger.path)
        request(ledger)
        approve(ledger)
        path=ledger.path
        path.rename(path.with_suffix(".old"))
        with self.assertRaises(ApprovalDenied):
            ledger.snapshot((P,),now=101)
        assert not path.exists()
        other=initialize(path)
        with self.assertRaises(ApprovalDenied):
            ledger.snapshot((P,),now=101)
        path.chmod(0o644)
        with self.assertRaises(ApprovalDenied):
            request(replace(ledger,ledger_id=other))
        path.chmod(0o600)
        path.write_bytes(b"corrupt")
        with self.assertRaises(ApprovalDenied):
            request(replace(ledger,ledger_id=other))


    def test_raced_approval(self):
        ledger = self.ledger
        request(ledger)
        gate=Barrier(2)
        def issue():
            gate.wait(timeout=5)
            try:
                return approve(ledger)
            except ApprovalDenied:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            values=list(pool.map(lambda _:issue(),range(2)))
        assert values.count(2)==values.count(None)==1
        with sqlite3.connect(ledger.path) as db:
            assert db.execute("SELECT revision,action FROM events ORDER BY revision").fetchall()==[
                (1,"request"),(2,"approve")]
