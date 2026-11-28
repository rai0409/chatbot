"""Nested cross-validation and dev-only comparison on raw mail units."""
import math
import time
from pathlib import Path
from . import backends, baselines, frequency, metrics, nested_oof, splits, training
from .contracts import ContractError, fingerprint, write_json


def action(p):
    if not math.isfinite(p) or not 0 <= p <= 1: raise ContractError('invalid probability')
    return 'EXCLUDE' if p >= .9 else 'KEEP' if p <= .1 else 'REVIEW'


def predictions(rows, probs, manifest, fold=None, expected_ids=None):
    if len(rows) != len(probs): raise ContractError('prediction count mismatch')
    grouped = {mid: {'mail_id': mid, 'spans': []} for mid in (expected_ids or [])}
    if fold is not None:
        for item in grouped.values(): item['fold'] = fold
    for row, pair in zip(rows, probs):
        if len(pair) != 2 or any(not math.isfinite(p) or not 0 <= p <= 1 for p in pair) or abs(sum(pair)-1) > 1e-6:
            raise ContractError('invalid probabilities')
        u = row['unit']; mid = u['mail_id']
        item = grouped.setdefault(mid, {'mail_id': mid, 'spans': []})
        if fold is not None: item['fold'] = fold
        item['spans'].append({'start': u['start'], 'end': u['end'], 'action': 'KEEP' if row['dense']['non_whitespace'] == 0 else action(pair[1])})
    return grouped


def _probability_metrics(labels, probs):
    losses = []; briers = []
    for label, pair in zip(labels, probs):
        target = label['retention_target']
        if target not in ('KEEP', 'EXCLUDE'): continue
        y = int(target == 'EXCLUDE'); p = pair[1]
        p = min(max(p, 1e-15), 1-1e-15)
        losses.append(-(y*math.log(p)+(1-y)*math.log(1-p))); briers.append((pair[1]-y)**2)
    return {'log_loss': sum(losses)/len(losses) if losses else None, 'brier': sum(briers)/len(briers) if briers else None, 'known_units': len(losses)}


def _train_and_predict(data, manifest, train_ids, evaluation_ids, seed, enabled):
    import numpy as np
    by = {r['mail_id']: r for r in data['records']}; train_records = [by[x] for x in train_ids]; eval_records = [by[x] for x in evaluation_ids]
    component_for = {mid: cid for cid, ids in manifest['components'].items() for mid in ids}
    plan = nested_oof.plan(manifest, train_ids, seed); oof = {}; inner_fits = []
    for fold in plan:
        rs = [by[x] for x in fold['train_mail_ids']]; vs = [by[x] for x in fold['validation_mail_ids']]
        fm = frequency.fit(rs); tr, labels = training.rows_for(rs, fm); va, _ = training.rows_for(vs, fm)
        clf, _ = training.fit_lr(tr, labels, fm['schema'], seed); matrix, _ = training.sparse_matrix(va, fm['schema']); probs = training.probabilities(clf, matrix)
        for row, prob in zip(va, probs):
            u = row['unit']; key = (u['mail_id'], u['unit_index'])
            if key in oof: raise ContractError('duplicate inner prediction')
            oof[key] = prob
        inner_fits.append({'fold': fold['fold'], 'fit_mail_ids': fold['train_mail_ids'], 'validation_mail_ids': fold['validation_mail_ids'], 'statistics_sha256': fm['statistics_sha256'], 'schema_sha256': fm['schema_sha256']})
    model = frequency.fit(train_records); train_rows, labels = training.rows_for(train_records, model); eval_rows, eval_labels = training.rows_for(eval_records, model)
    if set(oof) != {(r['unit']['mail_id'], r['unit']['unit_index']) for r in train_rows}: raise ContractError('incomplete inner predictions')
    started = time.perf_counter(); lr, offsets = training.fit_lr(train_rows, labels, model['schema'], seed); lr_train = time.perf_counter() - started
    eval_sparse, _ = training.sparse_matrix(eval_rows, model['schema']); started = time.perf_counter(); lr_probs = training.probabilities(lr, eval_sparse); lr_infer = time.perf_counter() - started
    leaveout = training.exclude_component_frequency(train_records, component_for)
    for row in train_rows:
        u = row['unit']; row['frequency'] = leaveout[u['mail_id']][u['unit_index']]
    num, names = training.numeric(train_rows, model['schema']); eval_num, _ = training.numeric(eval_rows, model['schema']); indices = training.supervised(labels)
    y = [int(labels[i]['retention_target'] == 'EXCLUDE') for i in indices]
    if set(y) != {0, 1}: raise ContractError('training requires KEEP and EXCLUDE')
    outputs = {'char_lr': lr_probs}; meta = {'char_lr': {'estimator': type(lr).__module__+'.'+type(lr).__name__, 'params': lr.get_params(), 'train_seconds': lr_train, 'inference_seconds': lr_infer, 'feature_dimensions': eval_sparse.shape[1], 'units': len(eval_rows), 'library_version': backends.available('hgb')}}
    for name in enabled:
        for use_lr in (False, True):
            key = name + ('_stacked' if use_lr else '_numeric'); classifier = backends.make(name, seed)
            x = [v + (oof[(row['unit']['mail_id'],row['unit']['unit_index'])] if use_lr else []) for row, v in zip(train_rows, num)]
            xx = [v + (p if use_lr else []) for v, p in zip(eval_num, lr_probs)]
            started = time.perf_counter(); classifier.fit(np.asarray([x[i] for i in indices]), np.asarray(y)); train_time = time.perf_counter()-started
            started = time.perf_counter(); outputs[key] = training.probabilities(classifier, np.asarray(xx)); infer_time = time.perf_counter()-started
            meta[key] = {'library_version': backends.available(name), 'estimator': type(classifier).__module__+'.'+type(classifier).__name__, 'params': classifier.get_params(), 'train_seconds': train_time, 'inference_seconds': infer_time, 'feature_dimensions': len(names) + (2 if use_lr else 0)}
    return {'outputs': outputs, 'rows': eval_rows, 'labels': eval_labels, 'inner_fits': inner_fits, 'schema': model['schema'], 'statistics_sha256': model['statistics_sha256'], 'offsets': offsets, 'models': meta}


def run(data, manifest, out, seed=42, selected=None):
    splits.verify(data, manifest)
    if type(seed) is not int: raise ContractError('invalid seed')
    names = list(backends.NAMES if selected is None else selected)
    if any(n not in backends.NAMES for n in names) or len(set(names)) != len(names): raise ContractError('unknown backend')
    enabled = [n for n in names if backends.available(n) is not None]
    unavailable = {n: 'DEPENDENCY_UNAVAILABLE' for n in names if n not in enabled}
    root = Path(out); root.mkdir(exist_ok=False)
    history = []; oof = {}; all_labels = {}; all_probs = {}; oof_units = {}
    for fold in manifest['oof']:
        result = _train_and_predict(data, manifest, fold['train_mail_ids'], fold['validation_mail_ids'], seed, enabled)
        history.append({'outer_fold': fold['fold'], 'fit_mail_ids': fold['train_mail_ids'], 'validation_mail_ids': fold['validation_mail_ids'], 'inner_fits': result['inner_fits'], 'schema_sha256': fingerprint(result['schema']), 'statistics_sha256': result['statistics_sha256'], 'offsets': result['offsets'], 'models': result['models']})
        for name, probs in result['outputs'].items():
            outrows = predictions(result['rows'], probs, manifest, fold['fold'], fold['validation_mail_ids'])
            if set(outrows) & set(oof.get(name, {})): raise ContractError('duplicate OOF predictions')
            oof.setdefault(name, {}).update(outrows); all_labels.setdefault(name, []).extend(result['labels']); all_probs.setdefault(name, []).extend(probs); oof_units.setdefault(name, []).extend([{'mail_id': row['unit']['mail_id'], 'unit_index': row['unit']['unit_index'], 'fold': fold['fold'], 'p_keep': pair[0], 'p_exclude': pair[1]} for row, pair in zip(result['rows'], probs)])
    train_ids = manifest['partitions']['train']['mail_ids']; dev_ids = manifest['partitions']['dev']['mail_ids']; dev = _train_and_predict(data, manifest, train_ids, dev_ids, seed, enabled)
    history.append({'outer_fold': None, 'fit_mail_ids': train_ids, 'validation_mail_ids': dev_ids, 'inner_fits': dev['inner_fits'], 'schema_sha256': fingerprint(dev['schema']), 'statistics_sha256': dev['statistics_sha256'], 'offsets': dev['offsets'], 'models': dev['models']})
    report = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'seed': seed, 'device': 'cpu', 'ruri': 'MODEL_UNAVAILABLE', 'unavailable': unavailable, 'models': {}}
    for name, probs in dev['outputs'].items():
        oof_pred = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'records': list(oof[name].values())}
        dev_pred = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'records': list(predictions(dev['rows'], probs, manifest, expected_ids=dev_ids).values())}
        report['models'][name] = {'oof': metrics.evaluate_oof(data, manifest, oof_pred), 'dev': metrics.evaluate(data, manifest, dev_pred), 'oof_probability': _probability_metrics(all_labels[name], all_probs[name]), 'dev_probability': _probability_metrics(dev['labels'], probs)}
        write_json(root / (name+'-oof.json'), oof_pred); write_json(root / (name+'-dev.json'), dev_pred)
        write_json(root / (name+'-oof-probabilities.json'), oof_units[name])
        write_json(root / (name+'-dev-probabilities.json'), [{'mail_id': row['unit']['mail_id'], 'unit_index': row['unit']['unit_index'], 'p_keep': pair[0], 'p_exclude': pair[1]} for row, pair in zip(dev['rows'], probs)])
    for name in ('KEEP_ALL', 'CONSERVATIVE_SEPARATOR'):
        report['models'][name] = {'dev': metrics.evaluate(data, manifest, baselines.predict(data, manifest, name))}
    write_json(root / 'nested-plan.json', history); write_json(root / 'schema.json', dev['schema']); write_json(root / 'comparison-report.json', report)
