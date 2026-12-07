"""Independent sequence evaluation CLI; train/dev only, per-mail sequences."""
import argparse
import sys
from pathlib import Path
from . import comparison, dataset, embeddings, features, metrics, splits, units
from .contracts import ContractError, fingerprint, read_json, write_json


def records_for(data, ids, cache, columns):
    selected=set(ids); output=[]
    for record in sorted(data['records'],key=lambda r:r['mail_id']):
        if record['mail_id'] not in selected:continue
        rows=features.extract(record); targets=units.targets(record,[x['unit'] for x in rows]); seq=[]
        for row,label in zip(rows,targets):
            u=row['unit']; seq.append({'unit':u,'dense':[row['dense'][c] for c in columns], 'embedding':cache['UNIT'][(record['mail_id'],u['unit_index'])], 'target':label['retention_target'], 'target_info':label})
        output.append({'mail_id':record['mail_id'],'rows':seq})
    return output


def run(data,manifest,ruri_model,out,seed=42):
    dataset.require_synthetic_evaluation(data)
    from .sequence_training import CONFIG, MODELS, train

    splits.verify(data,manifest)
    if type(seed) is not int:raise ContractError('invalid seed')
    target=Path(out);target.mkdir(exist_ok=False)
    chosen=set(manifest['partitions']['train']['mail_ids']+manifest['partitions']['dev']['mail_ids'])
    extractor=embeddings.LocalRuri(ruri_model,'cpu'); cache=extractor.encode([r for r in data['records'] if r['mail_id'] in chosen]);metadata=extractor.metadata()
    example=features.extract({'mail_id':'schema','text':'x','subject':''})[0]
    columns=sorted(example['dense'])
    schema={'version':2,'dense_features':columns,'embedding_dimensions':512,'total_dimensions':512+len(columns),'label_order':['KEEP','EXCLUDE']}
    write_json(target/'feature-schema.json',schema);write_json(target/'sequence-config.json',dict(CONFIG,seed=seed));write_json(target/'ruri-model-info.json',metadata)
    plans=[(f['fold'],f['train_mail_ids'],f['validation_mail_ids']) for f in manifest['oof']]+[(None,manifest['partitions']['train']['mail_ids'],manifest['partitions']['dev']['mail_ids'])]
    overall={'dataset_sha256':fingerprint(data),'manifest_sha256':manifest['manifest_sha256'],'feature_schema_sha256':fingerprint(schema),'models':{}}
    for name in MODELS:
        oof=[];oof_probs=[];oof_labels=[];dev_probs=[];dev_labels=[];plan_log=[];failure=None
        for fold,fit_ids,eval_ids in plans:
            fit_records=records_for(data,fit_ids,cache,columns);val_records=records_for(data,eval_ids,cache,columns)
            try:
                result=train(fit_records,val_records,columns,name,seed)
            except (ContractError,RuntimeError,ValueError) as exc:
                failure={'status':'FAILED','stage':'train_or_predict','fold':fold,'exception_type':type(exc).__name__};break
            rows=[];probs=[];labels=[]
            for record,p in result['predictions']:
                for row,values in zip(record['rows'],p):
                    rows.append({'unit':row['unit'],'dense':{'non_whitespace':row['target_info']['non_whitespace']}});probs.append(values);labels.append(row['target_info'])
            pred=comparison.predictions(rows,probs,manifest,fold,eval_ids)
            p_rows=[{'mail_id':row['unit']['mail_id'],'unit_index':row['unit']['unit_index'],'p_keep':p[0],'p_exclude':p[1],**({'fold':fold} if fold is not None else {})} for row,p in zip(rows,probs)]
            plan_log.append({'fold':fold,'fit_mail_ids':fit_ids,'validation_mail_ids':eval_ids,'standardization':result['stats'],'standardization_sha256':result['stats_sha256'],'parameter_sha256':result['parameter_sha256'],'loss':result['loss'],'train_seconds':result['train_seconds'],'inference_seconds':result['inference_seconds']})
            if fold is None:dev_pred=pred;dev_probs=p_rows;dev_labels=labels
            else:oof.extend(pred.values());oof_probs.extend(p_rows);oof_labels.extend(labels)
        if failure:
            overall['models'][name]=failure;continue
        oof_pred={'dataset_sha256':overall['dataset_sha256'],'manifest_sha256':overall['manifest_sha256'],'records':oof}
        dev_pred={'dataset_sha256':overall['dataset_sha256'],'manifest_sha256':overall['manifest_sha256'],'records':list(dev_pred.values())}
        overall['models'][name]={'status':'PASS','oof':metrics.evaluate_oof(data,manifest,oof_pred),'dev':metrics.evaluate(data,manifest,dev_pred),'oof_probability':comparison._probability_metrics(oof_labels,[[x['p_keep'],x['p_exclude']] for x in oof_probs]),'dev_probability':comparison._probability_metrics(dev_labels,[[x['p_keep'],x['p_exclude']] for x in dev_probs]),'oof_train_seconds':sum(x['train_seconds'] for x in plan_log if x['fold'] is not None),'oof_inference_seconds':sum(x['inference_seconds'] for x in plan_log if x['fold'] is not None),'dev_train_seconds':plan_log[-1]['train_seconds'],'dev_inference_seconds':plan_log[-1]['inference_seconds']}
        for suffix,value in [('oof.json',oof_pred),('dev.json',dev_pred),('oof-probabilities.json',oof_probs),('dev-probabilities.json',dev_probs),('folds.json',plan_log)]:write_json(target/(name+'-'+suffix),value)
    linear=overall['models'].get('sequence_linear',{})
    if linear.get('status')=='PASS':
        for name,item in overall['models'].items():
            if item.get('status')!='PASS': continue
            item['delta_vs_linear']={}
            for partition in ('oof','dev'):
                a=item[partition]['overall'];b=linear[partition]['overall']
                item['delta_vs_linear'][partition]={key:(a[key]-b[key] if a[key] is not None and b[key] is not None else None) for key in ('body_retention_rate','searchable_body_rate','critical_excluded','review_rate')}
    overall['overall_status']='PASS' if all(x['status']=='PASS' for x in overall['models'].values()) else 'FAILED'
    write_json(target/'sequence-comparison-report.json',overall)
    return overall


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--dataset',required=True);parser.add_argument('--splits',required=True);parser.add_argument('--ruri-model',required=True);parser.add_argument('--out',required=True);parser.add_argument('--seed',type=int,default=42);args=parser.parse_args()
    try:
        result=run(dataset.load(args.dataset),read_json(args.splits),args.ruri_model,args.out,args.seed)
        return 0 if result['overall_status']=='PASS' else 1
    except (ContractError,OSError,ValueError,RuntimeError,ImportError) as exc:
        message = dataset.EVALUATION_DENIED if str(exc) == dataset.EVALUATION_DENIED else type(exc).__name__
        print('error: ' + message, file=sys.stderr)
        return 1

if __name__=='__main__':sys.exit(main())
