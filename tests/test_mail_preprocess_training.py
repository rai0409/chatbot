import copy
import math
from pathlib import Path

import pytest
from eval.mail_preprocess import backends, comparison, dataset, frequency, metrics, nested_oof, splits, training
from eval.mail_preprocess.contracts import ContractError, read_json

FIXTURE = Path(__file__).parent / 'fixtures/mail_preprocess/stage3.json'


def test_sparse_numeric_and_component_frequency():
    records = [{'mail_id': 'a', 'text': 'same', 'subject': '', 'sender_group_id': 's'}, {'mail_id': 'b', 'text': 'same', 'subject': '', 'sender_group_id': 's'}, {'mail_id': 'c', 'text': 'same', 'subject': '', 'sender_group_id': None}]
    model = frequency.fit(records, {'min_df': 1, 'max_features': 50})
    rows, labels = training.rows_for([{**r, 'spans': [{'start': 0, 'end': 4, 'structure': 'CONTENT', 'retention': 'KEEP'}]} for r in records], model)
    mat, offsets = training.sparse_matrix(rows, model['schema'])
    assert offsets['raw_1_3'] == 0 and offsets['raw_3_5'] == len(model['schema']['vocabulary']['raw_1_3'])
    assert mat.shape[0] == len(labels) == 3
    frequencies = training.exclude_component_frequency(records, {'a': 'x', 'b': 'x', 'c': 'y'})
    assert frequencies['a'][0] == {'document': 1, 'unit': 1, 'sender_document': None}
    assert frequencies['c'][0]['document'] == 2
    values, names = training.numeric(rows, model['schema'])
    assert values[2][names.index('frequency_sender_missing')] == 1
    assert values[0][names.index('frequency_sender_missing')] == 0


def test_nested_plan_and_evaluation_contract():
    data = dataset.load(FIXTURE); m = splits.make(data, 42)
    for outer in m['oof']:
        p = nested_oof.plan(m, outer['train_mail_ids'])
        assert sorted(x for f in p for x in f['validation_mail_ids']) == outer['train_mail_ids']
        for f in p:
            assert not set(f['train_mail_ids']) & set(f['validation_mail_ids'])
            assert not set(f['train_mail_ids']) & set(outer['validation_mail_ids'])
            for group in m['components'].values(): assert not (set(group) & set(f['train_mail_ids']) and set(group) & set(f['validation_mail_ids']))
    assert [comparison.action(x) for x in (0, .1, .10001, .89999, .9, 1)] == ['KEEP', 'KEEP', 'REVIEW', 'REVIEW', 'EXCLUDE', 'EXCLUDE']
    for x in (float('nan'), -1, 2):
        with pytest.raises(ContractError): comparison.action(x)
    with pytest.raises(ContractError): backends.available('unknown')
    assert comparison._probability_metrics([{'retention_target': 'KEEP'}, {'retention_target': 'EXCLUDE'}], [[.8,.2], [.3,.7]])['brier'] == pytest.approx(.065)
    bad = {'dataset_sha256': m['dataset_sha256'], 'manifest_sha256': m['manifest_sha256'], 'records': []}
    with pytest.raises(ContractError): metrics.evaluate_oof(data, m, bad)


def test_real_lr_hgb_comparison(tmp_path):
    data = dataset.load(FIXTURE); manifest = splits.make(data, 42)
    out = tmp_path / 'compare'; comparison.run(data, manifest, out, 42, ['hgb'])
    report = read_json(out / 'comparison-report.json'); plan = read_json(out / 'nested-plan.json')
    assert {'char_lr', 'hgb_numeric', 'hgb_stacked', 'KEEP_ALL', 'CONSERVATIVE_SEPARATOR'} <= set(report['models'])
    assert len(plan) == 4
    for name in ('char_lr', 'hgb_numeric', 'hgb_stacked'):
        oof = read_json(out / (name+'-oof.json')); dev = read_json(out / (name+'-dev.json'))
        assert metrics.evaluate_oof(data, manifest, oof) == report['models'][name]['oof']
        assert metrics.evaluate(data, manifest, dev) == report['models'][name]['dev']
        for suffix in ('oof', 'dev'):
            for row in read_json(out / (name+'-'+suffix+'-probabilities.json')):
                assert math.isfinite(row['p_keep']) and row['p_keep'] + row['p_exclude'] == pytest.approx(1)
        bad = copy.deepcopy(oof); bad['records'].append(copy.deepcopy(bad['records'][0]))
        with pytest.raises(ContractError): metrics.evaluate_oof(data, manifest, bad)
    with pytest.raises(FileExistsError): comparison.run(data, manifest, out, 42, ['hgb'])


def test_outer_validation_exclusion_and_class_validation():
    data = dataset.load(FIXTURE); manifest = splits.make(data, 42)
    outer = manifest['oof'][0]
    fit_ids = outer['train_mail_ids']; val_ids = outer['validation_mail_ids']
    before = frequency.fit([r for r in data['records'] if r['mail_id'] in fit_ids])
    altered = copy.deepcopy(data)
    r = next(x for x in altered['records'] if x['mail_id'] == val_ids[0])
    r['text'] += '新語。'; r['spans'].append({'start': len(r['text'])-3, 'end': len(r['text']), 'structure': 'CONTENT', 'retention': 'KEEP', 'importance': 'NORMAL', 'speech_acts': [], 'quote_depth': 0})
    revised = splits.make(altered, 42)
    assert revised['partitions'] == manifest['partitions'] and revised['oof'] == manifest['oof']
    assert frequency.fit([r for r in altered['records'] if r['mail_id'] in fit_ids]) == before
    with pytest.raises(ContractError): comparison.predictions([{}], [], manifest)
    with pytest.raises(ContractError): comparison.predictions([{}], [[float('nan'), 1]], manifest)


def test_frequency_subtraction_matches_reference(monkeypatch):
    from eval.mail_preprocess import frequency
    records = [
        {'mail_id':'a','text':'同文\n同文\n  ','subject':'','sender_group_id':'s'},
        {'mail_id':'b','text':'同文\n別','subject':'','sender_group_id':'s'},
        {'mail_id':'c','text':'別\n','subject':'','sender_group_id':'t'},
        {'mail_id':'d','text':'','subject':'','sender_group_id':None},
    ]
    groups = {'a':'x','b':'x','c':'y','d':'z'}
    expected = {}
    for r in records:
        remaining = [v for v in records if groups[v['mail_id']] != groups[r['mail_id']]]
        reference = frequency.fit(remaining)
        expected[r['mail_id']] = [row['frequency'] for row in frequency.transform(r, reference)]
    def forbidden(*args, **kwargs): raise AssertionError('frequency.fit must not run')
    monkeypatch.setattr(frequency, 'fit', forbidden)
    assert training.exclude_component_frequency(records, groups) == expected


def test_lookup_reused_and_scoped(monkeypatch):
    from eval.mail_preprocess import frequency
    record={'mail_id':'a','text':'同文','subject':'','sender_group_id':None,'spans':[{'start':0,'end':2,'structure':'CONTENT','retention':'KEEP'}]}
    model = frequency.fit([record], {'min_df':1,'max_features':20})
    other = frequency.fit([record], {'min_df':1,'max_features':20})
    lookup = frequency.prepare_lookup(model)
    assert frequency.prepare_lookup(model) is lookup
    assert frequency.prepare_lookup(other) is not lookup
    assert frequency.transform(record, model, lookup) == frequency.transform(record, model)
    with pytest.raises(ContractError): frequency.transform(record, other, lookup)
    original = frequency.prepare_lookup
    calls=[]
    def counted(m): calls.append(1); return original(m)
    monkeypatch.setattr(frequency, 'prepare_lookup', counted)
    training.rows_for([record,record], model)
    assert len(calls)==1


def test_frequency_subtraction_randomized_reference():
    import random
    from eval.mail_preprocess import frequency
    rng=random.Random(42)
    values=['','  ','共通','金額','同文\r\n','承認。','  共通  ']
    for trial in range(12):
        records=[];groups={}
        for i in range(12):
            mid=f'{trial}-{i}'
            records.append({'mail_id':mid,'text':''.join(rng.choices(values,k=rng.randrange(4))),'subject':'','sender_group_id':rng.choice([None,'s1','s2'])})
            groups[mid]=f'c{i//3}'
        actual=training.exclude_component_frequency(records,groups)
        for r in records:
            ref=frequency.fit([v for v in records if groups[v['mail_id']]!=groups[r['mail_id']]])
            assert actual[r['mail_id']]==[row['frequency'] for row in frequency.transform(r,ref)]
