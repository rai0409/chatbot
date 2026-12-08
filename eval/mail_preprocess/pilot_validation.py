"""Quality, fold, and leakage audit for the synthetic pilot."""
from collections import Counter
import hashlib
import unicodedata
from . import dataset, nested_oof, splits, units
from .contracts import ContractError
from .pilot_dataset import DOMAINS, HARD, duplicate_groups


def audit(data, provenance, duplicate_audit, seed=42):
    summary=dataset.validate(data); records=data['records']; prov=provenance['records']
    by_id={r['mail_id']:r for r in records}
    if len(records)!=400 or len(prov)!=400 or {p['mail_id'] for p in prov}!=set(by_id): raise ContractError('invalid pilot record count')
    domain=Counter(p['domain'] for p in prov if p['domain'] is not None);difficulty=Counter(p['difficulty'] for p in prov if p['difficulty'] is not None)
    if domain!={x:15 for x in DOMAINS} or difficulty!={x:10 for x in HARD}: raise ContractError('pilot coverage mismatch')
    prov_by_id={p['mail_id']:p for p in prov}
    assignment, pairs=duplicate_groups(records,[prov_by_id[r['mail_id']]['family'] for r in records])
    if pairs != duplicate_audit['near_pairs'] or any(r['duplicate_group_id'] != assignment[r['mail_id']] for r in records): raise ContractError('duplicate audit mismatch')
    families={p['family'] for p in prov}
    if len(families)<100: raise ContractError('insufficient independent scenario families')
    structures=Counter(s['structure'] for r in records for s in r['spans']); retention=Counter(s['retention'] for r in records for s in r['spans'])
    if set(structures)!={'CONTENT','HEADER','SIGNATURE','LEGAL_FOOTER','SOCIAL','SEPARATOR','OTHER'} or set(retention)!={'KEEP','EXCLUDE','UNKNOWN'}: raise ContractError('missing pilot labels')
    for first,second in duplicate_audit['near_pairs']:
        if by_id[first]['duplicate_group_id']!=by_id[second]['duplicate_group_id']:raise ContractError('near duplicate separated')
    manifest=splits.make(data,seed);splits.verify(data,manifest)
    ownership={mid:k for k,v in manifest['partitions'].items() for mid in v['mail_ids']}
    groups={}
    for p in prov:
        previous=groups.setdefault(p['family'],ownership[p['mail_id']])
        if previous!=ownership[p['mail_id']]:raise ContractError('scenario leakage')
    def labels(ids):
        return Counter(t['retention_target'] for r in records if r['mail_id'] in ids for t in units.targets(r,units.make_units(r['mail_id'],r['text'])) if t['retention_target'] is not None)
    partitions = {name:dict(labels(set(part['mail_ids']))) for name,part in manifest['partitions'].items()}
    folds=[]
    for outer in manifest['oof']:
        if not {'KEEP','EXCLUDE'} <= set(labels(set(outer['train_mail_ids']))): raise ContractError('outer training lacks classes')
        for inner in nested_oof.plan(manifest,outer['train_mail_ids'],seed):
            counts=labels(set(inner['train_mail_ids']))
            if not {'KEEP','EXCLUDE'}<=set(counts):raise ContractError('inner training lacks classes')
            folds.append({'outer':outer['fold'],'inner':inner['fold'],'train_labels':dict(counts)})
    normalized = Counter(hashlib.sha256(' '.join(unicodedata.normalize('NFKC',r['text']).split()).encode('utf-8')).hexdigest() for r in records)
    quality={'exact_duplicate_groups':sum(count > 1 for count in normalized.values()),'partition_target_counts':partitions,'dataset':summary,'domains':dict(domain),'difficulties':dict(difficulty),'scenario_families':len(families),'structures':dict(structures),'retention':dict(retention),'critical_mails':sum(any(s['importance']=='CRITICAL' and any(not c.isspace() for c in r['text'][s['start']:s['end']]) for s in r['spans']) for r in records),'partitions':manifest['statistics'],'inner_folds':folds,'near_pairs':len(duplicate_audit['near_pairs'])}
    return quality,manifest


def slice_metrics(data, provenance, manifest, prediction, partition):
    """Recompute per-slice raw code point action counts from complete predictions."""
    from . import metrics
    if partition == 'oof': metrics.evaluate_oof(data,manifest,prediction)
    elif partition == 'dev': metrics.evaluate(data,manifest,prediction)
    else: raise ContractError('invalid evaluation partition')
    records={r['mail_id']:r for r in data['records']};meta={p['mail_id']:p for p in provenance['records']}
    results={}
    for pred in prediction['records']:
        mid=pred['mail_id'];record=records[mid];entry=meta[mid];name=entry['domain'] or entry['difficulty'];group=results.setdefault(name,Counter({k:0 for k in ('mails','characters','review','gold_keep','body_excluded','gold_critical','critical_excluded','gold_exclude','correct_excluded','unknown_excluded')}));group['mails']+=1
        i=j=0
        while i<len(record['spans']) and j<len(pred['spans']):
            gold=record['spans'][i];estimate=pred['spans'][j];start=max(gold['start'],estimate['start']);end=min(gold['end'],estimate['end'])
            n=sum(not c.isspace() for c in record['text'][start:end]);label=gold['retention'];action=estimate['action'];group['characters']+=n
            if action=='REVIEW':group['review']+=n
            if label=='KEEP':
                group['gold_keep']+=n
                if action=='EXCLUDE':group['body_excluded']+=n
                if gold['importance']=='CRITICAL':
                    group['gold_critical']+=n
                    if action=='EXCLUDE':group['critical_excluded']+=n
            if label=='EXCLUDE':
                group['gold_exclude']+=n
                if action=='EXCLUDE':group['correct_excluded']+=n
            if label=='UNKNOWN' and action=='EXCLUDE':group['unknown_excluded']+=n
            if gold['end']==end:i+=1
            if estimate['end']==end:j+=1
    for counts in results.values():
        def ratio(n,d):return n/d if d else None
        counts['body_retention_rate']=ratio(counts['gold_keep']-counts['body_excluded'],counts['gold_keep'])
        counts['critical_retention_rate']=ratio(counts['gold_critical']-counts['critical_excluded'],counts['gold_critical'])
        counts['noise_exclusion_precision']=ratio(counts['correct_excluded'],counts['correct_excluded']+counts['body_excluded'])
        counts['noise_exclusion_recall']=ratio(counts['correct_excluded'],counts['gold_exclude'])
        counts['review_rate']=ratio(counts['review'],counts['characters'])
    return {k:dict(v) for k,v in sorted(results.items())}
