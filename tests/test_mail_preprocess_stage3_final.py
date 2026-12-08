import importlib
from pathlib import Path
import pytest
from eval.mail_preprocess import comparison, dataset, splits, training
from eval.mail_preprocess.contracts import ContractError, read_json

FIXTURE=Path(__file__).parent/'fixtures/mail_preprocess/stage3.json'


@pytest.mark.parametrize('failure,expected', [('empty','INSUFFICIENT_TRAINING_DATA'),('runtime','FAILED')])
def test_char_failure_does_not_stop_numeric(tmp_path,monkeypatch,failure,expected):
    data=dataset.load(FIXTURE);manifest=splits.make(data,42)
    def broken(*args,**kwargs):
        if failure=='empty': raise ContractError('empty vocabulary')
        raise RuntimeError('synthetic failure')
    monkeypatch.setattr(training,'fit_lr',broken)
    report=comparison.run(data,manifest,tmp_path/'output',42,['hgb'])
    assert report['models']['char_lr']['status']==expected
    assert report['models']['hgb_numeric']['status']=='PASS'
    assert report['models']['hgb_numeric_no_frequency']['status']=='PASS'
    assert report['models']['hgb_stacked']['status']==expected
    assert not (tmp_path/'output'/'char_lr-oof.json').exists()
    assert (tmp_path/'output'/'hgb_numeric-oof.json').exists()
    assert report['models']['KEEP_ALL']['status']=='PASS'


def test_char_contract_violation_propagates(tmp_path,monkeypatch):
    d=dataset.load(FIXTURE);m=splits.make(d,42)
    def invalid(*a,**k): raise ContractError('unexpected data contract')
    monkeypatch.setattr(training,'fit_lr',invalid)
    with pytest.raises(ContractError,match='unexpected data contract'):comparison.run(d,m,tmp_path/'out',42,['hgb'])


def test_backend_shared_library_failure_isolated(tmp_path,monkeypatch):
    d=dataset.load(FIXTURE);m=splits.make(d,42);original=importlib.import_module
    def broken(name,*args,**kwargs):
        if name=='catboost': raise OSError('shared library unavailable')
        return original(name,*args,**kwargs)
    monkeypatch.setattr(importlib,'import_module',broken)
    report=comparison.run(d,m,tmp_path/'out',42,['catboost','hgb'])
    assert report['models']['catboost_numeric']['status']=='FAILED'
    assert report['models']['catboost_numeric']['stage']=='import'
    assert report['models']['hgb_numeric']['status']=='PASS'
    assert report['overall_status']=='FAILED'
    assert read_json(tmp_path/'out'/'comparison-report.json')==report



def test_inner_class_gap_does_not_stop_numeric(tmp_path):
    data=dataset.load(FIXTURE); original=splits.make(data,42)
    by_component={mid:cid for cid,ids in original['components'].items() for mid in ids}
    exclusive={by_component[original['oof'][i]['validation_mail_ids'][0]] for i in (0,1)}
    for record in data['records']:
        retention='EXCLUDE' if by_component[record['mail_id']] in exclusive else 'KEEP'
        for span in record['spans']:
            span['retention']=retention;span['importance']='NORMAL'
    manifest=splits.make(data,42)
    assert manifest['partitions']==original['partitions']
    report=comparison.run(data,manifest,tmp_path/'out',42,['hgb'])
    assert report['models']['char_lr']['status']=='INSUFFICIENT_TRAINING_DATA'
    assert report['models']['hgb_numeric']['status']=='PASS'
    assert report['models']['hgb_numeric_no_frequency']['status']=='PASS'
    assert report['models']['hgb_stacked']['status']=='INSUFFICIENT_TRAINING_DATA'


def test_probability_shape_violation_is_contract_error():
    class Bad:
        classes_=[0,1]
        def predict_proba(self, matrix): return [[0.2,0.3,0.5]]
    with pytest.raises(ContractError):training.probabilities(Bad(),[[]])


@pytest.mark.parametrize('name,module_name,error_name',[('lightgbm','lightgbm.basic','LightGBMError'),('xgboost','xgboost.core','XGBoostError')])
def test_other_backend_specific_exceptions_are_isolated(tmp_path,monkeypatch,name,module_name,error_name):
    import sys
    import types
    from eval.mail_preprocess import backends
    class SpecificFailure(Exception): pass
    monkeypatch.setitem(sys.modules,module_name,types.SimpleNamespace(**{error_name:SpecificFailure}))
    actual_probe,actual_make=backends.probe,backends.make
    monkeypatch.setattr(backends,'probe',lambda n:{'status':'PASS','version':'test'} if n==name else actual_probe(n))
    class Broken:
        def fit(self,*args): raise SpecificFailure('synthetic')
    monkeypatch.setattr(backends,'make',lambda n,seed=42:Broken() if n==name else actual_make(n,seed))
    d=dataset.load(FIXTURE);m=splits.make(d,42);report=comparison.run(d,m,tmp_path/'out',42,[name,'hgb'])
    assert report['models'][name+'_numeric']['status']=='FAILED'
    assert report['models'][name+'_numeric']['exception_type']=='SpecificFailure'
    assert report['models']['hgb_numeric']['status']=='PASS'
    assert report['models']['char_lr']['status']=='PASS'


def test_partial_oof_is_not_published(tmp_path,monkeypatch):
    d=dataset.load(FIXTURE);m=splits.make(d,42);original=training.fit_lr;calls=[]
    def intermittent(*args,**kwargs):
        calls.append(1)
        if len(calls)==1: raise RuntimeError('first fold failure')
        return original(*args,**kwargs)
    monkeypatch.setattr(training,'fit_lr',intermittent)
    report=comparison.run(d,m,tmp_path/'out',42,['hgb'])
    assert report['models']['char_lr']['status']=='FAILED'
    assert report['models']['hgb_stacked']['status']=='FAILED'
    assert report['models']['hgb_numeric']['status']=='PASS'
    assert not (tmp_path/'out'/'char_lr-oof.json').exists()


def test_backend_specific_import_error_is_classified(monkeypatch):
    import sys
    import types
    from eval.mail_preprocess import backends
    class CatBoostError(Exception):pass
    monkeypatch.setitem(sys.modules,'catboost',types.SimpleNamespace(CatBoostError=CatBoostError))
    original=importlib.import_module
    def broken(name,*args,**kwargs):
        if name=='catboost': raise CatBoostError('synthetic')
        return original(name,*args,**kwargs)
    monkeypatch.setattr(importlib,'import_module',broken)
    status=backends.probe('catboost')
    assert status=={'status':'FAILED','stage':'import','exception_type':'CatBoostError'}
