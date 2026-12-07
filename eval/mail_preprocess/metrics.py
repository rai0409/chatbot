"""Character-level evaluation over intersections of raw spans."""
from collections import Counter
from .contracts import ACTIONS, ContractError, canonical, covering
from . import dataset, splits

def validate_predictions(data, manifest, predictions):
    splits.verify(data, manifest)
    return _validate_predictions(data, manifest, predictions, manifest['partitions']['dev']['mail_ids'])


def _validate_predictions(data, manifest, predictions, expected_ids):
    canonical(predictions)
    if not isinstance(predictions, dict) or predictions.get('dataset_sha256') != manifest['dataset_sha256'] or predictions.get('manifest_sha256') != manifest['manifest_sha256'] or not isinstance(predictions.get('records'), list):
        raise ContractError('prediction fingerprint or format mismatch')
    by_id = {r['mail_id']: r for r in data['records']}
    expected = set(expected_ids)
    result = {}
    for p in predictions['records']:
        if not isinstance(p, dict) or not isinstance(p.get('mail_id'), str) or p['mail_id'] not in expected or p['mail_id'] in result or 'spans' not in p:
            raise ContractError('invalid, duplicate or out-of-scope prediction mail_id')
        def check(s):
            if not isinstance(s.get('action'), str) or s['action'] not in ACTIONS:
                raise ContractError('invalid prediction action')
        covering(p['spans'], by_id[p['mail_id']]['text'], check)
        result[p['mail_id']] = p['spans']
    if set(result) != expected:
        raise ContractError('missing prediction mail_id')
    return result

def evaluate(data, manifest, predictions):
    dataset.require_synthetic_evaluation(data)
    preds = validate_predictions(data, manifest, predictions)
    return _evaluate(data, manifest, preds, 'dev')


def evaluate_oof(data, manifest, predictions):
    dataset.require_synthetic_evaluation(data)
    splits.verify(data, manifest)
    if not isinstance(predictions, dict) or not isinstance(predictions.get('records'), list):
        raise ContractError('invalid OOF predictions')
    fold_by_id = {mid: fold['fold'] for fold in manifest['oof'] for mid in fold['validation_mail_ids']}
    for record in predictions['records']:
        if not isinstance(record, dict) or record.get('mail_id') not in fold_by_id or type(record.get('fold')) is not int or record['fold'] != fold_by_id[record['mail_id']]:
            raise ContractError('invalid OOF provenance')
    preds = _validate_predictions(data, manifest, predictions, manifest['partitions']['train']['mail_ids'])
    return _evaluate(data, manifest, preds, 'oof')


def _evaluate(data, manifest, preds, partition):
    by_id = {r['mail_id']: r for r in data['records']}
    component = {mid: cid for cid, ids in manifest['components'].items() for mid in ids}
    per_mail = {}
    def finish(c):
        def ratio(a, b):
            return a / b if b else None
        keep, exclude = c['gold_keep'], c['gold_exclude']
        c['body_retention_rate'] = ratio(keep - c['body_excluded'], keep)
        c['noise_exclusion_precision'] = ratio(c['correct_excluded'], c['body_excluded'] + c['correct_excluded'])
        c['noise_exclusion_recall'] = ratio(c['correct_excluded'], exclude)
        c['review_rate'] = ratio(c['review'], c['evaluated_characters'])
        c['searchable_body_rate'] = ratio(c['body_kept'], keep)
        return dict(c)
    keys = ('mails', 'evaluated_characters', 'gold_keep', 'gold_exclude', 'gold_unknown', 'body_excluded', 'critical_excluded', 'body_kept', 'correct_excluded', 'unknown_excluded', 'review', 'body_excluded_mails', 'critical_excluded_mails', 'unknown_mails', 'unknown_excluded_mails')
    totals = Counter({k: 0 for k in keys})
    by_component = {}
    structures = {}
    for mid, spans in preds.items():
        r = by_id[mid]
        counts = Counter({k: 0 for k in keys})
        counts['mails'] = 1
        i = j = 0
        while i < len(r['spans']) and j < len(spans):
            gold, pred = r['spans'][i], spans[j]
            start, end = max(gold['start'], pred['start']), min(gold['end'], pred['end'])
            n = sum(not ch.isspace() for ch in r['text'][start:end])
            action, retention = pred['action'], gold['retention']
            counts['evaluated_characters'] += n
            counts['gold_' + retention.lower()] += n
            if action == 'REVIEW': counts['review'] += n
            if retention == 'KEEP' and action == 'EXCLUDE':
                counts['body_excluded'] += n
                if gold['importance'] == 'CRITICAL': counts['critical_excluded'] += n
            if retention == 'KEEP' and action == 'KEEP': counts['body_kept'] += n
            if retention == 'EXCLUDE' and action == 'EXCLUDE': counts['correct_excluded'] += n
            if retention == 'UNKNOWN' and action == 'EXCLUDE': counts['unknown_excluded'] += n
            sc = structures.setdefault(gold['structure'], Counter())
            sc['characters'] += n
            sc['action_' + action.lower()] += n
            if retention == 'KEEP' and action == 'EXCLUDE': sc['body_excluded'] += n
            if gold['end'] == end: i += 1
            if pred['end'] == end: j += 1
        counts['body_excluded_mails'] = int(counts['body_excluded'] > 0)
        counts['critical_excluded_mails'] = int(counts['critical_excluded'] > 0)
        counts['unknown_mails'] = int(counts['gold_unknown'] > 0)
        counts['unknown_excluded_mails'] = int(counts['unknown_excluded'] > 0)
        totals.update(counts)
        by_component.setdefault(component[mid], Counter()).update(counts)
        per_mail[mid] = finish(counts.copy())
    return {'dataset_sha256': manifest['dataset_sha256'], 'manifest_sha256': manifest['manifest_sha256'], 'partition': partition, 'overall': finish(totals), 'by_mail': per_mail, 'by_component': {k: finish(v) for k, v in by_component.items()}, 'by_structure': {k: dict(v) for k, v in structures.items()}}
