import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from eval.mail_preprocess import baselines, dataset, metrics, splits
from eval.mail_preprocess.contracts import ContractError, canonical, fingerprint, read_json

FIXTURE = Path(__file__).parent / 'fixtures/mail_preprocess/synthetic.json'


def sample():
    return read_json(FIXTURE)


def test_contract_and_bad_spans():
    d = sample()
    assert dataset.validate(d)['record_count'] == 10
    assert {s['structure'] for r in d['records'] for s in r['spans']} == {'CONTENT', 'HEADER', 'SIGNATURE', 'LEGAL_FOOTER', 'SOCIAL', 'SEPARATOR', 'OTHER'}
    for field, value in [('start', 1), ('end', 10000), ('end', True), ('retention', 'bad'), ('quote_depth', True), ('quote_depth', -1), ('quote_depth', 1.0), ('speech_acts', ['BAD']), ('speech_acts', 'APPROVAL')]:
        bad = copy.deepcopy(d)
        bad['records'][0]['spans'][0][field] = value
        with pytest.raises(ContractError): dataset.validate(bad)
    for value in (None, [], ['APPROVAL', 'REQUEST']):
        good = copy.deepcopy(d)
        good['records'][0]['spans'][0]['speech_acts'] = value
        dataset.validate(good)
    for version in (True, 1.0):
        bad = copy.deepcopy(d); bad['schema_version'] = version
        with pytest.raises(ContractError): dataset.validate(bad)
    for offset in (-1, 1):
        bad = copy.deepcopy(d); bad['records'][0]['spans'][1]['start'] += offset
        with pytest.raises(ContractError): dataset.validate(bad)
    bad = copy.deepcopy(d); bad['records'][0]['spans'][0]['retention'] = 'EXCLUDE'
    with pytest.raises(ContractError): dataset.validate(bad)
    bad = copy.deepcopy(d); bad['records'][1]['mail_id'] = bad['records'][0]['mail_id']
    with pytest.raises(ContractError): dataset.validate(bad)


def test_json_unicode_and_nonfinite(tmp_path):
    for value in ('\ud800', float('nan'), float('inf'), float('-inf')):
        with pytest.raises(ContractError): canonical({'value': value})
        bad = sample(); bad['records'][0]['subject'] = value
        with pytest.raises(ContractError): dataset.validate(bad)
    for content in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":1e999}', '{"x":"\\ud800"}'):
        p = tmp_path / 'bad.json'; p.write_text(content)
        with pytest.raises(ContractError): read_json(p)
    assert canonical({'x': '日本', 'n': 1}) == '{"n":1,"x":"日本"}'.encode()


def test_groups_determinism_oof():
    d = sample(); m = splits.make(d, 42)
    assert any(set(ids) == {'m0', 'm1', 'm2'} for ids in m['components'].values())
    assert any(set(ids) == {'m3', 'm4'} for ids in m['components'].values())
    reversed_d = copy.deepcopy(d); reversed_d['records'].reverse()
    assert m['partitions'] == splits.make(reversed_d, 42)['partitions']
    assert m == splits.make(d, 42)
    seen = []
    for fold in m['oof']:
        seen += fold['validation_mail_ids']
        for ids in m['components'].values():
            assert not (set(ids) & set(fold['validation_mail_ids']) and set(ids) & set(fold['train_mail_ids']))
    assert sorted(seen) == m['partitions']['train']['mail_ids']
    with pytest.raises(ContractError):
        small = copy.deepcopy(d); small['records'] = small['records'][:3]; splits.make(small, 1)
    assert m['partitions']['dev']['mail_ids'] == ['m6']
    for part in ('dev', 'train'):
        labels = {(s['retention'], s['importance']) for r in d['records'] if r['mail_id'] in m['partitions'][part]['mail_ids'] for s in r['spans'] if any(not c.isspace() for c in r['text'][s['start']:s['end']])}
        assert {('KEEP', 'CRITICAL'), ('EXCLUDE', 'NORMAL'), ('UNKNOWN', 'UNKNOWN')} <= labels


def test_manifest_and_public_api_rejections():
    d = sample(); m = splits.make(d, 42); p = baselines.predict(d, m, 'KEEP_ALL')
    for mutation in ('fingerprint', 'partition', 'oof', 'bool', 'float'):
        bad = copy.deepcopy(m)
        if mutation == 'fingerprint': bad['manifest_sha256'] = 'bad'
        if mutation == 'partition': bad['partitions']['dev']['mail_ids'] = bad['partitions']['test']['mail_ids']
        if mutation == 'oof': bad['oof'][0]['fold'] = 5
        if mutation == 'bool': bad['oof'][1]['fold'] = True
        if mutation == 'float': bad['oof'][1]['fold'] = 1.0
        if mutation != 'fingerprint': bad['manifest_sha256'] = fingerprint({k: v for k, v in bad.items() if k != 'manifest_sha256'})
        for fn in (lambda: splits.verify(d, bad), lambda: metrics.evaluate(d, bad, p), lambda: metrics.validate_predictions(d, bad, p), lambda: baselines.predict(d, bad, 'KEEP_ALL')):
            with pytest.raises(ContractError): fn()
    changed = copy.deepcopy(d); changed['records'][0]['subject'] = '変更'
    with pytest.raises(ContractError): metrics.evaluate(changed, m, p)
    with pytest.raises(ContractError): baselines.predict(d, m, 'MISSING')
    with pytest.raises(ContractError): splits.make({}, 1)
    for mutation in ('missing', 'outside', 'duplicate', 'fingerprint', 'overlap'):
        bad = copy.deepcopy(p)
        if mutation == 'missing': bad['records'].pop()
        if mutation == 'outside': bad['records'][0]['mail_id'] = 'outside'
        if mutation == 'duplicate': bad['records'].append(copy.deepcopy(bad['records'][0]))
        if mutation == 'fingerprint': bad['manifest_sha256'] = 'bad'
        if mutation == 'overlap': bad['records'][0]['spans'][0]['start'] = 1
        with pytest.raises(ContractError): metrics.evaluate(d, m, bad)


def test_metrics_boundaries_unknown_and_zero():
    d = sample(); r = d['records'][6]
    r['text'] = 'ab cdEF'
    r['spans'] = [dict(start=0, end=3, structure='SOCIAL', retention='KEEP', importance='CRITICAL', speech_acts=[], quote_depth=0), dict(start=3, end=5, structure='CONTENT', retention='EXCLUDE', importance='NORMAL', speech_acts=[], quote_depth=0), dict(start=5, end=7, structure='OTHER', retention='UNKNOWN', importance='UNKNOWN', speech_acts=None, quote_depth=None)]
    m = splits.make(d, 42); assert m['partitions']['dev']['mail_ids'] == ['m6']
    p = baselines.predict(d, m, 'KEEP_ALL')
    p['records'][0]['spans'] = [dict(start=0, end=1, action='KEEP'), dict(start=1, end=4, action='EXCLUDE'), dict(start=4, end=6, action='REVIEW'), dict(start=6, end=7, action='EXCLUDE')]
    report = metrics.evaluate(d, m, p); c = report['by_mail']['m6']
    assert (c['gold_keep'], c['gold_exclude'], c['gold_unknown']) == (2, 2, 2)
    assert (c['body_excluded'], c['critical_excluded'], c['correct_excluded'], c['unknown_excluded']) == (1, 1, 1, 1)
    assert c['body_retention_rate'] == c['noise_exclusion_precision'] == c['noise_exclusion_recall'] == c['searchable_body_rate'] == 0.5
    assert c['review_rate'] == 2 / 6
    assert report['overall'] == c == next(iter(report['by_component'].values()))
    assert report['by_structure']['SOCIAL']['body_excluded'] == 1
    assert report['by_structure']['CONTENT']['action_review'] == 1
    assert report['by_structure']['OTHER']['action_exclude'] == 1
    p = baselines.predict(d, m, 'KEEP_ALL')
    assert metrics.evaluate(d, m, p)['overall']['noise_exclusion_precision'] is None
    assert metrics.evaluate(d, m, p)['overall']['noise_exclusion_recall'] == 0
    assert metrics.evaluate(d, m, p)['overall']['gold_exclude'] == 2
    only_keep = copy.deepcopy(d)
    only_keep['records'][6]['spans'] = [dict(start=0, end=7, structure='CONTENT', retention='KEEP', importance='NORMAL', speech_acts=[], quote_depth=0)]
    km = splits.make(only_keep, 42)
    assert km['partitions']['dev']['mail_ids'] == ['m6']
    assert metrics.evaluate(only_keep, km, baselines.predict(only_keep, km, 'KEEP_ALL'))['overall']['noise_exclusion_recall'] is None


def test_baselines():
    d = sample(); m = splits.make(d, 42); assert m['partitions']['dev']['mail_ids'] == ['m6']
    keep = baselines.predict(d, m, 'KEEP_ALL'); conservative = baselines.predict(d, m, 'CONSERVATIVE_SEPARATOR')
    r = d['records'][6]
    assert all(s['action'] == 'KEEP' for s in keep['records'][0]['spans'])
    excluded = [r['text'][s['start']:s['end']] for s in conservative['records'][0]['spans'] if s['action'] == 'EXCLUDE']
    assert excluded == ['---']
    for prediction in (keep, conservative):
        report = metrics.evaluate(d, m, prediction)['overall']
        assert report['body_retention_rate'] == 1
        assert report['gold_unknown'] > 0 and report['gold_exclude'] > 0
    assert metrics.evaluate(d, m, conservative)['overall']['noise_exclusion_recall'] > 0
    other = splits.make(d, 0)
    assert 'm5' in other['partitions']['dev']['mail_ids']
    failed = metrics.evaluate(d, other, baselines.predict(d, other, 'CONSERVATIVE_SEPARATOR'))
    assert failed['by_mail']['m5']['critical_excluded'] == 3


def test_cli(tmp_path):
    d = FIXTURE
    def run(*args):
        return subprocess.run([sys.executable, '-m', 'eval.mail_preprocess', *map(str, args)], capture_output=True, text=True)
    assert run('validate', '--dataset', d).returncode == 0
    m = tmp_path / 'splits.json'
    assert run('split', '--dataset', d, '--seed', 42, '--out', m).returncode == 0
    out = tmp_path / 'baseline'
    assert run('baseline', '--dataset', d, '--splits', m, '--out', out).returncode == 0
    result = tmp_path / 'score.json'
    assert run('score', '--dataset', d, '--splits', m, '--predictions', out / 'keep_all-predictions.json', '--out', result).returncode == 0
    assert json.loads(result.read_text())['partition'] == 'dev'
    assert run('split', '--dataset', d, '--seed', 42, '--out', m).returncode != 0
    assert run('baseline', '--dataset', d, '--splits', m, '--out', out).returncode != 0
    assert run('score', '--dataset', d, '--splits', m, '--predictions', out / 'keep_all-predictions.json', '--out', result).returncode != 0
    bad = tmp_path / 'bad.json'; bad.write_text('{"records": [], "records": []}')
    assert run('validate', '--dataset', bad).returncode != 0


def test_exact_duplicate_normalization():
    d = sample()
    original = d['records'][7]
    duplicate = d['records'][8]
    duplicate['text'] = '　' + original['text'] + '  '
    duplicate['spans'] = [dict(start=0, end=len(duplicate['text']), structure='CONTENT', retention='KEEP', importance='NORMAL', speech_acts=[], quote_depth=0)]
    m = splits.make(d, 42)
    assert any({'m7', 'm8'} <= set(ids) for ids in m['components'].values())


GATE_MESSAGE = 'TRAINING_GATE=HOLD: real-data evaluation is not authorized'


@pytest.fixture
def declared_real():
    data = sample()
    data['dataset_kind'] = 'real'
    return data, splits.make(data, 42)


def keep_predictions(data, manifest, partition):
    records = []
    fold_for = {mid: fold['fold'] for fold in manifest['oof'] for mid in fold['validation_mail_ids']}
    by_id = {r['mail_id']: r for r in data['records']}
    for mid in manifest['partitions'][partition]['mail_ids']:
        text = by_id[mid]['text']
        row = {'mail_id': mid, 'spans': [{'start': 0, 'end': len(text), 'action': 'KEEP'}] if text else []}
        if partition == 'train':
            row['fold'] = fold_for[mid]
        records.append(row)
    return {'dataset_sha256': manifest['dataset_sha256'], 'manifest_sha256': manifest['manifest_sha256'],
            'records': records}


def test_real_preparation_remains_available(declared_real, tmp_path):
    data, manifest = declared_real
    source = tmp_path / 'input.json'
    source.write_bytes(canonical(data))
    assert dataset.load(source) == data
    assert dataset.validate(data)['record_count'] == len(data['records'])
    splits.verify(data, manifest)
    metrics.validate_predictions(data, manifest, keep_predictions(data, manifest, 'dev'))
    cli = [sys.executable, '-m', 'eval.mail_preprocess']
    subprocess.run([*cli, 'validate', '--dataset', source], check=True, capture_output=True)
    output = tmp_path / 'splits.json'
    subprocess.run([*cli, 'split', '--dataset', source, '--seed', '42', '--out', output], check=True)
    assert read_json(output) == manifest


@pytest.mark.parametrize('entry', ['baseline', 'evaluate', 'evaluate_oof', 'features', 'compare',
                                   'sequence', 'tabular', 'slice_dev', 'slice_oof'])
def test_real_execution_api(declared_real, tmp_path, monkeypatch, entry):
    from eval.mail_preprocess import comparison, feature_runner, pilot_validation, sequence, tabular_compare

    data, manifest = declared_real
    dev = keep_predictions(data, manifest, 'dev')
    oof = keep_predictions(data, manifest, 'train')
    out = tmp_path / 'out'
    calls = {
        'baseline': (baselines.predict, (data, manifest, 'KEEP_ALL')),
        'evaluate': (metrics.evaluate, (data, manifest, dev)),
        'evaluate_oof': (metrics.evaluate_oof, (data, manifest, oof)),
        'features': (feature_runner.generate, (data, manifest, 'dev', out)),
        'compare': (comparison.run, (data, manifest, out)),
        'sequence': (sequence.run, (data, manifest, 'missing-model', out)),
        'tabular': (tabular_compare.run, (data, manifest, 'T11', out)),
        'slice_dev': (pilot_validation.slice_metrics, (data, {}, manifest, dev, 'dev')),
        'slice_oof': (pilot_validation.slice_metrics, (data, {}, manifest, oof, 'oof')),
    }

    def forbidden(*args, **kwargs):
        pytest.fail('execution crossed the dataset guard')

    for module, name in [(baselines, '_predict'), (metrics, '_evaluate'), (feature_runner.frequency, 'fit'),
                         (comparison.backends, 'probe'), (comparison, '_train_and_predict'),
                         (sequence.embeddings, 'LocalRuri'), (tabular_compare.inputs, 'fit'),
                         (tabular_compare.models, 'make')]:
        monkeypatch.setattr(module, name, forbidden)
    fn, args = calls[entry]
    with pytest.raises(ContractError) as exc:
        fn(*args)
    assert str(exc.value) == GATE_MESSAGE
    assert not out.exists()


@pytest.mark.parametrize('entry,extra', [
    ('baseline', []), ('score', ['--predictions', 'missing-prediction']),
    ('features', ['--mode', 'dev']), ('features', ['--mode', 'oof']),
    ('compare', ['--seed', '42']), ('sequence', ['--ruri-model', 'missing-model']),
    ('tabular_compare', ['--model', 'T11']),
], ids=['baseline', 'score', 'features-dev', 'features-oof', 'compare', 'sequence', 'tabular'])
def test_real_execution_cli(declared_real, tmp_path, entry, extra):
    data, manifest = declared_real
    source, splits_file, out = [tmp_path / name for name in ('input', 'splits', 'out')]
    source.write_bytes(canonical(data))
    splits_file.write_bytes(canonical(manifest))
    module = 'eval.mail_preprocess'
    target = [module + '.' + entry] if entry in ('sequence', 'tabular_compare') else [module, entry]
    result = subprocess.run([sys.executable, '-m', *target, '--dataset', source, '--splits', splits_file,
                             '--out', out, *extra], capture_output=True, text=True)
    assert result.returncode == 1
    assert GATE_MESSAGE in result.stderr
    assert not out.exists()


@pytest.mark.parametrize('kind', ['real', None, 'unknown'])
def test_no_real_execution_override(monkeypatch, kind):
    data = {'approved': True, 'TRAINING_GATE': 'PASS'}
    if kind is not None:
        data['dataset_kind'] = kind
    monkeypatch.setenv('TRAINING_GATE', 'PASS')
    with pytest.raises(ContractError) as exc:
        dataset.require_synthetic_evaluation(data)
    assert str(exc.value) == GATE_MESSAGE


def test_real_sequence_cli_without_torch(declared_real, tmp_path):
    data, manifest = declared_real
    source, splits_file, out = [tmp_path / name for name in ('input', 'splits', 'out')]
    source.write_bytes(canonical(data))
    splits_file.write_bytes(canonical(manifest))
    script = """
import builtins
import runpy
import sys

assert 'torch' not in sys.modules
original_import = builtins.__import__
torch_imports = []

def without_torch(name, *args, **kwargs):
    if name == 'torch' or name.startswith('torch.'):
        torch_imports.append(name)
        raise ModuleNotFoundError('torch disabled for this test', name=name)
    return original_import(name, *args, **kwargs)

builtins.__import__ = without_torch
try:
    runpy.run_module('eval.mail_preprocess.sequence', run_name='__main__')
finally:
    builtins.__import__ = original_import
    assert not torch_imports, 'torch import attempted before gate refusal'
"""
    result = subprocess.run(
        [sys.executable, '-c', script, '--dataset', source, '--splits', splits_file,
         '--ruri-model', tmp_path / 'missing-model', '--out', out],
        capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == 'error: ' + GATE_MESSAGE
    assert not out.exists()
