"""Train-fold OOF and train-to-dev comparison on raw mail units."""
import math
import time
from pathlib import Path
from . import dataset, backends, baselines, embeddings, frequency, metrics, nested_oof, splits, training
from .contracts import ContractError, fingerprint, write_json


def report_params(value):
    if isinstance(value, float) and not math.isfinite(value):
        return {'type': 'float', 'value': 'NaN' if math.isnan(value) else ('Infinity' if value > 0 else '-Infinity')}
    if isinstance(value, dict): return {k: report_params(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [report_params(v) for v in value]
    return value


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


def _train_and_predict(data, manifest, train_ids, evaluation_ids, seed, enabled, embedding_cache=None):
    import numpy as np
    by = {r['mail_id']: r for r in data['records']}; train_records = [by[x] for x in train_ids]; eval_records = [by[x] for x in evaluation_ids]
    component_for = {mid: cid for cid, ids in manifest['components'].items() for mid in ids}
    oof = {}; inner_fits = []; embedding_oof = {}; convergence = {}; head_failures = {}; char_failure = None
    try:
        plan = nested_oof.plan(manifest, train_ids, seed)
    except ContractError as exc:
        if str(exc) != 'insufficient inner components': raise
        plan = []; char_failure = {'status': 'INSUFFICIENT_TRAINING_DATA', 'stage': 'inner_split', 'exception_type': type(exc).__name__}
        if embedding_cache is not None:
            for mode in ('unit', 'context'):
                for kind in ('lr', 'mlp'): head_failures['ruri_'+mode+'_'+kind] = dict(char_failure)
    for fold in plan:
        rs = [by[x] for x in fold['train_mail_ids']]; vs = [by[x] for x in fold['validation_mail_ids']]
        fm = frequency.fit(rs); tr, labels = training.rows_for(rs, fm); va, _ = training.rows_for(vs, fm)
        if char_failure is None:
            try:
                clf, _ = training.fit_lr(tr, labels, fm['schema'], seed)
            except ContractError as exc:
                if str(exc) not in ('training requires KEEP and EXCLUDE', 'empty vocabulary'): raise
                char_failure = {'status': 'INSUFFICIENT_TRAINING_DATA', 'stage': 'inner_fit', 'exception_type': type(exc).__name__}
            except (ValueError, RuntimeError, OSError) as exc:
                char_failure = {'status': 'FAILED', 'stage': 'inner_fit', 'exception_type': type(exc).__name__}
            else:
                matrix, _ = training.sparse_matrix(va, fm['schema'])
                try:
                    probs = training.probabilities(clf, matrix)
                except ContractError:
                    raise
                except (ValueError, RuntimeError, OSError) as exc:
                    char_failure = {'status': 'FAILED', 'stage': 'inner_predict', 'exception_type': type(exc).__name__}
                else:
                    for row, prob in zip(va, probs):
                        u = row['unit']; key = (u['mail_id'], u['unit_index'])
                        if key in oof: raise ContractError('duplicate inner prediction')
                        oof[key] = prob
        if embedding_cache is not None:
            for mode in ('UNIT', 'CONTEXT'):
                vector_train = np.asarray([embedding_cache[mode][(r['unit']['mail_id'], r['unit']['unit_index'])] for r in tr])
                vector_val = np.asarray([embedding_cache[mode][(r['unit']['mail_id'], r['unit']['unit_index'])] for r in va])
                for kind in ('lr', 'mlp'):
                    key = 'ruri_'+mode.lower()+'_'+kind
                    if key in head_failures: continue
                    try:
                        head, warned = training.fit_embedding(vector_train, labels, kind, seed)
                    except ContractError as exc:
                        if str(exc) != 'training requires KEEP and EXCLUDE': raise
                        head_failures[key] = {'status': 'INSUFFICIENT_TRAINING_DATA', 'stage': 'inner_fit', 'exception_type': type(exc).__name__}
                        continue
                    except (ValueError, RuntimeError, OSError) as exc:
                        head_failures[key] = {'status': 'FAILED', 'stage': 'inner_fit', 'exception_type': type(exc).__name__}
                        continue
                    convergence[key] = convergence.get(key, False) or warned
                    try:
                        inner_probs = training.probabilities(head, vector_val)
                    except ContractError:
                        raise
                    except (ValueError, RuntimeError, OSError) as exc:
                        head_failures[key] = {'status': 'FAILED', 'stage': 'inner_predict', 'exception_type': type(exc).__name__}
                        continue
                    for row, prob in zip(va, inner_probs):
                        k = (row['unit']['mail_id'], row['unit']['unit_index'])
                        if k in embedding_oof.setdefault(key, {}): raise ContractError('duplicate embedding OOF')
                        embedding_oof[key][k] = prob
        inner_fits.append({'fold': fold['fold'], 'fit_mail_ids': fold['train_mail_ids'], 'validation_mail_ids': fold['validation_mail_ids'], 'statistics_sha256': fm['statistics_sha256'], 'schema_sha256': fm['schema_sha256']})
    model = frequency.fit(train_records); train_rows, labels = training.rows_for(train_records, model); eval_rows, eval_labels = training.rows_for(eval_records, model)
    expected_keys = {(r['unit']['mail_id'], r['unit']['unit_index']) for r in train_rows}
    if char_failure is None and set(oof) != expected_keys: raise ContractError('incomplete inner predictions')
    eval_sparse, offsets = training.sparse_matrix(eval_rows, model['schema']); lr_probs = None; meta = {}; outputs = {}
    if char_failure is None:
        try:
            started = time.perf_counter(); lr, _ = training.fit_lr(train_rows, labels, model['schema'], seed); lr_train = time.perf_counter() - started
        except ContractError as exc:
            if str(exc) not in ('training requires KEEP and EXCLUDE', 'empty vocabulary'): raise
            char_failure = {'status': 'INSUFFICIENT_TRAINING_DATA', 'stage': 'outer_fit', 'exception_type': type(exc).__name__}
        except (ValueError, RuntimeError, OSError) as exc:
            char_failure = {'status': 'FAILED', 'stage': 'outer_fit', 'exception_type': type(exc).__name__}
        else:
            try:
                started = time.perf_counter(); lr_probs = training.probabilities(lr, eval_sparse); lr_infer = time.perf_counter() - started
            except ContractError:
                raise
            except (ValueError, RuntimeError, OSError) as exc:
                char_failure = {'status': 'FAILED', 'stage': 'outer_predict', 'exception_type': type(exc).__name__}
            else:
                outputs['char_lr'] = lr_probs
                meta['char_lr'] = {'estimator': type(lr).__module__+'.'+type(lr).__name__, 'params': report_params(lr.get_params()), 'train_seconds': lr_train, 'inference_seconds': lr_infer, 'feature_dimensions': eval_sparse.shape[1], 'units': len(eval_rows), 'library_version': backends.available('hgb')}
    if char_failure is not None: meta['char_lr'] = char_failure
    leaveout = training.exclude_component_frequency(train_records, component_for)
    for row in train_rows:
        u = row['unit']; row['frequency'] = leaveout[u['mail_id']][u['unit_index']]
    indices = training.supervised(labels)
    y = [int(labels[i]['retention_target'] == 'EXCLUDE') for i in indices]
    insufficient_outer = set(y) != {0, 1}
    if embedding_cache is not None:
        for mode in ('UNIT', 'CONTEXT'):
            vector_train = np.asarray([embedding_cache[mode][(r['unit']['mail_id'], r['unit']['unit_index'])] for r in train_rows])
            vector_eval = np.asarray([embedding_cache[mode][(r['unit']['mail_id'], r['unit']['unit_index'])] for r in eval_rows])
            for kind in ('lr', 'mlp'):
                key = 'ruri_'+mode.lower()+'_'+kind
                if key in head_failures:
                    meta[key] = head_failures[key]
                    continue
                if set(embedding_oof[key]) != expected_keys: raise ContractError('incomplete embedding OOF')
                try:
                    started = time.perf_counter(); head, warned = training.fit_embedding(vector_train, labels, kind, seed); train_time = time.perf_counter()-started
                except ContractError as exc:
                    if str(exc) != 'training requires KEEP and EXCLUDE': raise
                    head_failures[key] = {'status': 'INSUFFICIENT_TRAINING_DATA', 'stage': 'outer_fit', 'exception_type': type(exc).__name__}
                    meta[key] = head_failures[key]
                    continue
                except (ValueError, RuntimeError, OSError) as exc:
                    head_failures[key] = {'status': 'FAILED', 'stage': 'outer_fit', 'exception_type': type(exc).__name__}
                    meta[key] = head_failures[key]
                    continue
                try:
                    started = time.perf_counter(); outputs[key] = training.probabilities(head, vector_eval); infer_time = time.perf_counter()-started
                except ContractError:
                    raise
                except (ValueError, RuntimeError, OSError) as exc:
                    head_failures[key] = {'status': 'FAILED', 'stage': 'outer_predict', 'exception_type': type(exc).__name__}
                    meta[key] = head_failures[key]
                    continue
                meta[key] = {'estimator': type(head).__module__+'.'+type(head).__name__, 'params': report_params(head.get_params()), 'convergence_warning': convergence[key] or warned, 'train_seconds': train_time, 'inference_seconds': infer_time, 'feature_dimensions': 512, 'units': len(eval_rows), 'training_units': len(indices)}
    for name in enabled:
        configs = [('numeric', True, False, False), ('numeric_no_frequency', False, False, False), ('stacked', True, True, False)]
        if embedding_cache is not None: configs += [('ruri_stacked', True, False, True), ('combined_stacked', True, True, True)]
        for suffix, use_frequency, use_lr, use_ruri in configs:
            key = name + '_' + suffix
            if insufficient_outer:
                meta[key] = {'status': 'INSUFFICIENT_TRAINING_DATA', 'stage': 'outer_fit', 'exception_type': 'InsufficientClasses'}
                continue
            if use_lr and char_failure is not None:
                meta[key] = dict(char_failure, stage='dependency', dependency='char_lr')
                continue
            if use_ruri and 'ruri_context_lr' in head_failures:
                meta[key] = dict(head_failures['ruri_context_lr'], stage='dependency')
                continue
            base, colnames = training.numeric(train_rows, model['schema'], use_frequency); base_eval, _ = training.numeric(eval_rows, model['schema'], use_frequency)
            x = [v + (oof[(row['unit']['mail_id'],row['unit']['unit_index'])] if use_lr else []) + (embedding_oof['ruri_context_lr'][(row['unit']['mail_id'],row['unit']['unit_index'])] if use_ruri else []) for row, v in zip(train_rows, base)]
            xx = [v + (lr_probs[i] if use_lr else []) + (outputs['ruri_context_lr'][i] if use_ruri else []) for i,v in enumerate(base_eval)]
            try:
                classifier = backends.make(name, seed)
                started = time.perf_counter(); classifier.fit(np.asarray([x[i] for i in indices]), np.asarray(y)); train_time = time.perf_counter()-started
            except ContractError:
                raise
            except backends.exceptions(name) as exc:
                meta[key] = {'status': 'FAILED', 'stage': 'fit', 'exception_type': type(exc).__name__}
                continue
            try:
                started = time.perf_counter(); outputs[key] = training.probabilities(classifier, np.asarray(xx)); infer_time = time.perf_counter()-started
            except ContractError:
                raise
            except backends.exceptions(name) as exc:
                meta[key] = {'status': 'FAILED', 'stage': 'predict', 'exception_type': type(exc).__name__}
                continue
            meta[key] = {'library_version': backends.available(name), 'estimator': type(classifier).__module__+'.'+type(classifier).__name__, 'params': report_params(classifier.get_params()), 'train_seconds': train_time, 'inference_seconds': infer_time, 'feature_dimensions': len(colnames) + (2 if use_lr else 0) + (2 if use_ruri else 0), 'feature_columns': colnames + (['char_p_keep','char_p_exclude'] if use_lr else []) + (['ruri_p_keep','ruri_p_exclude'] if use_ruri else []), 'training_units': len(indices), 'units': len(eval_rows)}
    return {'outputs': outputs, 'rows': eval_rows, 'labels': eval_labels, 'inner_fits': inner_fits, 'schema': model['schema'], 'statistics_sha256': model['statistics_sha256'], 'offsets': offsets, 'models': meta}


def run(data, manifest, out, seed=42, selected=None, ruri_model=None, ruri_device='cpu'):
    dataset.require_synthetic_evaluation(data)
    splits.verify(data, manifest)
    if type(seed) is not int: raise ContractError('invalid seed')
    names = list(backends.NAMES if selected is None else selected)
    if any(n not in backends.NAMES for n in names) or len(set(names)) != len(names): raise ContractError('unknown backend')
    probes = {n: backends.probe(n) for n in names}
    enabled = [n for n in names if probes[n]['status'] == 'PASS']
    backend_failures = {n: probes[n] for n in names if probes[n]['status'] != 'PASS'}
    unavailable = {n: details['status'] for n,details in backend_failures.items()}
    root = Path(out); root.mkdir(exist_ok=False)
    embedding_cache = None; ruri_status = 'NOT_REQUESTED'; ruri_error = {}
    if ruri_model is not None:
        if not Path(ruri_model).is_dir():
            ruri_status = 'MODEL_UNAVAILABLE'; ruri_error = {'stage': 'load', 'exception_type': 'FileNotFoundError'}
        else:
            try:
                extractor = embeddings.LocalRuri(ruri_model, ruri_device)
            except (ImportError, OSError, RuntimeError) as exc:
                ruri_status = 'DEPENDENCY_UNAVAILABLE' if isinstance(exc, ImportError) else 'MODEL_UNAVAILABLE' if isinstance(exc, OSError) else 'FAILED'
                ruri_error = {'stage': 'load', 'exception_type': type(exc).__name__}
            else:
                selected_ids = set(manifest['partitions']['train']['mail_ids'] + manifest['partitions']['dev']['mail_ids'])
                try:
                    embedding_cache = extractor.encode([r for r in data['records'] if r['mail_id'] in selected_ids]); ruri_status = 'PASS'
                except ContractError:
                    raise
                except (OSError, RuntimeError, ValueError) as exc:
                    ruri_status = 'FAILED'; ruri_error = {'stage': 'encode', 'exception_type': type(exc).__name__}
    history = []; oof = {}; all_labels = {}; all_probs = {}; oof_units = {}
    for fold in manifest['oof']:
        result = _train_and_predict(data, manifest, fold['train_mail_ids'], fold['validation_mail_ids'], seed, enabled, embedding_cache)
        history.append({'outer_fold': fold['fold'], 'fit_mail_ids': fold['train_mail_ids'], 'validation_mail_ids': fold['validation_mail_ids'], 'inner_fits': result['inner_fits'], 'schema_sha256': fingerprint(result['schema']), 'statistics_sha256': result['statistics_sha256'], 'offsets': result['offsets'], 'models': result['models']})
        for name, probs in result['outputs'].items():
            outrows = predictions(result['rows'], probs, manifest, fold['fold'], fold['validation_mail_ids'])
            if set(outrows) & set(oof.get(name, {})): raise ContractError('duplicate OOF predictions')
            oof.setdefault(name, {}).update(outrows); all_labels.setdefault(name, []).extend(result['labels']); all_probs.setdefault(name, []).extend(probs); oof_units.setdefault(name, []).extend([{'mail_id': row['unit']['mail_id'], 'unit_index': row['unit']['unit_index'], 'fold': fold['fold'], 'p_keep': pair[0], 'p_exclude': pair[1]} for row, pair in zip(result['rows'], probs)])
    train_ids = manifest['partitions']['train']['mail_ids']; dev_ids = manifest['partitions']['dev']['mail_ids']; dev = _train_and_predict(data, manifest, train_ids, dev_ids, seed, enabled, embedding_cache)
    history.append({'outer_fold': None, 'fit_mail_ids': train_ids, 'validation_mail_ids': dev_ids, 'inner_fits': dev['inner_fits'], 'schema_sha256': fingerprint(dev['schema']), 'statistics_sha256': dev['statistics_sha256'], 'offsets': dev['offsets'], 'models': dev['models']})
    report = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'seed': seed, 'device': 'cpu', 'ruri': ruri_status, 'unavailable': unavailable, 'models': {}}
    failed = {name: {'status': meta['status'], 'stage': meta['stage'], 'exception_type': meta['exception_type']} for entry in history for name, meta in entry['models'].items() if meta.get('status') in ('FAILED', 'INSUFFICIENT_TRAINING_DATA')}
    for name, probs in dev['outputs'].items():
        if name in failed: continue
        oof_pred = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'records': list(oof[name].values())}
        dev_pred = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'records': list(predictions(dev['rows'], probs, manifest, expected_ids=dev_ids).values())}
        report['models'][name] = {'oof': metrics.evaluate_oof(data, manifest, oof_pred), 'dev': metrics.evaluate(data, manifest, dev_pred), 'oof_probability': _probability_metrics(all_labels[name], all_probs[name]), 'dev_probability': _probability_metrics(dev['labels'], probs)}
        write_json(root / (name+'-oof.json'), oof_pred); write_json(root / (name+'-dev.json'), dev_pred)
        write_json(root / (name+'-oof-probabilities.json'), oof_units[name])
        write_json(root / (name+'-dev-probabilities.json'), [{'mail_id': row['unit']['mail_id'], 'unit_index': row['unit']['unit_index'], 'p_keep': pair[0], 'p_exclude': pair[1]} for row, pair in zip(dev['rows'], probs)])
    for name in ('KEEP_ALL', 'CONSERVATIVE_SEPARATOR'):
        oof_baseline = baselines._predict(data, manifest, name, manifest['partitions']['train']['mail_ids'])
        fold_map = {mid: f['fold'] for f in manifest['oof'] for mid in f['validation_mail_ids']}
        for item in oof_baseline['records']: item['fold'] = fold_map[item['mail_id']]
        dev_baseline = baselines.predict(data, manifest, name)
        report['models'][name] = {'status': 'PASS', 'oof': metrics.evaluate_oof(data, manifest, oof_baseline), 'dev': metrics.evaluate(data, manifest, dev_baseline)}
        write_json(root / (name.lower()+'-oof.json'), oof_baseline)
        write_json(root / (name.lower()+'-dev.json'), dev_baseline)
    for name in dev['outputs']:
        if name not in failed: report['models'][name]['status'] = 'PASS'
    report['models'].update(failed)
    for name in set(backends.NAMES) - set(names): report['models'][name] = {'status': 'NOT_REQUESTED'}
    for name in unavailable:
        suffixes = ['numeric', 'numeric_no_frequency', 'stacked'] + (['ruri_stacked', 'combined_stacked'] if ruri_model is not None else [])
        for suffix in suffixes: report['models'][name+'_'+suffix] = dict(backend_failures[name])
    if ruri_status != 'PASS':
        for mode in ('unit', 'context'):
            for kind in ('lr', 'mlp'): report['models']['ruri_'+mode+'_'+kind] = {'status': ruri_status, **ruri_error}
        for name in enabled:
            for suffix in ('ruri_stacked', 'combined_stacked'): report['models'][name+'_'+suffix] = {'status': ruri_status, **ruri_error}
    ruri_failures = [x for name, x in failed.items() if name.startswith('ruri_')]
    if ruri_failures: report['ruri'] = 'FAILED' if any(x['status'] == 'FAILED' for x in ruri_failures) else 'INSUFFICIENT_TRAINING_DATA'
    if ruri_status == 'FAILED' or any(x['status'] == 'FAILED' for x in failed.values()) or any(x['status'] == 'FAILED' for x in backend_failures.values()):
        report['overall_status'] = 'FAILED'
    elif failed:
        report['overall_status'] = 'INSUFFICIENT_TRAINING_DATA'
    elif unavailable:
        report['overall_status'] = 'DEPENDENCY_UNAVAILABLE'
    elif ruri_status in ('MODEL_UNAVAILABLE', 'DEPENDENCY_UNAVAILABLE'):
        report['overall_status'] = ruri_status
    else:
        report['overall_status'] = 'PASS'
    if embedding_cache is not None:
        metadata = extractor.metadata() if callable(getattr(extractor, 'metadata', None)) else {'identity': {'provenance_status': 'NOT_AVAILABLE'}, 'sentence_transformers_version': None, 'torch_version': None, 'local_files_only': None}
        if metadata.get('local_files_only') is True and (metadata.get('actual_dimensions') != 512 or metadata.get('actual_max_tokens') != 512 or metadata.get('actual_device') != ruri_device or not metadata.get('actual_pooling', {}).get('pooling_mode_mean_tokens')):
            raise ContractError('Ruri reported settings do not match actual settings')
        write_json(root / 'ruri-truncation.json', {'unit': embedding_cache['UNIT_truncation'], 'context': embedding_cache['CONTEXT_truncation']})
        report['ruri_info'] = {'path': str(ruri_model), 'revision': Path(ruri_model).resolve().name, 'model': Path(ruri_model).parent.parent.name, 'device': ruri_device, 'dimensions': 512, 'max_tokens': 512, 'prefix': embeddings.PREFIX, 'pooling': 'mean', 'normalize_embeddings': True, 'sentence_transformers_version': metadata['sentence_transformers_version'], 'torch_version': metadata['torch_version'], 'identity': metadata['identity'], 'local_files_only': metadata['local_files_only'], 'observed_settings': {k: metadata[k] for k in ('actual_dimensions','actual_max_tokens','actual_device','actual_pooling') if k in metadata}, 'unit_truncated': embedding_cache['UNIT_truncated'], 'context_truncated': embedding_cache['CONTEXT_truncated']}
    write_json(root / 'nested-plan.json', history); write_json(root / 'schema.json', dev['schema']); write_json(root / 'comparison-report.json', report)
    return report
