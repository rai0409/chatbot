"""Tabular contracts; fake estimators do not establish real model performance."""
import copy
import hashlib
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.mail_preprocess import comparison, dataset, features, frequency, metrics, splits, training, units
from eval.mail_preprocess import tabular_backends as backends, tabular_compare as compare, tabular_features as tf
from eval.mail_preprocess.contracts import read_json, fingerprint


@pytest.fixture
def case():
    data = dataset.load(Path(__file__).parent / 'fixtures/mail_preprocess/stage3_training.json')
    m = splits.make(data, 42)
    return data, m, {r['mail_id']: r for r in data['records']}, {mid: cid for cid, ids in m['components'].items() for mid in ids}


def test_all_folds_features(case):
    _, m, by, groups = case
    assert [len(tf.COLUMNS[k]) for k in ('legacy', 'improved', 'categorical')] == [58, 69, 70]
    for plan in m['oof'] + [{'train_mail_ids': m['partitions']['train']['mail_ids'], 'validation_mail_ids': m['partitions']['dev']['mail_ids']}]:
        tr = [by[x] for x in plan['train_mail_ids']]; va = [by[x] for x in plan['validation_mail_ids']]
        stats, sha = tf.fit(tr, groups)
        old = frequency.fit(tr); leaveout = training.exclude_component_frequency(tr, groups)
        refs = {cid: frequency.fit([r for r in tr if groups[r['mail_id']] != cid])['statistics'] for cid in {groups[r['mail_id']] for r in tr}}
        for rs, fit in ((tr, True), (va, False)):
            rows, targets = training.rows_for(rs, old)
            if fit:
                for row in rows:
                    u = row['unit']; row['frequency'] = leaveout[u['mail_id']][u['unit_index']]
            _, labels, matrix = tf.matrix(rs, stats, groups, 'legacy', fit)
            assert matrix == training.numeric(rows, old['schema'])[0]
            assert labels == targets
            _, _, improved = tf.matrix(rs, stats, groups, 'improved', fit)
            _, _, categorical = tf.matrix(rs, stats, groups, 'categorical', fit)
            for row, v, c in zip(rows, improved, categorical):
                u = row['unit']; mid = u['mail_id']; ref = refs[groups[mid]] if fit else old['statistics']
                norm = features.normalize(by[mid]['text'][u['start']:u['end']])
                d = ref['document_frequency'].get(norm, 0); n = ref['unit_frequency'].get(norm, 0)
                nm = ref['documents']; nu = sum(ref['unit_frequency'].values())
                assert v[54:60] == [math.log1p(d), math.log1p(n), d/nm if nm else 0, n/nu if nu else 0, int(not nm), int(not nu)]
                assert c[:-1] == v and c[-1] == row['categorical']['shape']
                assert all(math.isfinite(x) for x in v)
        assert sha == fingerprint(stats)


def test_label_independence_and_no_ngrams(case, monkeypatch):
    _, m, by, groups = case
    tr = [by[x] for x in m['oof'][0]['train_mail_ids']]
    stats, sha = tf.fit(tr, groups)
    changed = copy.deepcopy(tr)
    for r in changed:
        for s in r['spans']:
            s.update(retention='UNKNOWN', importance='UNKNOWN')
    assert tf.fit(changed, groups)[1] == sha
    assert tf.matrix(changed, stats, groups, 'improved', True)[2] == tf.matrix(tr, stats, groups, 'improved', True)[2]
    va = [by[x] for x in m['oof'][0]['validation_mail_ids']]
    altered = copy.deepcopy(va)
    altered[0]['text'] += ' please cancel'; altered[0]['spans'] = []
    original_train = tf.matrix(tr, stats, groups, 'improved', True)[2]
    tf.matrix(altered, stats, groups, 'improved')
    assert tf.fit(tr, groups)[1] == sha
    assert tf.matrix(tr, stats, groups, 'improved', True)[2] == original_train
    def forbid(*args, **kwargs):
        raise AssertionError('sparse vocabulary must not be built')
    monkeypatch.setattr(frequency, 'fit', forbid)
    monkeypatch.setattr(features, 'ngrams', forbid)
    tf.matrix(tr, tf.fit(tr, groups)[0], groups, 'legacy', True)


def test_english_and_empty_eligible_scope(case):
    _, _, by, groups = case
    record = copy.deepcopy(next(iter(by.values())))
    record.update(text='日本語 Please do not cancel unless approved instead.', spans=[])
    stats, _ = tf.fit([record], groups)
    _, _, matrix = tf.matrix([record], stats, groups, 'improved', True)
    row = dict(zip(tf.IMPROVED, matrix[0]))
    assert row['mail_count_zero'] == row['unit_count_zero'] == 1
    assert row['document_rate'] == row['unit_rate'] == 0
    for key in ('request', 'negation', 'cancellation', 'condition', 'approval', 'correction'):
        assert row['english_' + key] == 1
    assert row['ja_en_mixed'] == 1 and row['english_rejection'] == 0


class Fake:
    classes_ = [0, 1]

    def fit(self, x, y):
        assert set(y) == {0, 1}
        self.width = len(x[0]); self.count = len(y)
        return self

    def predict_proba(self, x):
        assert all(len(r) == self.width for r in x)
        return [[.95, .05] if i % 2 else [.03, .97] for i in range(len(x))]


@pytest.mark.parametrize('mid', list(backends.MODELS))
def test_complete_oof_dev(case, monkeypatch, tmp_path, mid):
    data, m, by, groups = case
    fitted = []
    def make(*args):
        obj = Fake(); fitted.append(obj)
        return obj, 'fake-contract-test', {}
    monkeypatch.setattr(backends, 'make', make)
    out = tmp_path / 'out'; report = compare.run(data, m, mid, out)
    assert report['overall_status'] == 'PASS'
    assert len(fitted) == 4
    plans = read_json(out / 'tabular-folds.json')
    assert [p['fold'] for p in plans] == [0, 1, 2, None]
    for plan, model in zip(plans, fitted):
        a = set(plan['fit_mail_ids']); b = set(plan['validation_mail_ids'])
        assert not ({groups[x] for x in a} & {groups[x] for x in b})
        assert not ((a | b) & set(m['partitions']['test']['mail_ids'] + m['partitions']['calibration']['mail_ids']))
        assert model.count == plan['supervised_rows']
        assert model.width == len(tf.COLUMNS[backends.MODELS[mid][1]])
        expected = sum(len(training.supervised(units.targets(by[x], units.make_units(x, by[x]['text'])))) for x in a)
        assert model.count == expected
    for part in ('oof', 'dev'):
        pred = read_json(out / (part + '.json')); probs = read_json(out / (part + '-probabilities.json'))
        assert (metrics.evaluate_oof if part == 'oof' else metrics.evaluate)(data, m, pred) == report[part]
        lookup = {(p['mail_id'], p['unit_index']): p for p in probs}
        assert len(lookup) == len(probs)
        count = 0
        for p in pred['records']:
            text = by[p['mail_id']]['text']; us = units.make_units(p['mail_id'], text)
            assert len(us) == len(p['spans'])
            for u, s in zip(us, p['spans']):
                pr = lookup[(p['mail_id'], u['unit_index'])]
                assert s['start'] == u['start'] and s['end'] == u['end']
                assert s['action'] == ('KEEP' if not text[s['start']:s['end']].strip() else comparison.action(pr['p_exclude']))
                count += 1
        assert count == len(probs)
        gold = sum(sum(not c.isspace() for c in by[p['mail_id']]['text'][s['start']:s['end']]) for p in pred['records'] for s in by[p['mail_id']]['spans'] if s['importance'] == 'CRITICAL')
        assert report[part + '_critical_retention_rate'] == (1 - report[part]['overall']['critical_excluded']/gold if gold else None)
    with pytest.raises(FileExistsError):
        compare.run(data, m, mid, out)


def test_failed_predict(case, monkeypatch, tmp_path):
    data, m, _, _ = case
    class Broken(Fake):
        def predict_proba(self, x):
            return [[.5, .5]]
    monkeypatch.setattr(backends, 'make', lambda *args: (Broken(), 'fake', {}))
    out = tmp_path / 'out'; report = compare.run(data, m, 'T10', out)
    assert report['overall_status'] == 'CONTRACT_ERROR'
    assert sorted(x.name for x in out.iterdir()) == ['tabular-comparison-report.json']


def test_missing_dependency(case, monkeypatch, tmp_path):
    data, m, _, _ = case
    def fail(*args):
        raise backends.BackendFailure('DEPENDENCY_UNAVAILABLE', 'import')
    monkeypatch.setattr(backends, 'make', fail)
    assert compare.run(data, m, 'T11', tmp_path / 'out')['overall_status'] == 'DEPENDENCY_UNAVAILABLE'


def test_checkpoint_and_tabicl_api(monkeypatch, tmp_path):
    p = tmp_path / 'checkpoint'; p.write_bytes(b'synthetic test only')
    with pytest.raises(backends.BackendFailure, match='CHECKPOINT_MISMATCH'):
        backends.verify_checkpoint(p)
    with pytest.raises(backends.BackendFailure, match='MODEL_UNAVAILABLE'):
        backends.verify_checkpoint(None)
    monkeypatch.setattr(backends, 'SHA256', hashlib.sha256(p.read_bytes()).hexdigest())
    monkeypatch.setattr(backends, 'SIZE', p.stat().st_size)
    monkeypatch.setattr(backends, 'version', lambda name: 'fake')
    monkeypatch.setitem(sys.modules, 'tabicl', SimpleNamespace(TabICLClassifier=lambda **kw: kw))
    obj, _, params = backends.make('T11', 42, p)
    assert obj['allow_auto_download'] is False and obj['model_path'] == p
    assert obj['checkpoint_version'] == backends.CHECKPOINT and obj['n_estimators'] == 8
    assert params['checkpoint']['actual_sha256'] == backends.SHA256


def test_native_catboost_parameters():
    pytest.importorskip('catboost')
    model, _, _ = backends.make('T07', 42)
    assert model.get_params()['cat_features'] == [69]
    assert model.get_params()['depth'] == 4
