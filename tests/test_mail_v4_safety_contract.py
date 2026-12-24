"""Synthetic contracts for the offline v4 classifier and its product boundary."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from rag_core import mail_ingest as mail
from rag_core import noise_adapt as adapt
from rag_core import noise_decision as nd
from rag_core.mail_access import is_private_mail_record


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.001, 1.02])
def test_policy_rejects_invalid_threshold_at_every_level(value):
    for kw in ({"flag_at": value}, {"remove_at": value}, {"remove_at_by_label": {"signature": value}}):
        with pytest.raises(ValueError):
            nd.DecisionPolicy(**kw)


def test_disabled_threshold_is_absorbing_and_persistent():
    for scores, truth in (([1], [False]), ([], []), ([1], [True])):
        assert nd.threshold_for_budget(scores, truth, 1, 0) == nd.NO_REMOVE
        assert adapt.calibrate_scores(scores, ["signature"] * len(scores), truth, 1,
                                      budget=0, flag_budget=0).remove_at == nd.NO_REMOVE
    for body in ([], [1]):
        assert nd.conformal_body_threshold(body, 0) == nd.NO_REMOVE
    policy = nd.DecisionPolicy(nd.NO_REMOVE, 0.6, {"signature": 0.6})
    assert nd.decide(1, "signature", nd.DecisionPolicy.from_dict(policy.to_dict())) == nd.FLAG
    assert nd.decide(1, "unknown", nd.DecisionPolicy()) != nd.REMOVE


def test_ties_and_global_label_budget():
    scores = [0.96, 0.96, 0.96, 0.96, 0.8, 0.75]
    truth = [True, False, True, False, False, True]
    labels = ["signature", "signature", "greeting", "greeting", "greeting", "signature"]
    for order in ((0, 1, 2, 3, 4, 5), (3, 2, 1, 0, 5, 4)):
        s, y, labs = ([v[i] for i in order] for v in (scores, truth, labels))
        assert nd.recall_at_budget(s, y, 100, (1,)) == {"R@1": 0}
        default, overrides = nd.allocate_label_thresholds(s, labs, y, 100, 1, min_support=1)
        policy = nd.DecisionPolicy(default, 0.6, overrides)
        assert sum(nd.decide(v, lab, policy) == nd.REMOVE and not t for v, lab, t in zip(s, labs, y)) <= 1
        assert policy.threshold("password") == nd.NO_REMOVE


@pytest.mark.parametrize("text", [
    "未承認です。送付は禁止します。", "ありがとうございます。承認を取り消します。",
    "訂正：金額は10,000円です。", "保留：金曜までに回答してください。", "条件：AB-104 の場合のみ。",
    "緊急連絡先：03-1234-5678", "よろしくお願いいたします。送付しないでください。",
])
def test_mixed_lines_survive_rules_and_partial_deletion(text):
    lines = mail.split_lines(text)
    p = np.eye(8)[[1]]
    for profile in mail.PROFILES.values():
        result, = mail.decide_lines(lines, p, [1], structural={0}, profile=profile, offline=True,
                                    sentence_split=True)
        assert result.keep and result.kept_text == lines[0].body and not result.removed_text


@pytest.mark.parametrize("profile,offline,policy", [
    ("evidence", True, nd.DecisionPolicy(0.6)), ("training", False, nd.DecisionPolicy(0.6)),
    ("training", True, nd.DecisionPolicy(nd.NO_REMOVE, 0.5)),
])
def test_flag_preserves_text(profile, offline, policy):
    lines = mail.split_lines("株式会社サンプル 営業部")
    row, = mail.decide_lines(lines, np.eye(8)[[1]], [True], profile=mail.PROFILES[profile],
                             threshold=policy, offline=offline, sentence_split=True)
    assert row.keep and row.flag and row.kept_text == lines[0].body and row.removed_text == ""


@pytest.mark.parametrize("prediction", [np.ones((1, 9)), np.full((1, 8), np.nan), np.zeros((1, 8))])
def test_failed_model_keeps_original(prediction):
    model = SimpleNamespace(feature_set="v4", emb=None, warm=lambda texts: None,
                            predict=lambda *a, **k: prediction)
    raw = mail.RawMail("one", "synthetic", mail.Meta(), "よろしくお願いいたします。AB-01 は未承認。", "eml")
    result = mail.process([raw], model=model, profile=mail.PROFILES["training"], threshold=0.5,
                          offline=True, smooth=0, sentence_split=True, match_threshold=0.8)
    assert result.failures and not result.removed
    assert raw.body == result.messages[0].text


def test_morphology_is_never_invoked(monkeypatch):
    import sudachipy

    monkeypatch.setattr(sudachipy, "Dictionary", lambda **kw: pytest.fail("Dictionary constructed"))
    lines = mail.split_lines("未承認です。")
    for fs in ("ja", "v4"):
        feats = mail.line_features(lines, mail.LineStats(), "", feature_set=fs)
        morph = [i for i, name in enumerate(feats.names) if name.startswith("morph.")]
        assert morph and (feats.x[:, morph] == -1).all()


def write_gold(folder, rows, labels):
    pd.DataFrame(rows).to_parquet(folder / "gold_sample.parquet")
    (folder / "gold_labels.json").write_text(json.dumps(labels))


@pytest.mark.parametrize("split,labels,n_lines", [
    (None, [], 1), ("unknown", [], 1), ("train", [], 2), ("train", [[-1, 0, "body"]], 1),
    ("train", [[0, 1, "sig"]], 1), ("train", [[0, 0, "sig"], [0, 0, "body"]], 1),
])
def test_invalid_gold_fails_closed(tmp_path, split, labels, n_lines):
    write_gold(tmp_path, [dict(original_text="one", split=split, n_lines=n_lines)], {"0": labels})
    with pytest.raises(ValueError):
        mail.load_gold(tmp_path)


@pytest.mark.parametrize("dev_only", [False, True])
def test_train_only_reaches_first_fit(tmp_path, monkeypatch, dev_only):
    parts = ("train", "dev", "calibration", "test")
    write_gold(tmp_path, [dict(original_text=p, split=p) for p in parts], {str(i): [] for i in range(4)})
    class ReachedFit(Exception):
        pass

    def inspect(train, target, groups):
        assert [m.split for m in train] == ["train"] and target == []
        raise ReachedFit

    monkeypatch.setattr(mail, "ngram_features", inspect)
    with pytest.raises(ReachedFit):
        mail.cmd_train(argparse.Namespace(out=tmp_path / "out", overwrite=False, seq=False, crf=False,
                                          gold_dir=tmp_path, group="mail", dev_only=dev_only))


@pytest.mark.parametrize("overlap", ["text", "sender"])
def test_calibration_rejects_training_overlap(tmp_path, monkeypatch, overlap):
    text = "ＡＢ  ０１" if overlap == "text" else "new"
    sender = "PERSON@example.invalid" if overlap == "sender" else "other"
    write_gold(tmp_path, [dict(original_text=text, sender_email=sender, split="calibration")], {"0": []})
    trained = SimpleNamespace(text="ab 01", sender="person@example.invalid", sender_aliases=())
    model = SimpleNamespace(info={"training_provenance": mail.provenance([trained])})
    monkeypatch.setattr(mail.NoiseModel, "load", lambda *a: model)
    with pytest.raises(ValueError, match="overlaps"):
        mail.cmd_calibrate(SimpleNamespace(out=tmp_path / "out", overwrite=False, model=tmp_path,
                                           model_sums=tmp_path, profile="training", gold_dir=tmp_path))


def test_parser_acl_and_ci_lock():
    assert is_private_mail_record({"parser": "mail-ingest-v2"})
    assert is_private_mail_record({"parser": mail.VERSION})
    root = Path(__file__).resolve().parents[1]
    lock = root / "requirements-mail-eval.lock.txt"
    assert len(lock.read_text().splitlines()) == 23
    assert hashlib.sha256(lock.read_bytes()).hexdigest() == "60530345b432990242d24ffb2481fb574e4007896bbc539246ad4cabccb57258"


@pytest.fixture(scope="module")
def saved_model(tmp_path_factory):
    folder = tmp_path_factory.mktemp("synthetic-v4")
    rows = [dict(original_text=f"Report {i}\nSample signature {i % 3}", sender_name=f"person-{i}",
                 split="train") for i in range(12)]
    write_gold(folder, rows, {str(i): [[1, 1, "signature"]] for i in range(len(rows))})
    out = folder / "model"
    mail.main(["train", "--gold-dir", str(folder), "--out", str(out), "--rounds", "3", "--no-crf",
               "--jobs", "1"])
    sums = folder / "external.sums"
    sums.write_bytes((out / "SHA256SUMS").read_bytes())
    return out, sums


def test_model_roundtrip(saved_model):
    folder, sums = saved_model
    model = mail.NoiseModel.load(folder, sums)
    assert model.kind == "hgb" and model.booster.n_iter_ == 3
    assert model.feature_set == "v4"
    lines = mail.split_lines("Synthetic report\nRegards")
    feats = mail.line_features(lines, mail.LineStats(), "", feature_set=model.feature_set)
    p = model.predict(feats, [line.text for line in lines])
    assert p.shape == (2, 8) and np.allclose(p.sum(1), 1)
    for row in sums.read_text().splitlines():
        digest, name = row.split()
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("mutation", ["legacy", "runtime", "classes", "v2", "unknown", "sudachi", "missing", "order", "duplicate", "extra",
                                      "parts", "hash", "trans", "seq_type"])
def test_invalid_model_rejected_before_deserialization(saved_model, tmp_path, monkeypatch, mutation):
    import shutil
    import joblib

    original, _ = saved_model
    folder = tmp_path / "model"
    shutil.copytree(original, folder)
    meta_file = folder / "meta.json"
    data = json.loads(meta_file.read_text())
    names = data["feature_names"]
    if mutation == "legacy":
        data["kind"] = "lightgbm"
    elif mutation == "runtime":
        data["runtime"]["scikit-learn"] = "unknown"
    elif mutation == "classes":
        data["class_indices"] = [0, 0]
    elif mutation in {"v2", "unknown"}:
        data["version"] = "mail-ingest-" + mutation
    elif mutation == "sudachi":
        data["sudachi"] = True
    elif mutation == "missing":
        names.pop()
    elif mutation == "order":
        names[0], names[1] = names[1], names[0]
    elif mutation == "duplicate":
        names[1] = names[0]
    elif mutation == "extra":
        names[0] = "unknown.column"
    elif mutation == "trans":
        data["trans"][0] = [0] * len(mail.LABELS)
    elif mutation == "seq_type":
        data["seq"] = 0
    elif mutation == "parts":
        data["seq"] = True
    meta_file.write_text(json.dumps(data))
    sums = tmp_path / "external"
    sums.write_text("".join(f"{hashlib.sha256((folder / n).read_bytes()).hexdigest()}  {n}\n" for n in data["files"]))
    if mutation == "hash":
        (folder / "ngram.joblib").write_bytes(b"invalid")
    monkeypatch.setattr(joblib, "load", lambda *a: pytest.fail("unverified model was deserialized"))
    with pytest.raises(SystemExit):
        mail.NoiseModel.load(folder, sums)


def test_evaluate_disallows_batch_and_calibration_on_scored_rows(tmp_path):
    for args in (["--stats", "batch"], ["--calib-mails", "2"]):
        with pytest.raises(ValueError, match="disabled"):
            mail.main(["evaluate", "--gold-dir", str(tmp_path), *args])


def test_evaluate_scores_only_train_oof_and_dev(tmp_path, monkeypatch):
    splits = ["train"] * 6 + ["dev", "calibration", "test"]
    write_gold(tmp_path, [dict(original_text=f"Memo {i}\nSignature {i % 2}", split=part)
                          for i, part in enumerate(splits)],
               {str(i): [[1, 1, "signature"]] for i in range(len(splits))})
    original = mail.fit_on
    scored = set()

    def check_fit(train, *a, **kw):
        assert {m.split for m in train} == {"train"}
        return original(train, *a, **kw)

    def check_scores(mails, *a, **kw):
        scored.update(m.split for m in mails)
        return original_score(mails, *a, **kw)

    original_score = mail.score_mails
    monkeypatch.setattr(mail, "fit_on", check_fit)
    monkeypatch.setattr(mail, "score_mails", check_scores)
    mail.main(["evaluate", "--gold-dir", str(tmp_path), "--models", "hgb", "--folds", "2",
               "--seeds", "1", "--rounds", "2", "--jobs", "1", "--group", "mail"])
    assert scored == {"train", "dev"}


def test_disabled_rule_cannot_bypass_protection():
    row = mail.split_lines("よろしくお願いいたします。")
    for probability, threshold in ((np.eye(8)[[0]], 0.5), (np.eye(8)[[1]], nd.NO_REMOVE)):
        result, = mail.decide_lines(row, probability, [True], profile=mail.PROFILES["training"],
                                    threshold=threshold, sentence_split=True, offline=True)
        assert result.keep and not result.removed_text


def test_reject_incomplete_and_old_policy(tmp_path, saved_model):
    folder, sums = saved_model
    model = mail.NoiseModel.load(folder, sums)
    path = tmp_path / "policy.json"
    for version, error in (("mail-noise-policy-v1", SystemExit), (mail.POLICY_VERSION, ValueError)):
        path.write_text(json.dumps(dict(version=version, policy={}, model_meta_sha256=model.meta_digest)))
        with pytest.raises(error):
            mail.load_policy_file(path, model)

def test_segmentation_failure_preserves_text(monkeypatch):
    def fail_segment(*args, **kwargs):
        raise ValueError("synthetic segment failure")

    monkeypatch.setattr(mail, "segment_mail", fail_segment)
    raw = mail.RawMail("one", "synthetic", mail.Meta(), "よろしくお願いいたします。", "eml")
    model = SimpleNamespace(feature_set="v4", emb=None, warm=lambda *_: pytest.fail("classified failed segment"))
    result = mail.process([raw], model=model, profile=mail.PROFILES["training"], threshold=0.5,
                          offline=True, smooth=0, sentence_split=True, match_threshold=0.8)
    assert result.failures and not result.removed
    assert result.messages[0].text == raw.body


@pytest.fixture
def segment_error(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("synthetic segment failure")

    monkeypatch.setattr(mail, "segment_mail", fail)


@pytest.mark.parametrize("with_model", [False, True], ids=["no-model", "model"])
@pytest.mark.parametrize("body", [
    "> 未承認です。\n\n承認しました。",
    "\n  >> 訂正・取消  \n＞ 送付禁止\n> ＞ 条件付き\n\n\n  期限は金曜  \n\n",
    "", "  \n\t  ", "引用\r\n> 期限\r_x000D_承\u200b認_x0009_済",
], ids=["quote", "nested-spaces", "empty", "only-spaces", "normalized"])
def test_segment_failure_display_text(segment_error, monkeypatch, body, with_model):
    monkeypatch.setattr(mail, "_run_features", lambda *a: pytest.fail("failed mail reached feature extraction"))
    model = SimpleNamespace(emb=None) if with_model else None
    raw = mail.RawMail("one", "synthetic", mail.Meta(), body, "eml")
    result = mail.process([raw], model=model, profile=mail.PROFILES["training"], threshold=0.5,
                          offline=True, smooth=0, sentence_split=True, match_threshold=0.8)
    message, = result.messages
    segment, = result.segments
    row, = mail.conversation_rows(result.messages)
    assert raw.body == body
    assert message.text == mail.display_text(body)
    assert segment["kind"] == "new" and segment["key"] == row["key"] == message.key == raw.key
    assert segment["text"] == row["text"] == message.text
    assert message.status == "segment_failed" and not message.restored
    assert message.n_lines == len(mail.split_lines(body))
    assert message.n_removed == message.n_flagged == 0 and result.removed == []
    assert result.failures == [{"key": raw.key, "source": raw.source, "stage": "segment",
                                "error": "ValueError", "message": "synthetic segment failure"}]


def test_segment_failure_mixed_batch(monkeypatch):
    segment = mail.segment_mail

    def selective(lines, **kwargs):
        if lines[0].depth:
            raise ValueError("synthetic segment failure")
        return segment(lines, **kwargs)

    monkeypatch.setattr(mail, "segment_mail", selective)
    bad = mail.RawMail("bad", "synthetic", mail.Meta(), "> 未承認\n\n取消", "eml")
    good = mail.RawMail("good", "synthetic", mail.Meta(), "  通常の本文  ", "eml")
    result = mail.process([bad, good], model=None, profile=mail.PROFILES["evidence"], threshold=0.9,
                          smooth=0, sentence_split=False, match_threshold=0.8)
    assert {m.key: (m.status, m.text) for m in result.messages} == {
        "bad": ("segment_failed", bad.body), "good": ("ok", "通常の本文")}


def test_segment_failure_export_boundaries(segment_error, tmp_path):
    import csv
    from rag_core.mail_to_canonical import convert_mail_inputs

    body = "=1+1\n\n> 未承認"
    source = tmp_path / "synthetic.eml"
    source.write_text("From: a@example.invalid\nTo: b@example.invalid\n"
                      "Subject: Synthetic\nContent-Type: text/plain; charset=utf-8\n\n" + body)
    with pytest.raises(ValueError, match="mail_processing_failure"):
        convert_mail_inputs([source], tenant_id="synthetic", isolate=False)
    raw = mail.RawMail("one", "synthetic", mail.Meta(), body, "eml")
    result = mail.process([raw], model=None, profile=mail.PROFILES["evidence"], threshold=0.9,
                          smooth=0, sentence_split=False, match_threshold=0.8)
    output = tmp_path / "segments.csv"
    mail._write_csv(output, result.segments, ["text"])
    with output.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream)) == [{"text": "'" + body}]


def test_embedding_warm_failure_preserves_text():
    warmed = []

    def warm(texts):
        warmed.extend(texts)
        raise RuntimeError("synthetic embedding failure")

    model = SimpleNamespace(feature_set="v4", emb=None, warm=warm,
                            predict=lambda *a, **kw: pytest.fail("predict called after warm failure"))
    raw = mail.RawMail("one", "synthetic", mail.Meta(), "AB-01 は未承認。", "eml")
    result = mail.process([raw], model=model, profile=mail.PROFILES["training"], threshold=0.5,
                          offline=True, smooth=0, sentence_split=True, match_threshold=0.8)
    message, = result.messages
    assert warmed == [raw.body]
    assert message.text == raw.body and message.status == "noise_failed"
    assert message.n_removed == message.n_flagged == 0 and result.removed == []
    assert any(row["stage"] == "embed" and row["error"] == "RuntimeError" for row in result.failures)
