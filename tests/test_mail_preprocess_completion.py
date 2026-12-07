import math
from pathlib import Path
import pytest
from eval.mail_preprocess import comparison, dataset, nested_oof, splits
from eval.mail_preprocess.contracts import ContractError, read_json, write_json

FIXTURE = Path(__file__).parent / 'fixtures/mail_preprocess/stage3.json'


def test_strict_write_and_parameter_sentinel(tmp_path):
    for x in (float('nan'), float('inf'), '\ud800'):
        path = tmp_path / 'bad.json'
        with pytest.raises(ContractError): write_json(path, {'x': x})
        assert not path.exists()
    p = tmp_path / 'params.json'
    write_json(p, {'missing': comparison.report_params(float('nan'))})
    assert read_json(p)['missing'] == {'type': 'float', 'value': 'NaN'}


def test_inner_plan_rejects_ids():
    d = dataset.load(FIXTURE); m = splits.make(d, 42); train = m['partitions']['train']['mail_ids']
    for ids, seed in [(train+['missing'], 42), (train+train[:1], 42), (train+m['partitions']['dev']['mail_ids'],42), (train, True)]:
        with pytest.raises(ContractError): nested_oof.plan(m, ids, seed)
    assert sorted(x for f in nested_oof.plan(m, train) for x in f['validation_mail_ids']) == train
    with pytest.raises(ContractError): comparison.action(math.nan)


def test_input_label_independence_and_fold_classes():
    import copy
    from eval.mail_preprocess import embeddings, units
    d = dataset.load(FIXTURE)
    parts = embeddings.input_parts(d['records'][0]); other = copy.deepcopy(d['records'][0])
    for span in other['spans']: span['speech_acts'] = None; span['structure'] = 'OTHER'
    assert embeddings.input_parts(other) == parts
    assert [x['unit_index'] for x in parts] == list(range(len(parts)))
    f = Path(__file__).parent / 'fixtures/mail_preprocess/stage3_training.json'
    data = dataset.load(f); m = splits.make(data,42)
    for outer in m['oof']:
        targets = [label for r in data['records'] if r['mail_id'] in outer['train_mail_ids'] for label in units.targets(r,units.make_units(r['mail_id'],r['text'])) if label['retention_target'] in ('KEEP','EXCLUDE')]
        assert len(targets) >= 80
        for inner in nested_oof.plan(m,outer['train_mail_ids']):
            assert {label['retention_target'] for r in data['records'] if r['mail_id'] in inner['train_mail_ids'] for label in units.targets(r,units.make_units(r['mail_id'],r['text']))} >= {'KEEP','EXCLUDE'}


def test_backend_failure_isolated(tmp_path, monkeypatch):
    from eval.mail_preprocess import backends
    d = dataset.load(FIXTURE); m = splits.make(d,42)
    def failed(name, seed=42):
        raise RuntimeError('backend failure')
    monkeypatch.setattr(backends, 'make', failed)
    report = comparison.run(d,m,tmp_path/'out',42,['hgb'])
    assert report['models']['char_lr']['status'] == 'PASS'
    assert report['models']['hgb_numeric']['status'] == 'FAILED'
    assert report['models']['hgb_numeric']['exception_type'] == 'RuntimeError'
    assert report['overall_status'] == 'FAILED'
    assert 'oof' not in report['models']['hgb_numeric']


def test_missing_ruri_keeps_other_results(tmp_path):
    d=dataset.load(FIXTURE); m=splits.make(d,42)
    report=comparison.run(d,m,tmp_path/'out',42,['hgb'],str(tmp_path/'missing'))
    assert report['ruri'] == 'MODEL_UNAVAILABLE' and report['overall_status'] == 'MODEL_UNAVAILABLE'
    assert report['models']['char_lr']['status'] == 'PASS'
    assert report['models']['hgb_numeric']['status'] == 'PASS'


def test_cli_status_and_strict_outputs(tmp_path):
    import json
    import subprocess
    import sys
    d=dataset.load(FIXTURE); m=splits.make(d,42); p=tmp_path/'split.json'; write_json(p,m)
    cmd=[sys.executable,'-m','eval.mail_preprocess','compare','--dataset',str(FIXTURE),'--splits',str(p),'--seed','42','--backends','hgb']
    output=tmp_path/'run'
    result=subprocess.run(cmd+['--ruri-model',str(tmp_path/'missing'),'--out',str(output)],capture_output=True,text=True)
    assert result.returncode != 0
    assert read_json(output/'comparison-report.json')['models']['ruri_unit_lr']['status']=='MODEL_UNAVAILABLE'
    for path in output.glob('*.json'): read_json(path)
    assert subprocess.run(cmd+['--out',str(output)],capture_output=True,text=True).returncode != 0
    assert json.loads((output/'nested-plan.json').read_text())


def test_ruri_target_first_and_truncation():
    from eval.mail_preprocess.embeddings import LocalRuri, PREFIX
    class Tokenizer:
        def encode(self, value, add_special_tokens=True):
            return list(value) + (['#', '#'] if add_special_tokens else [])
        def decode(self, value, skip_special_tokens=True): return ''.join(value)
    encoder = LocalRuri.__new__(LocalRuri); encoder.tokenizer = Tokenizer()
    part={'target':'重要内容','subject':'件'*800,'before':['前'], 'after':['後']}
    text, truncated = encoder.prepare(part,'CONTEXT')
    assert text.startswith(PREFIX+'対象: 重要内容') and truncated
    assert len(encoder.tokenizer.encode(text)) <= 512


def test_embedding_head_failure_isolated(tmp_path, monkeypatch):
    import numpy as np
    from eval.mail_preprocess import embeddings, training, units
    class FakeRuri:
        def __init__(self, path, device): pass
        def encode(self, records):
            keys = [(r['mail_id'], u['unit_index']) for r in records for u in units.make_units(r['mail_id'], r['text'])]
            cache = {mode: {key: np.full(512, (i % 7)/7) for i,key in enumerate(keys)} for mode in ('UNIT','CONTEXT')}
            for mode in ('UNIT','CONTEXT'):
                cache[mode+'_truncated'] = 0
                cache[mode+'_truncation'] = [{'mail_id':key[0], 'unit_index':key[1], 'truncated':False} for key in keys]
            return cache
    monkeypatch.setattr(embeddings,'LocalRuri',FakeRuri)
    import importlib.metadata
    original_version = importlib.metadata.version
    def optional_absent(name):
        if name in ('torch', 'sentence-transformers'): raise importlib.metadata.PackageNotFoundError(name)
        return original_version(name)
    monkeypatch.setattr(importlib.metadata, 'version', optional_absent)
    fit = training.fit_embedding
    def broken(vectors, labels, kind, seed=42):
        if kind == 'mlp': raise RuntimeError('synthetic failure')
        return fit(vectors,labels,kind,seed)
    monkeypatch.setattr(training,'fit_embedding',broken)
    d=dataset.load(FIXTURE); m=splits.make(d,42)
    result=comparison.run(d,m,tmp_path/'out',42,['hgb'],str(tmp_path))
    assert result['ruri_info']['identity']['provenance_status']=='NOT_AVAILABLE'
    assert result['ruri_info']['torch_version'] is None
    assert result['models']['ruri_unit_mlp']['status']=='FAILED'
    assert result['models']['ruri_context_mlp']['status']=='FAILED'
    assert result['models']['ruri_context_lr']['status']=='PASS'
    assert result['models']['hgb_ruri_stacked']['status']=='PASS'
    assert result['overall_status']=='FAILED'


def test_insufficient_data_preserves_baselines(tmp_path):
    d=dataset.load(FIXTURE)
    for r in d['records']:
        for span in r['spans']:
            span['retention']='KEEP'; span['importance']='NORMAL'
    m=splits.make(d,42); report=comparison.run(d,m,tmp_path/'out',42,['hgb'])
    assert report['overall_status']=='INSUFFICIENT_TRAINING_DATA'
    assert report['models']['char_lr']['status']=='INSUFFICIENT_TRAINING_DATA'
    assert report['models']['KEEP_ALL']['status']=='PASS'


def test_model_failure_outranks_missing_dependency(tmp_path, monkeypatch):
    from eval.mail_preprocess import backends, embeddings
    class FailingRuri:
        def __init__(self, path, device): raise RuntimeError('synthetic failure')
    monkeypatch.setattr(embeddings, 'LocalRuri', FailingRuri)
    probe = backends.probe
    monkeypatch.setattr(backends, 'probe', lambda name: {'status':'DEPENDENCY_UNAVAILABLE','stage':'import','exception_type':'ModuleNotFoundError'} if name == 'lightgbm' else probe(name))
    d = dataset.load(FIXTURE); m = splits.make(d,42)
    report = comparison.run(d,m,tmp_path/'out',42,['hgb','lightgbm'],str(tmp_path))
    assert report['overall_status'] == 'FAILED'
    assert report['models']['ruri_unit_lr']['status'] == 'FAILED'
    assert report['models']['lightgbm_numeric']['status'] == 'DEPENDENCY_UNAVAILABLE'
    assert report['models']['hgb_numeric']['status'] == 'PASS'


def test_ruri_identity_requires_files_and_is_not_self_verified(tmp_path):
    import json
    from eval.mail_preprocess.embeddings import inspect_model
    from eval.mail_preprocess.contracts import ContractError
    with pytest.raises(ContractError): inspect_model(tmp_path)
    for name in ('modules.json','sentence_bert_config.json','tokenizer.json','tokenizer_config.json','model.safetensors'):
        (tmp_path/name).write_text('{}')
    (tmp_path/'tokenizer.json').write_text(json.dumps({'model':{}}))
    (tmp_path/'modules.json').write_text(json.dumps([{'type':'sentence_transformers.models.Pooling'}]))
    header=json.dumps({'t':{'dtype':'F32','shape':[1],'data_offsets':[0,4]}}).encode()
    (tmp_path/'model.safetensors').write_bytes(len(header).to_bytes(8,'little')+header+b'1234')
    (tmp_path/'1_Pooling').mkdir()
    (tmp_path/'config.json').write_text(json.dumps({'hidden_size':512,'_name_or_path':'cl-nagoya__ruri-v3-pt-130m'}))
    (tmp_path/'1_Pooling/config.json').write_text(json.dumps({'word_embedding_dimension':512,'pooling_mode_mean_tokens':True}))
    info=inspect_model(tmp_path)
    assert info['provenance_status']=='UNVERIFIED_NO_INDEPENDENT_HASH_MANIFEST'
    assert len(info['sha256']['model.safetensors'])==64
    (tmp_path/'model.safetensors').write_bytes(b'corrupt')
    with pytest.raises(ContractError): inspect_model(tmp_path)
    (tmp_path/'model.safetensors').write_bytes(len(header).to_bytes(8,'little')+header+b'1234')
    (tmp_path/'config.json').write_text(json.dumps({'hidden_size':128}))
    with pytest.raises(ContractError): inspect_model(tmp_path)


@pytest.mark.parametrize('phase', ['fit', 'predict'])
def test_catboost_specific_failure_isolation(tmp_path, monkeypatch, phase):
    import sys
    import types
    import numpy as np
    from eval.mail_preprocess import backends
    class CatBoostError(Exception): pass
    monkeypatch.setitem(sys.modules, 'catboost', types.SimpleNamespace(CatBoostError=CatBoostError))
    old_probe,old_make=backends.probe,backends.make
    monkeypatch.setattr(backends,'probe',lambda name:{'status':'PASS','version':'test'} if name=='catboost' else old_probe(name))
    class Broken:
        classes_=np.asarray([0,1])
        def fit(self,*args):
            if phase=='fit': raise CatBoostError('synthetic')
            return self
        def predict_proba(self,*args): raise CatBoostError('synthetic')
    monkeypatch.setattr(backends,'make',lambda name,seed=42:Broken() if name=='catboost' else old_make(name,seed))
    d=dataset.load(FIXTURE); m=splits.make(d,42)
    report=comparison.run(d,m,tmp_path/'out',42,['hgb','catboost'])
    assert report['models']['catboost_numeric']['status']=='FAILED'
    assert report['models']['catboost_numeric']['stage']==phase
    assert report['models']['catboost_numeric']['exception_type']=='CatBoostError'
    assert report['models']['char_lr']['status']=='PASS' and report['models']['hgb_numeric']['status']=='PASS'


def test_backend_contract_error_is_not_swallowed(tmp_path, monkeypatch):
    from eval.mail_preprocess import backends
    from eval.mail_preprocess.contracts import ContractError
    class Broken:
        def fit(self,*args): raise ContractError('invalid model contract')
    monkeypatch.setattr(backends,'make',lambda name,seed=42:Broken())
    d=dataset.load(FIXTURE);m=splits.make(d,42)
    with pytest.raises(ContractError):comparison.run(d,m,tmp_path/'out',42,['hgb'])
