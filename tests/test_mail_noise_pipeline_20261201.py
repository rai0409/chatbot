"""メールの構成比・CRF・ラベルごとのしきい値を付けたモデルの、学習 → 保存 → 照合して読み込み → 判定の通し確認。"""

from __future__ import annotations

import random

import pytest

pytest.importorskip("lightgbm")
pytest.importorskip("pycrfsuite")

from rag_core import mail_ingest as M  # noqa: E402

BODIES = ["来週の打ち合わせは水曜の午後でお願いします。", "資料の三ページ目の数値を確認しました。",
          "見積もりの件は社内で検討中です。", "納期は月末で問題ありません。", "会議室は二階の大会議室です。"]


def _mail(idx: int, rng: random.Random, notice: bool) -> M.GoldMail:
    if notice:
        rows = [("本メールは送信専用のため返信できません。", "disc"), ("ご利用ありがとうございます。", "tmpl"),
                (rng.choice(BODIES), "body"), ("配信停止はこちらから行ってください。", "disc"),
                ("Copyright Sample Inc. All rights reserved.", "disc")]
    else:
        rows = [("田中様", "addr"), ("お世話になっております。", "greet"), (rng.choice(BODIES), "body"),
                (rng.choice(BODIES), "body"), ("よろしくお願いいたします。", "greet"), ("--", "sep"),
                ("株式会社サンプル 営業部", "sig"), ("山田太郎", "sig"), ("TEL 03-1234-5678", "sig")]
    text = "\n".join(t for t, _ in rows) + "\n"
    lines = M.split_lines(text)
    units, _ = M.segment_mail(lines, own_header_at_top=True)
    return M.GoldMail(idx, text, f"sender{idx % 6}@example.co.jp", "train", "",
                      [M.LEGACY_LABELS.get(lab, lab) for _, lab in rows], len(lines),
                      lines, units)


def test_train_save_load_predict(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "LGB_MAX_ROUNDS", 100)
    rng = random.Random(0)
    mails = [_mail(i, rng, notice=i % 3 == 0) for i in range(36)]
    group_of = lambda m: m.sender  # noqa: E731
    groups = [group_of(m) for m in mails]
    stats = M.LineStats.build((m.text, m.sender) for m in mails)
    feats = M._feats_for(mails, stats, "ja")
    tr_ng, _, full_ng = M.ngram_features(mails, [], groups)
    tr_mail, _, mail_full = M.mail_share_features(mails, [], groups, feats, tr_ng, {})
    model = M.fit_on(mails, feats, {"ng": tr_ng, "mail": tr_mail}, kind="lightgbm", seed=0, feature_set="ja",
                     ngram=full_ng, group_of=group_of)
    model.mail = mail_full
    assert "policy" in model.info and "policy_label" in model.info
    work = tmp_path / "model"
    model = M.attach_crf(model, mails, feats, work_dir=work, group_of=group_of)
    assert model.crf_weight in M.CRF_WEIGHTS and set(model.info["crf_weight_curve"]) == {str(w) for w in M.CRF_WEIGHTS}
    model.info["policy_mode"] = "label"
    model.save(work)
    assert {"mail_share.npz", "crf.crfsuite"} <= {p.name for p in work.iterdir()}
    assert not any(p.name.startswith(".crf_") for p in work.iterdir())     # 一時ファイルを残さない
    sums = tmp_path / "SHA256SUMS"
    sums.write_bytes((work / "SHA256SUMS").read_bytes())
    loaded = M.NoiseModel.load(work, sums)
    assert loaded.mail is not None and loaded.crf is not None
    m = mails[1]
    p = loaded.predict(feats[m.idx], [ln.text for ln in m.lines])
    assert p.shape == (len(m.lines), len(M.LABELS))
    assert abs(float(p.sum(axis=1).mean()) - 1.0) < 1e-6


def test_cross_calibrated_scores_each_mail_without_its_own_labels(monkeypatch):
    monkeypatch.setattr(M, "LGB_MAX_ROUNDS", 60)
    rng = random.Random(1)
    mails = [_mail(i, rng, notice=i % 3 == 0) for i in range(30)]
    group_of = lambda m: m.sender  # noqa: E731
    stats = M.LineStats.build((m.text, m.sender) for m in mails)
    feats = M._feats_for(mails, stats, "ja")
    tr_ng, _, full_ng = M.ngram_features(mails, [], [group_of(m) for m in mails])
    model = M.fit_on(mails, feats, {"ng": tr_ng}, kind="lightgbm", seed=0, feature_set="ja", ngram=full_ng,
                     group_of=group_of)
    probas = {m.idx: model.booster_proba(feats[m.idx], {"ng": tr_ng[m.idx]}) for m in mails}
    models = {m.idx: model for m in mails}
    calibration = [_mail(i, rng, notice=i % 3 == 0) for i in range(30, 40)]
    for m in calibration:
        m.split, m.sender = "calibration", f"cal-{m.idx}@example.invalid"
        m.text += f"\nCalibration case {m.idx}"
        m.lines = M.split_lines(m.text)
        m.labels.append("body")
        m.units, _ = M.segment_mail(m.lines, own_header_at_top=True)
        feats[m.idx] = M.line_features(m.lines, stats, m.sender, feature_set="ja", units=m.units)
        probas[m.idx] = model.predict(feats[m.idx], [line.text for line in m.lines])
        models[m.idx] = model
    pols = M.cross_calibrated(mails, probas, feats, models, calibration=calibration, n_calib=10, smooth=0.0, seed=0)
    assert set(pols) == {m.idx for m in mails}
    assert all(0.5 <= p.remove_at <= 1.0 or p.remove_at == 1.01 for p in pols.values())
    r = M.score_mails(mails, probas, feats, models, threshold=pols, smooth=0.0, sentence_split=False)
    assert r["通"] == 30
