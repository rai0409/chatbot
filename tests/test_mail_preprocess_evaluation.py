import copy
import json
import subprocess
import sys

import pytest

from eval.mail_preprocess import baselines, dataset, metrics, splits
from eval.mail_preprocess.contracts import ContractError


def sample():
    labels = ['CONTENT', 'HEADER', 'SIGNATURE', 'LEGAL_FOOTER', 'SOCIAL', 'SEPARATOR', 'OTHER']
    texts = ['承認します', 'いいえ', '申し訳ありません', '依頼します', '取り消します', '日時：１２月５日', '金額：100円', 'こんにちは、契約を承認します', 'Ａ\r\n\r\ne\u0301', ' --- \r\n本文']
    records = []
    for i, text in enumerate(texts):
        records.append({'mail_id': f'm{i}', 'corpus_id': 'synthetic', 'sender_group_id': None, 'thread_group_id': None, 'duplicate_group_id': None, 'subject': '', 'text': text, 'spans': [{'start': 0, 'end': len(text), 'structure': labels[i % 7], 'retention': 'KEEP', 'importance': 'CRITICAL' if i == 7 else 'NORMAL', 'speech_acts': None if i == 0 else [], 'quote_depth': 0}]})
    return {'schema_version': 1, 'dataset_id': 'synthetic', 'dataset_kind': 'synthetic', 'annotation_policy_version': '1', 'records': records}


def test_contract_and_bad_spans():
    d = sample()
    assert dataset.validate(d)['record_count'] == 10
    for field, value in [('start', 1), ('end', 100), ('end', True), ('retention', 'bad'), ('quote_depth', True)]:
        bad = copy.deepcopy(d)
        bad['records'][0]['spans'][0][field] = value
        with pytest.raises(ContractError): dataset.validate(bad)
    bad = copy.deepcopy(d)
    bad['records'][0]['spans'][0].update(importance='CRITICAL', retention='EXCLUDE')
    with pytest.raises(ContractError): dataset.validate(bad)
    bad = copy.deepcopy(d)
    bad['records'][1]['mail_id'] = bad['records'][0]['mail_id']
    with pytest.raises(ContractError): dataset.validate(bad)


def test_groups_determinism_oof():
    d = sample()
    d['records'][0]['sender_group_id'] = d['records'][1]['sender_group_id'] = 's'
    d['records'][1]['thread_group_id'] = d['records'][2]['thread_group_id'] = 't'
    d['records'][3]['duplicate_group_id'] = d['records'][4]['duplicate_group_id'] = 'd'
    m = splits.make(d, 42)
    assert any(set(ids) == {'m0', 'm1', 'm2'} for ids in m['components'].values())
    assert any(set(ids) == {'m3', 'm4'} for ids in m['components'].values())
    reversed_d = copy.deepcopy(d)
    reversed_d['records'].reverse()
    m2 = splits.make(reversed_d, 42)
    assert m['partitions'] == m2['partitions']
    seen = []
    for fold in m['oof']:
        seen += fold['validation_mail_ids']
        for ids in m['components'].values():
            assert not (set(ids) & set(fold['validation_mail_ids']) and set(ids) & set(fold['train_mail_ids']))
    assert sorted(seen) == m['partitions']['train']['mail_ids']
    with pytest.raises(ContractError): splits.make({'records': d['records'][:3]}, 1)


def test_metrics_boundaries_unknown_and_zero():
    d = sample()
    m = splits.make(d, 2)
    mid = m['partitions']['dev']['mail_ids'][0]
    record = next(r for r in d['records'] if r['mail_id'] == mid)
    record['text'] = 'ab cdEF'
    record['spans'] = [dict(start=0, end=3, structure='SOCIAL', retention='KEEP', importance='CRITICAL', speech_acts=[], quote_depth=0), dict(start=3, end=5, structure='CONTENT', retention='EXCLUDE', importance='NORMAL', speech_acts=[], quote_depth=0), dict(start=5, end=7, structure='OTHER', retention='UNKNOWN', importance='UNKNOWN', speech_acts=None, quote_depth=None)]
    m = splits.make(d, 2)
    # Use whichever records are in dev after changing the dataset.
    pred = baselines.predict(d, m, 'KEEP_ALL')
    if mid in m['partitions']['dev']['mail_ids']:
        p = next(p for p in pred['records'] if p['mail_id'] == mid)
        p['spans'] = [dict(start=0, end=1, action='KEEP'), dict(start=1, end=4, action='EXCLUDE'), dict(start=4, end=6, action='REVIEW'), dict(start=6, end=7, action='EXCLUDE')]
        c = metrics.evaluate(d, m, pred)['by_mail'][mid]
        assert (c['gold_keep'], c['gold_exclude'], c['gold_unknown']) == (2, 2, 2)
        assert (c['body_excluded'], c['critical_excluded'], c['correct_excluded'], c['unknown_excluded']) == (1, 1, 1, 1)
        assert c['body_retention_rate'] == c['noise_exclusion_precision'] == c['noise_exclusion_recall'] == c['searchable_body_rate'] == 0.5
    p = baselines.predict(d, m, 'KEEP_ALL')
    assert metrics.evaluate(d, m, p)['overall']['noise_exclusion_precision'] is None
    p['records'].append(copy.deepcopy(p['records'][0]))
    with pytest.raises(ContractError): metrics.evaluate(d, m, p)


def test_cli(tmp_path):
    d = tmp_path / 'data.json'
    d.write_text(json.dumps(sample(), ensure_ascii=False), encoding='utf-8')
    def run(*args):
        return subprocess.run([sys.executable, '-m', 'eval.mail_preprocess', *map(str, args)], capture_output=True, text=True)
    assert run('validate', '--dataset', d).returncode == 0
    m = tmp_path / 'splits.json'
    assert run('split', '--dataset', d, '--seed', 4, '--out', m).returncode == 0
    out = tmp_path / 'baseline'
    assert run('baseline', '--dataset', d, '--splits', m, '--out', out).returncode == 0
    result = tmp_path / 'score.json'
    assert run('score', '--dataset', d, '--splits', m, '--predictions', out / 'keep_all-predictions.json', '--out', result).returncode == 0
    assert json.loads(result.read_text())['partition'] == 'dev'
    assert run('split', '--dataset', d, '--seed', 4, '--out', m).returncode != 0
    d.write_text('{"records": [], "records": []}')
    assert run('validate', '--dataset', d).returncode != 0


def test_prediction_rejections_and_separator():
    d = sample()
    m = splits.make(d, 6)
    p = baselines.predict(d, m, 'KEEP_ALL')
    for mutate in ('missing', 'outside', 'fingerprint', 'overlap'):
        bad = copy.deepcopy(p)
        if mutate == 'missing': bad['records'].pop()
        if mutate == 'outside': bad['records'][0]['mail_id'] = 'outside'
        if mutate == 'fingerprint': bad['manifest_sha256'] = 'bad'
        if mutate == 'overlap': bad['records'][0]['spans'][0]['start'] = 1
        with pytest.raises(ContractError): metrics.evaluate(d, m, bad)
    r = d['records'][-1]
    fake = {'partitions': {'dev': {'mail_ids': [r['mail_id']]}}, 'dataset_sha256': 'd', 'manifest_sha256': 'm'}
    spans = baselines.predict(d, fake, 'CONSERVATIVE_SEPARATOR')['records'][0]['spans']
    assert [(r['text'][s['start']:s['end']], s['action']) for s in spans] == [(' ', 'KEEP'), ('---', 'EXCLUDE'), (' \r\n', 'KEEP'), ('本文', 'KEEP')]


def test_duplicate_text_and_invalid_manifest():
    d = sample()
    d['records'][1]['text'] = '　' + d['records'][0]['text'] + '  '
    d['records'][1]['spans'][0]['end'] = len(d['records'][1]['text'])
    m = splits.make(d, 0)
    assert any({'m0', 'm1'} <= set(ids) for ids in m['components'].values())
    bad = copy.deepcopy(m)
    bad['partitions']['dev']['mail_ids'] = []
    with pytest.raises(ContractError): splits.verify(d, bad)
