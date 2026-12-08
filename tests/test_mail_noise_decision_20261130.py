"""ノイズ判定の共通部品（rag_core/noise_decision.py）と、メールの行の判定の改修の確認。"""

from __future__ import annotations

import numpy as np
import pytest

from rag_core import mail_ingest as M
from rag_core.noise_decision import (FLAG, KEEP, REMOVE, DecisionPolicy, conformal_body_threshold, decide,
                                     recall_at_budget, threshold_for_budget)


def test_decide_three_way_and_label_override():
    pol = DecisionPolicy(remove_at=0.9, flag_at=0.6, remove_at_by_label={"signature": 0.9, "greeting": 0.97})
    assert decide(0.95, "signature", pol) == REMOVE
    assert decide(0.95, "greeting", pol) == FLAG
    assert decide(0.7, "signature", pol) == FLAG
    assert decide(0.5, "signature", pol) == KEEP
    assert DecisionPolicy.from_dict(pol.to_dict()) == pol


def test_policy_rejects_out_of_range():
    with pytest.raises(ValueError):
        DecisionPolicy(remove_at=1.5)


def test_threshold_for_budget_limits_body_deletions():
    scores = [0.99, 0.98, 0.97, 0.96, 0.5, 0.4]
    noise = [True, False, True, False, True, False]
    # 100 件あたり 50 行 × 2 件 = 1 行まで
    t = threshold_for_budget(scores, noise, n_docs=2, budget=50)
    removed_body = sum(1 for s, y in zip(scores, noise) if s >= t and not y)
    assert removed_body <= 1
    assert recall_at_budget(scores, noise, 2, (50,))["R@50"] == pytest.approx(2 / 3)


def test_conformal_threshold_bounds_body_rate():
    body = [i / 100 for i in range(100)]
    t = conformal_body_threshold(body, alpha=0.05)
    assert sum(1 for s in body if s >= t) / len(body) <= 0.05


def _lines(text: str):
    return M.split_lines(text)


def test_notice_header_block_is_not_structural():
    text = ("差出人：taro_yamada@example.co.jp\n宛先：jiro_sato@example.co.jp\n件名：資料の送付\n"
            "上記メールを送信しました。\n解凍パスワード：abc123\n")
    lines = _lines(text)
    units, _ = M.segment_mail(lines, own_header_at_top=False)
    assert M.structural_lines(lines, units) == set()


def test_quoted_header_block_stays_structural():
    text = ("承知しました。\n\n-----Original Message-----\n差出人：taro_yamada@example.co.jp\n"
            "宛先：jiro_sato@example.co.jp\n件名：日程\n\n来週の打ち合わせの日程をご相談させてください。\n"
            "候補を三つ挙げます。\n")
    lines = _lines(text)
    units, _ = M.segment_mail(lines, own_header_at_top=False)
    assert M.structural_lines(lines, units)


def test_thanks_with_fact_is_not_forced_by_rule():
    lines = _lines("担当交代となり大変申し訳ございません。\nよろしくお願いいたします。\n")
    proba = np.zeros((len(lines), len(M.LABELS)))
    proba[:, 0] = 1.0              # モデルはどちらも本文と判定
    ds = M.decide_lines(lines, proba, [0.0] * len(lines), profile=M.PROFILES["training"], threshold=0.9)
    assert ds[0].keep                         # お礼・詫びの規則では消さない
    assert ds[1].keep and ds[1].kept_text == lines[1].body


@pytest.mark.parametrize("threshold", [0.9, DecisionPolicy(remove_at=0.9, flag_at=0.6)])
def test_confident_model_prediction_is_removed(threshold):
    # 判定の値とラベル一覧の名前の衝突（REMOVE）で、消すべき行が印だけになった不具合の再発防止
    lines = _lines("営業部 第二課\n")
    proba = np.zeros((1, len(M.LABELS)))
    proba[0, 0], proba[0, M.LABEL_INDEX["signature"]] = 0.02, 0.98
    d = M.decide_lines(lines, proba, [0.0], profile=M.PROFILES["training"], threshold=threshold,
                       offline=True, protect_chat=False)[0]
    assert not d.keep and d.reason == "model:signature" and not d.flag


def test_flag_band_keeps_line():
    lines = _lines("来週の会議は会議室Aで行います。\n")
    proba = np.zeros((1, len(M.LABELS)))
    proba[0, 0], proba[0, M.LABEL_INDEX["signature"]] = 0.3, 0.7
    pol = DecisionPolicy(remove_at=0.9, flag_at=0.6)
    d = M.decide_lines(lines, proba, [0.0], profile=M.PROFILES["evidence"], threshold=pol, offline=True, protect_chat=False)[0]
    assert d.keep and d.flag and d.reason == "flag:signature"


def test_model_matrix_fails_closed_on_unknown_columns():
    feats = M.Feats(("text.len",), np.zeros((2, 1), dtype=np.float32))
    model = M.NoiseModel(None, ["text.len", "column.unknown"], None, np.ones((8, 8)), np.ones(8), feature_set="ja")
    with pytest.raises(ValueError):
        model.matrix(feats, {})


def test_label_thresholds_respect_budget_and_favor_clean_labels():
    from rag_core.noise_decision import allocate_label_thresholds

    rng = np.random.default_rng(0)
    scores, labels, noise = [], [], []
    for lab, body_rate in (("signature", 0.02), ("greeting", 0.3)):
        for _ in range(400):
            y = rng.random() > body_rate
            scores.append(float(np.clip(rng.normal(0.95 if y else 0.8, 0.05), 0, 1)))
            labels.append(lab)
            noise.append(bool(y))
    default, by_label = allocate_label_thresholds(scores, labels, noise, n_docs=100, budget=10)
    fp = sum(1 for s, lab, y in zip(scores, labels, noise) if not y and s >= by_label.get(lab, default))
    assert fp <= 10
    assert by_label["signature"] <= by_label["greeting"]       # 本文が混ざりにくいラベルほど、しきい値を低くできる
