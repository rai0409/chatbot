"""Fold-local dense standardization and deterministic per-mail training."""
import time
import numpy as np
import torch
from .contracts import ContractError, fingerprint
from .sequence_models import SequenceModel

CONFIG={'epochs':40,'learning_rate':0.001,'weight_decay':0.01,'gradient_clip':1.0,'hidden_size':64,'device':'cpu'}
MODELS={'sequence_linear':(False,False),'sequence_linear_crf':(False,True),'sequence_bigru':(True,False),'sequence_bigru_crf':(True,True)}


def standardize_fit(records, columns):
    values=np.asarray([row['dense'] for r in records for row in r['rows']],dtype=float)
    if not len(values): raise ContractError('no training units')
    if values.shape[1]!=len(columns) or not np.isfinite(values).all(): raise ContractError('invalid dense features')
    mean=values.mean(axis=0); scale=values.std(axis=0);scale[scale==0]=1
    result={'columns':columns,'mean':mean.tolist(),'scale':scale.tolist()}
    return result


def matrices(records, stats):
    result=[]
    for r in records:
        values=[];labels=[]
        for row in r['rows']:
            dense=(np.asarray(row['dense'])-np.asarray(stats['mean']))/np.asarray(stats['scale'])
            v=np.concatenate((row['embedding'],dense))
            if v.shape!=(512+len(stats['columns']),) or not np.isfinite(v).all(): raise ContractError('invalid sequence input')
            values.append(v);labels.append({'KEEP':0,'EXCLUDE':1}.get(row['target'],-1))
        result.append((r,torch.tensor(np.asarray(values),dtype=torch.float32) if values else torch.empty((0,512+len(stats['columns']))),torch.tensor(labels,dtype=torch.long)))
    return result


def train(train_records, eval_records, columns, name, seed):
    if name not in MODELS: raise ContractError('unknown sequence model')
    stats=standardize_fit(train_records,columns); train_rows=matrices(train_records,stats); eval_rows=matrices(eval_records,stats)
    classes={int(x) for _,_,ys in train_rows for x in ys.tolist() if x>=0}
    if classes!={0,1}:raise ContractError('training requires KEEP and EXCLUDE')
    torch.manual_seed(seed);torch.set_num_threads(1)
    model=SequenceModel(512+len(columns),*MODELS[name]);optimizer=torch.optim.AdamW(model.parameters(),lr=.001,weight_decay=.01)
    history=[];start=time.perf_counter();model.train()
    for _ in range(CONFIG['epochs']):
        total=0.0
        for _,x,y in train_rows:
            if not len(y) or not bool((y>=0).any()):continue
            optimizer.zero_grad();loss=model.loss(x,y)
            if not torch.isfinite(loss):raise ContractError('non-finite training loss')
            loss.backward();torch.nn.utils.clip_grad_norm_(model.parameters(),1.0);optimizer.step();total+=float(loss.detach())
        history.append(total)
    train_time=time.perf_counter()-start;model.eval();predictions=[];begin=time.perf_counter()
    with torch.no_grad():
        for record,x,_ in eval_rows:
            probs=model.probabilities(x).tolist() if len(x) else []
            if any(len(p)!=2 or not all(np.isfinite(v) and 0<=v<=1 for v in p) or abs(sum(p)-1)>1e-5 for p in probs):raise ContractError('invalid sequence probability')
            predictions.append((record,probs))
    state={k:v.detach().tolist() for k,v in model.state_dict().items()}
    return {'stats':stats,'stats_sha256':fingerprint(stats),'parameter_sha256':fingerprint(state),'loss':history,'train_seconds':train_time,'inference_seconds':time.perf_counter()-begin,'predictions':predictions}
