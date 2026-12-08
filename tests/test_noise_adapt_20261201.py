"""データに合わせて自動で調整する部品（rag_core/noise_adapt.py）と、メールでの使い方の確認。"""

from __future__ import annotations

import argparse
import json
import random

import pytest

from rag_core import noise_adapt as na


def test_wilson_interval_contains_point_estimate():
    lo, hi = na.wilson_interval(95, 100)
    assert lo < 0.95 < hi


def test_audit_disables_only_rules_shown_to_be_imprecise():
    hits = ["bad"] * 100 + ["good"] * 100 + ["rare"] * 3 + ["policy"] * 50
    noise = [i < 70 for i in range(100)] + [True] * 100 + [False] * 3 + [False] * 50
    a = na.audit_rules(hits, noise, min_precision=0.98, exempt=["policy"])
    assert not a["bad"].enabled            # 適合率 0.70: 目標を下回ると言える → 止める
    assert a["good"].enabled
    assert a["rare"].enabled               # 3 件だけでは、下回るとは言えない → 止めない
    assert "policy" not in a               # 運用上の規則は点検しない


def test_successive_halving_finds_best_and_keeps_default():
    space = {"a": [0, 1, 2, 3, 4], "b": [0, 1, 2]}
    cands = na.sample_candidates(space, 8, seed=0, default={"a": 0, "b": 0})
    assert cands[0] == {"a": 0, "b": 0}
    best, record = na.successive_halving(cands, lambda c, f: -(c["a"] - 3) ** 2 - (c["b"] - 1) ** 2, 3)
    assert best == max(cands, key=lambda c: -(c["a"] - 3) ** 2 - (c["b"] - 1) ** 2)
    assert len(record) == len(cands)


def test_conformal_calibration_respects_budget_on_new_data():
    rng = random.Random(0)
    n_docs = 50
    scores, labels, noise = [], [], []
    for _ in range(2000):
        y = rng.random() < 0.3
        scores.append(min(1.0, max(0.0, rng.gauss(0.9 if y else 0.3, 0.15))))
        labels.append("signature")
        noise.append(y)
    pol = na.calibrate_scores(scores, labels, noise, n_docs, budget=10, flag_budget=30, conformal=True)
    fp = sum(1 for s, y in zip(scores, noise) if s >= pol.remove_at and not y)
    assert fp <= 10 * n_docs / 100
    assert pol.flag_at <= pol.remove_at


# ---- メールでの使い方（学習 → 点検・探索 → 保存 → calibrate → run の方針の照合）
pytest.importorskip("lightgbm")
pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from rag_core import mail_ingest as M  # noqa: E402

BODIES = ["来週の打ち合わせは水曜の午後でお願いします。", "資料の三ページ目の数値を確認しました。",
          "見積もりの件は社内で検討中です。", "納期は月末で問題ありません。", "会議室は二階の大会議室です。"]


def _rows(rng: random.Random, i: int):
    if i % 3 == 0:
        return [("本メールは送信専用のため返信できません。", "disc"), (rng.choice(BODIES), "body"),
                ("配信停止はこちらから行ってください。", "disc")]
    return [("田中様", "addr"), ("お世話になっております。", "greet"), (rng.choice(BODIES), "body"),
            ("よろしくお願いいたします。", "greet"), ("株式会社サンプル 営業部", "sig"), ("山田太郎", "sig"),
            ("TEL 03-1234-5678", "sig")]


def _write_gold(folder, n: int, seed: int):
    rng = random.Random(seed)
    texts, labels = [], {}
    for i in range(n):
        rows = _rows(rng, i)
        texts.append({"original_text": "\n".join(t for t, _ in rows) + f"\n{folder.name} {i}", "sender_name": f"{folder.name}-sender{i % 6}",
                      "split": "calibration" if folder.name == "target" else "train", "corpus": "AB"[i % 2]})
        labels[str(i)] = [[k, k, lab] for k, (_, lab) in enumerate(rows) if lab != "body"]
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(texts).to_parquet(folder / "gold_sample.parquet")
    (folder / "gold_labels.json").write_text(json.dumps(labels), encoding="utf-8")


def test_train_tune_audit_calibrate_and_policy_check(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "LGB_MAX_ROUNDS", 60)
    monkeypatch.setattr(M, "LGB_SPACE", {"num_leaves": [7, 15], "min_data_in_leaf": [5, 20]})
    gold, target = tmp_path / "gold", tmp_path / "target"
    _write_gold(gold, 36, seed=0)
    _write_gold(target, 24, seed=1)
    model_dir = tmp_path / "model"
    M.cmd_train(argparse.Namespace(
        out=str(model_dir), overwrite=False, seq=False, no_sudachi=True, gold_dir=str(gold), dev_only=False,
        group="corpus", feature_set="v4", embed_model="", emb_cache="", seed=0, mail_share=True, crf=False,
        crf_weight=0.5, label_thresholds=False, rounds=None, threshold=None, smooth=0.0, jobs=1,
        rule_audit=True, tune=3, tune_time=None))
    meta = json.loads((model_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["feature_set"] == "v4" and "lgb_params" in meta and "rule_audit" in meta
    sums = tmp_path / "SHA256SUMS"
    sums.write_bytes((model_dir / "SHA256SUMS").read_bytes())
    policy = tmp_path / "policy.json"
    M.cmd_calibrate(argparse.Namespace(
        model=str(model_dir), model_sums=str(sums), gold_dir=str(target), out=str(policy), profile="evidence",
        budget=10.0, flag_budget=30.0, rule_precision=0.98, label_thresholds=False, min_mails_per_label=200,
        jobs=1, overwrite=False))
    d = json.loads(policy.read_text(encoding="utf-8"))
    assert d["n_mails"] == 24 and (0.5 <= d["policy"]["remove_at"] <= 1.0 or d["policy"]["remove_at"] == 1.01)
    model = M.NoiseModel.load(model_dir, sums)
    assert M.load_policy_file(policy, model)["policy"] == d["policy"]
    d["model_meta_sha256"] = "0" * 64
    policy.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(SystemExit):
        M.load_policy_file(policy, model)          # 別のモデルの方針ファイルは使わない


def test_legacy_labels_are_mapped_and_unknown_labels_stop(tmp_path):
    gold = tmp_path / "gold"
    _write_gold(gold, 6, seed=0)
    mails = M.load_gold(gold)
    labs = {lab for m in mails for lab in m.labels}
    assert labs <= set(M.LABELS) and "boilerplate" in labs and "signature" in labs
    raw = json.loads((gold / "gold_labels.json").read_text(encoding="utf-8"))
    raw["0"] = [[0, 0, "unknown"]]
    (gold / "gold_labels.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(SystemExit):
        M.load_gold(gold)
