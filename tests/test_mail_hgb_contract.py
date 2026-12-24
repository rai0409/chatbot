"""Synthetic CPU-only invariants. Do not use a production mailbox or model."""
import unittest
from unittest.mock import patch

import numpy as np

from eval.mail_preprocess import backends, tabular_backends
from rag_core import mail_ingest as mail


class TestMailHgb(unittest.TestCase):
    def setUp(self):
        self.x = np.arange(48, dtype=float).reshape(-1, 1)
        self.y = np.tile([0, 2, 6, 0], 12)

    def test_rounds_and_sparse_labels(self):
        model = mail.train_booster(self.x, self.y, kind="hgb", seed=42, rounds=3)
        self.assertEqual(model.n_iter_, 3)
        self.assertFalse(model.early_stopping)
        p = mail.predict_booster(model, "hgb", self.x)
        self.assertEqual(p.shape, (48, 8))
        np.testing.assert_allclose(p[:, [0, 2, 6]], model.predict_proba(self.x))
        self.assertTrue((p[:, [1, 3, 4, 5, 7]] == 0).all())
        self.assertEqual(mail.predict_booster(model, "hgb", self.x[:0]).shape, (0, 8))

    def test_body_and_noise_are_both_required(self):
        for y in (np.zeros(48, dtype=int), self.y + 1):
            with self.assertRaises(ValueError):
                mail.train_booster(self.x, y, kind="hgb", seed=42, rounds=2)

    def test_group_oof_non_multiple_of_step(self):
        groups = np.repeat(np.arange(12), 4)
        n, cv = mail.select_rounds(self.x, self.y, groups, groups, seed=42, max_rounds=5, step=3)
        self.assertEqual(set(cv["curve"]), {3, 5})
        self.assertIn(n, (3, 5))
        p = mail.valid_proba(cv["oof"], len(groups))
        from sklearn.model_selection import GroupKFold

        for train, hold in GroupKFold(3).split(self.x, self.y, groups):
            self.assertFalse(set(groups[train]) & set(groups[hold]))
            model = mail.train_booster(self.x[train], self.y[train], kind="hgb", seed=42, rounds=n)
            np.testing.assert_allclose(p[hold], mail.predict_booster(model, "hgb", self.x[hold]))

    def test_old_ids_do_not_load_any_backend(self):
        with patch.object(backends.importlib, "import_module", side_effect=AssertionError("backend load")):
            for name in ("T01", "T02", "T03"):
                with self.assertRaises(tabular_backends.BackendFailure):
                    tabular_backends.make(name, 0)
            self.assertEqual(backends.probe("lightgbm")["status"], "DEPENDENCY_UNAVAILABLE")

    def test_critical_lines_survive_confident_noise(self):
        cases = ["申請は差し戻し", "承認を撤回", "見積却下", "承認不可", "発注停止",
                 "未決裁", "要再提出", "TEL 03-0000-0000 ５ ｋｇ以下", "6缶以内", "2.5 kg以上"]
        lines = mail.split_lines("\n".join([*cases, "株式会社サンプル 営業部"]))
        probs = np.zeros((len(lines), len(mail.LABELS)))
        probs[:, 1] = 1
        for profile in ("training", "evidence"):
            result = mail.decide_lines(lines, probs, [0] * len(lines), profile=mail.PROFILES[profile],
                                       threshold=0.5, offline=True, sentence_split=True)
            self.assertEqual([x.kept_text for x in result[:-1]], cases)
            self.assertTrue(all(x.keep and not x.removed_text for x in result[:-1]))
            self.assertEqual(result[-1].keep, profile == "evidence")

    def test_retired_package_is_not_imported(self):
        import sys

        self.assertNotIn("lightgbm", sys.modules)
