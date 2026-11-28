import copy
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest
from eval.mail_preprocess import dataset, feature_runner, features, frequency, splits, units
from eval.mail_preprocess.contracts import ContractError, read_json, fingerprint

FIXTURE = Path(__file__).parent / 'fixtures/mail_preprocess/stage2.json'


def test_offsets_and_targets():
    text = '挨拶。\r\ne\u0301！  \n最後'
    us = units.make_units('x', text)
    assert ''.join(text[u['start']:u['end']] for u in us) == text
    assert [(u['start'], u['end']) for u in us] == [(0, 3), (3, 5), (5, 8), (8, 11), (11, 13)]
    assert units.make_units('x', '') == []
    record = {'text': 'あい。', 'spans': [{'start': 0, 'end': 1, 'retention': 'KEEP', 'structure': 'SOCIAL'}, {'start': 1, 'end': 3, 'retention': 'EXCLUDE', 'structure': 'CONTENT'}]}
    result = units.targets(record, units.make_units('x', record['text']))[0]
    assert result['retention_target'] == 'KEEP'
    assert result['retention_counts'] == {'KEEP': 1, 'EXCLUDE': 2}
    assert result['structure_counts'] == {'SOCIAL': 1, 'CONTENT': 2}
    record['spans'][0]['retention'] = 'UNKNOWN'
    assert units.targets(record, units.make_units('x', record['text']))[0]['retention_target'] == 'UNKNOWN'
    assert units.targets({'text': '  ', 'spans': [{'start': 0, 'end': 2, 'retention': 'KEEP', 'structure': 'CONTENT'}]}, units.make_units('x', '  '))[0]['retention_target'] is None


def test_japanese_and_number_features():
    r = {'mail_id': 'x', 'subject': '', 'text': '承知しました。対応不要です。条件なら１２月５日に変更をお願いします。'}
    rows = features.extract(r)
    assert rows[0]['dense']['japanese_approval'] == 1
    assert rows[1]['dense']['japanese_negation'] == 1
    assert rows[2]['dense']['japanese_condition'] == rows[2]['dense']['japanese_request'] == 1
    raw = features.normalize('金額１００円を取消しません')
    assert '100' in raw and 'ません' in raw
    assert '<AMOUNT>' in features.placeholder(raw) and 'ません' in features.placeholder(raw)
    assert '100' in features.ngrams(raw)['raw_1_3']
    assert '100' not in features.ngrams(raw)['placeholder_1_3']


def test_fit_statistics_and_sparse():
    records = [{'mail_id': 'a', 'text': 'ab\nab', 'subject': '', 'sender_group_id': 's'}, {'mail_id': 'b', 'text': 'ac', 'subject': '', 'sender_group_id': 's'}]
    model = frequency.fit(records, {'min_df': 1, 'max_features': 2})
    assert model['schema']['vocabulary']['raw_1_3'] == ['a', 'ab']
    assert model['statistics']['ngram_document_frequency']['raw_1_3'] == [2, 1]
    assert model['statistics']['idf']['raw_1_3'] == [1, math.log(3/2)+1]
    assert model['statistics']['document_frequency']['ab'] == 1
    assert model['statistics']['unit_frequency']['ab'] == 2
    assert model['statistics']['sender_document_frequency']['s']['ab'] == 1
    filtered = frequency.fit(records, {'min_df': 2, 'max_features': 100})
    assert filtered['schema']['vocabulary']['raw_1_3'] == ['a']
    unseen = {'mail_id': 'c', 'text': 'zz', 'subject': '', 'sender_group_id': None}
    before = fingerprint(model)
    row = frequency.transform(unseen, model)[0]
    assert row['sparse']['raw_1_3'] == [] and row['frequency']['sender_document'] is None
    assert fingerprint(model) == before
    with pytest.raises(ContractError): frequency.fit(records, {'min_df': 0, 'max_features': 5})


def test_context_mail_boundary():
    one = {'mail_id': 'a', 'text': '本文。', 'subject': ''}
    two = {'mail_id': 'b', 'text': '署名', 'subject': ''}
    a, b = features.extract(one)[0], features.extract(two)[0]
    assert a['dense']['context_1_exists'] == 0 and b['dense']['context_-1_exists'] == 0
    assert features.extract({'mail_id': 'c', 'subject': '', 'text': '> 引用\r\n次'})[0]['dense']['quote_depth'] == 1


def test_fold_isolation_and_labels(tmp_path):
    d = dataset.load(FIXTURE); m = splits.make(d, 42)
    feature_runner.generate(d, m, 'dev', tmp_path / 'dev')
    feature_runner.generate(d, m, 'oof', tmp_path / 'oof')
    original_train = m['partitions']['train']['mail_ids']
    for fold in m['oof']:
        report = read_json(tmp_path / 'oof' / f"fold-{fold['fold']}" / 'manifest.json')
        assert report['fit_mail_ids'] == fold['train_mail_ids'] and report['transform_mail_ids'] == fold['validation_mail_ids']
        assert not set(report['fit_mail_ids']) & set(m['partitions']['calibration']['mail_ids'] + m['partitions']['test']['mail_ids'])
        assert {s['retention'] for r in d['records'] if r['mail_id'] in report['fit_mail_ids'] for s in r['spans']} >= {'KEEP', 'EXCLUDE', 'UNKNOWN'}
    altered = copy.deepcopy(d)
    for r in altered['records']:
        for s in r['spans']:
            s['structure'] = 'OTHER'; s['speech_acts'] = None; s['quote_depth'] = None
            s['retention'] = 'UNKNOWN'; s['importance'] = 'UNKNOWN'
    m2 = splits.make(altered, 42)
    assert fingerprint(d) != fingerprint(altered) and m2['partitions'] == m['partitions']
    a = frequency.fit([r for r in d['records'] if r['mail_id'] in original_train]); b = frequency.fit([r for r in altered['records'] if r['mail_id'] in original_train])
    assert a == b
    assert [frequency.transform(r, a) for r in d['records']] == [frequency.transform(r, b) for r in altered['records']]
    for val_ids, fit_ids in [(m['partitions']['dev']['mail_ids'], original_train)] + [(f['validation_mail_ids'], f['train_mail_ids']) for f in m['oof']]:
        changed = copy.deepcopy(d); record = next(r for r in changed['records'] if r['mail_id'] == val_ids[0]); record['text'] += '独自語。'; record['spans'].append(dict(start=len(record['text'])-4, end=len(record['text']), structure='CONTENT', retention='KEEP', importance='NORMAL', speech_acts=[], quote_depth=0))
        new = splits.make(changed, 42)
        assert new['partitions'] == m['partitions'] and new['oof'] == m['oof']
        assert fingerprint(changed) != fingerprint(d)
        assert frequency.fit([r for r in d['records'] if r['mail_id'] in fit_ids]) == frequency.fit([r for r in changed['records'] if r['mail_id'] in fit_ids])
    bad = copy.deepcopy(m); bad['partitions']['dev']['mail_ids'] = []
    with pytest.raises(ContractError): feature_runner.generate(d, bad, 'dev', tmp_path / 'bad')


def test_cli_and_artifact(tmp_path):
    d = dataset.load(FIXTURE); m = splits.make(d, 42); manifest = tmp_path / 'splits.json'; manifest.write_text(json.dumps(m))
    def run(*args): return subprocess.run([sys.executable, '-m', 'eval.mail_preprocess', *map(str, args)], capture_output=True, text=True)
    for mode in ('dev', 'oof'):
        out = tmp_path / mode
        assert run('features', '--dataset', FIXTURE, '--splits', manifest, '--mode', mode, '--out', out).returncode == 0
        assert run('features', '--dataset', FIXTURE, '--splits', manifest, '--mode', mode, '--out', out).returncode != 0
        for part in (['dev'] if mode == 'dev' else ['fold-0', 'fold-1', 'fold-2']):
            schema = read_json(out / part / 'schema.json'); stats = read_json(out / part / 'statistics.json'); info = read_json(out / part / 'manifest.json')
            assert fingerprint(schema) == info['feature_schema_sha256'] and fingerprint(stats) == info['statistics_sha256']
            by_id = {r['mail_id']: r for r in d['records']}; rows = read_json(out / part / 'features.json')
            for mid in info['transform_mail_ids']:
                actual = [row['unit'] for row in rows if row['unit']['mail_id'] == mid]
                assert actual == units.make_units(mid, by_id[mid]['text'])
            assert len(read_json(out / part / 'targets.json')) == len(rows)
    assert run('features', '--dataset', FIXTURE, '--splits', manifest, '--mode', 'bad', '--out', tmp_path / 'bad').returncode != 0


def test_physical_lines_and_typed_phone():
    r = {'mail_id': 'x', 'subject': '', 'text': '> 引用です。続きです。\r\nabc\nxyz\r\n\r\n終'}
    rows = features.extract(r)
    assert [r['dense']['quote_depth'] for r in rows[:2]] == [1, 1]
    abc = next(x for x in rows if r['text'][x['unit']['start']:x['unit']['end']] == 'abc\n')
    xyz = next(x for x in rows if r['text'][x['unit']['start']:x['unit']['end']] == 'xyz\r\n')
    assert abc['dense']['line_length'] == xyz['dense']['line_length'] == 3
    blank = [x for x in rows if r['text'][x['unit']['start']:x['unit']['end']] == '\r\n']
    assert blank and all(x['dense']['line_length'] == 0 for x in blank)
    assert features.placeholder('03-1234-5678') == '<PHONE>'
    assert '<DATE>' in features.placeholder('2026/12/05')
    assert '<TIME>' in features.placeholder('12:30')
    assert '<AMOUNT>' in features.placeholder('100円')
    assert '<ID>' in features.placeholder('注文番号: A123')
    model = frequency.fit([{'mail_id': 'x', 'text': 'a', 'subject': '', 'sender_group_id': None}])
    assert model['schema']['version'] == 2
    model['schema']['version'] = 1
    with pytest.raises(ContractError): frequency.transform({'mail_id': 'x', 'text': 'a', 'subject': '', 'sender_group_id': None}, model)
