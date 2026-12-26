"""Persistence boundary for regular chat. Only fictional inputs and temporary audit files."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from rag_core import audit_log, audit_view, review_queue
from webapi import records_hook
from webapi.audit_export import safe_export


class TestChatLogMinimization(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "audit" / "chat_events.jsonl"
        for item in (
            patch.object(config, "RUNS_DIR", str(self.root)),
            patch.object(config, "AUDIT_CHAT_ENABLED", True),
            patch.dict(os.environ, APP_ENV="production", AUDIT_QUESTION_MODE="", AUDIT_MAX_BYTES="1048576"),
        ):
            item.start()
            self.addCleanup(item.stop)

    def write(self, **extra):
        event = {
            "tenant_id": "default", "request_id": "server-1", "answer_mode": "grounded",
            "citations_count": 2, "question": "秘密テスト", "trace_id": "private-trace",
            "normalized_input_question": "private-query", "canonical_question": "private-canonical",
            "normalized_question": "private-normalized", "normalized_query": "private-rewrite",
            "top_source_docs": ["private-top.pdf"], "cited_source_docs": ["private-cited.pdf"],
            "matched_alias": "private-alias", "unknown_future_field": {"text": "private-nested"},
            "conversation_context": {"rewritten_query": "private-thread"},
            **extra,
        }
        original = json.dumps(event)
        audit_log.append_audit_event("chat", event)
        self.assertEqual(json.dumps(event), original)
        return json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])

    def test_no_raw_text_even_with_weaker_production_settings(self):
        for mode in ("", "mask", "plain", "drop", "invalid"):
            with self.subTest(mode=mode), patch.dict(os.environ, AUDIT_QUESTION_MODE=mode):
                r = self.write()
                self.assertNotIn("question", r)
                self.assertNotIn("private-", json.dumps(r))
                self.assertEqual((r["request_id"], r["citations_count"]), ("server-1", 2))
                self.assertIn("actor", r)
        self.assertEqual(audit_view.verify("chat")["checked"], 5)
        self.assertTrue(audit_view.verify("chat")["ok"])

    def test_explicit_hash_does_not_double_hash(self):
        with patch.dict(os.environ, AUDIT_QUESTION_MODE="hash"):
            r = self.write()
        self.assertEqual(r["question"], "sha256:" + hashlib.sha256("秘密テスト".encode()).hexdigest())
        self.assertNotIn("private-", json.dumps(r))

    def test_dev_and_explicit_drop(self):
        with patch.dict(os.environ, APP_ENV="development", AUDIT_QUESTION_MODE="plain"):
            self.assertEqual(self.write()["cited_source_docs"], ["private-cited.pdf"])
        with patch.dict(os.environ, APP_ENV="development", AUDIT_QUESTION_MODE="mask"):
            self.assertEqual(self.write(question="test@example.invalid 123")["question"], "[email] ###")
        with patch.dict(os.environ, APP_ENV="development", AUDIT_QUESTION_MODE="drop"):
            self.assertNotIn("private-", json.dumps(self.write()))
        self.assertTrue(audit_log.verify_chain(self.path)["ok"])

    def test_cache_review_and_aggregate_exports(self):
        r = self.write(cache_hit=True, streamed=True, origin_request_id="server-0",
                       answer_mode="fallback_no_answer", review_required=True)
        self.assertTrue(r["review_required"])
        self.assertEqual(r["origin_request_id"], "server-0")
        result = safe_export([r])[0]
        self.assertEqual((result["count"], result["avg_citations"]), (1, 2.0))
        self.assertTrue(result["streamed"] and result["cache_hit"])
        output = self.root / "queue.jsonl"
        review_queue.build_review_queue(chat_events=self.path, feedback_events=self.root / "none", output=output)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["request_id"], "server-1")

    def test_evidence_is_a_separate_contract(self):
        with patch.dict(os.environ, AUDIT_EVIDENCE_ENABLED="1"):
            self.assertTrue(audit_log.append_evidence_audit_event(
                {"request_id": "server-1", "cited": [{"source_doc": "example.pdf"}]}))
        ev = self.root / "audit" / "evidence_events.jsonl"
        self.assertEqual(json.loads(ev.read_text(encoding="utf-8"))["cited"][0]["source_doc"], "example.pdf")
        self.assertTrue(audit_log.verify_chain(ev)["ok"])

    def test_recording_failure_does_not_log_the_exception(self):
        with patch.object(records_hook.records, "effective_level", side_effect=ValueError("private-error")):
            with self.assertLogs(level="ERROR") as messages:
                records_hook.record_chat(None, None, tenant_id="default", question="private-input", payload={})
        self.assertEqual(len(messages.records), 1)
        self.assertNotIn("private-", messages.output[0])
        self.assertIsNone(messages.records[0].exc_info)
