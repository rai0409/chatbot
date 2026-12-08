import itertools
import torch
from eval.mail_preprocess.sequence_models import CRF, SequenceModel


def test_crf_against_enumeration():
    model=CRF().double()
    with torch.no_grad():
        model.start.copy_(torch.tensor([.3,-.2]));model.end.copy_(torch.tensor([.4,.1]));model.transition.copy_(torch.tensor([[.2,-.1],[.5,.3]]))
    emissions=torch.tensor([[.4,-.1],[-.3,.8],[.2,.5]],dtype=torch.float64,requires_grad=True)
    paths=list(itertools.product(range(2),repeat=3))
    scores=torch.stack([model.start[p[0]]+sum(emissions[i,p[i]] for i in range(3))+sum(model.transition[p[i-1],p[i]] for i in range(1,3))+model.end[p[-1]] for p in paths])
    logz=torch.logsumexp(scores,0);assert torch.allclose(model.partition(emissions),logz)
    constrained=torch.logsumexp(scores[torch.tensor([p[0]==0 and p[2]==1 for p in paths])],0)
    labels=torch.tensor([0,-1,1]);assert torch.allclose(model.loss(emissions,labels),logz-constrained)
    marg=torch.stack([torch.stack([torch.exp(torch.logsumexp(scores[torch.tensor([p[i]==k for p in paths])],0)-logz) for k in range(2)]) for i in range(3)])
    assert torch.allclose(model.marginals(emissions),marg)
    assert model.viterbi(emissions)==list(paths[int(scores.argmax())])
    model.loss(emissions,labels).backward();assert torch.isfinite(emissions.grad).all()
    assert model.loss(emissions,torch.tensor([-1,-1,-1]))==0
    assert torch.allclose(model.marginals(emissions).sum(1),torch.ones(3,dtype=torch.float64))


def test_sequence_boundaries():
    torch.manual_seed(4);model=SequenceModel(3,bigru=True,crf=True)
    a=torch.randn(3,3);b=torch.randn(5,3)
    pa=model.probabilities(a);model.probabilities(b)
    assert torch.allclose(pa,model.probabilities(a))
    assert model.probabilities(torch.randn(1,3)).shape==(1,2)
    assert model.crf.marginals(torch.empty((0,2))).shape==(0,2)
    assert model.crf.viterbi(torch.empty((0,2)))==[]


def test_targets_and_input_label_independence():
    import copy
    from pathlib import Path
    import numpy as np
    from eval.mail_preprocess import dataset, features, sequence, units
    data=dataset.load(Path(__file__).parent/'fixtures/mail_preprocess/stage4_sequence_boundary.json')
    keys={(r['mail_id'],u['unit_index']) for r in data['records'] for u in units.make_units(r['mail_id'],r['text'])}
    cache={'UNIT':{key:np.arange(512,dtype=float)/512 for key in keys}}
    cols=sorted(features.extract({'mail_id':'x','text':'x','subject':''})[0]['dense'])
    ids=[r['mail_id'] for r in data['records']];a=sequence.records_for(data,ids,cache,cols)
    changed=copy.deepcopy(data)
    for r in changed['records']:
        for s in r['spans']:s['retention']='UNKNOWN';s['importance']='UNKNOWN';s['speech_acts']=None
    b=sequence.records_for(changed,ids,cache,cols)
    for first,second in zip(a,b):
        for x,y in zip(first['rows'],second['rows']):
            assert x['unit']==y['unit'] and x['dense']==y['dense'] and np.array_equal(x['embedding'],y['embedding'])
    assert next(x for x in a if x['mail_id']=='m1')['rows']==[]
    mixed=next(x for x in a if x['mail_id']=='m3')['rows'][0]
    assert mixed['target']=='KEEP' and mixed['target_info']['retention_counts']['EXCLUDE']>0
    assert any(x['target'] is None for x in a[0]['rows'])


def test_training_is_independent_of_eval(monkeypatch):
    import numpy as np
    from eval.mail_preprocess import sequence_training
    monkeypatch.setitem(sequence_training.CONFIG,'epochs',2)
    def record(mid,offset):
        return {'mail_id':mid,'rows':[{'unit':{'mail_id':mid,'unit_index':i},'dense':[float(i)+offset],'embedding':np.full(512,(i+offset)/10),'target':label} for i,label in enumerate(('KEEP','EXCLUDE'))]}
    train_records=[record('a',0),record('b',2)]
    first=sequence_training.train(train_records,[record('c',4)],['x'],'sequence_bigru_crf',42)
    second=sequence_training.train(train_records,[record('d',99)],['x'],'sequence_bigru_crf',42)
    assert first['stats']==second['stats'] and first['parameter_sha256']==second['parameter_sha256']


def test_cli_invalid_and_overwrite(tmp_path):
    import json, subprocess, sys
    from pathlib import Path
    from eval.mail_preprocess import dataset, splits
    fixture=Path(__file__).parent/'fixtures/mail_preprocess/stage3.json';d=dataset.load(fixture);m=splits.make(d,42)
    path=tmp_path/'manifest.json';path.write_text(json.dumps(m))
    out=tmp_path/'existing';out.mkdir()
    cmd=[sys.executable,'-m','eval.mail_preprocess.sequence','--dataset',str(fixture),'--splits',str(path),'--ruri-model','/missing','--out',str(out),'--seed','42']
    assert subprocess.run(cmd,capture_output=True,text=True).returncode!=0
    m['seed']=True;path.write_text(json.dumps(m));out2=tmp_path/'invalid';cmd[-3]=str(out2)
    assert subprocess.run(cmd,capture_output=True,text=True).returncode!=0
    assert not out2.exists()


def test_crf_long_sequence_numerically_normalized():
    model=CRF();torch.manual_seed(42);emissions=torch.randn(300,2)*4
    probs=model.marginals(emissions)
    assert torch.isfinite(probs).all()
    assert torch.allclose(probs.sum(dim=1),torch.ones(300),atol=1e-6)
