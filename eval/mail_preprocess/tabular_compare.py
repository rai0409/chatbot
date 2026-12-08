"""Single-model fixed OOF/Dev comparison; no calibration or test fitting."""
import argparse
import sys
import time
from pathlib import Path

from . import comparison, dataset, metrics, splits, tabular_backends as models, tabular_features as inputs, training
from .contracts import ContractError, fingerprint, read_json, write_json


def critical_rate(records, metrics_result):
    total = sum(sum(not c.isspace() for c in r['text'][s['start']:s['end']])
                for r in records for s in r['spans'] if s['importance'] == 'CRITICAL')
    return 1 - metrics_result['overall']['critical_excluded']/total if total else None


def run(data, manifest, model_id, out, seed=42, checkpoint=None):
    dataset.require_synthetic_evaluation(data)
    splits.verify(data, manifest)
    if model_id not in models.MODELS or type(seed) is not int:
        raise ContractError('invalid model or seed')
    target = Path(out)
    target.mkdir(exist_ok=False)
    report = {'schema_version': 1, 'model_id': model_id, 'seed': seed,
              'dataset_sha256': manifest['dataset_sha256'], 'manifest_sha256': manifest['manifest_sha256'],
              'overall_status': 'FAILED'}
    started = time.perf_counter(); stage = 'features'; fold = None
    try:
        kind = models.MODELS[model_id][1]
        schema = inputs.schema(kind); report['feature_schema_sha256'] = fingerprint(schema)
        by = {r['mail_id']: r for r in data['records']}
        component_for = {mid: cid for cid, ids in manifest['components'].items() for mid in ids}
        plans = manifest['oof'] + [{'fold': None, 'train_mail_ids': manifest['partitions']['train']['mail_ids'],
                                    'validation_mail_ids': manifest['partitions']['dev']['mail_ids']}]
        folds = []; predictions = {'oof': [], 'dev': []}; probabilities = {'oof': [], 'dev': []}; labels = {'oof': [], 'dev': []}
        for plan in plans:
            fold = plan['fold']; stage = 'features'; begin = time.perf_counter()
            fit_ids, eval_ids = plan['train_mail_ids'], plan['validation_mail_ids']
            tr, va = [by[x] for x in fit_ids], [by[x] for x in eval_ids]
            stats, stats_sha = inputs.fit(tr, component_for)
            train_rows, train_labels, x = inputs.matrix(tr, stats, component_for, kind, True)
            rows, ys, xv = inputs.matrix(va, stats, component_for, kind)
            indices = training.supervised(train_labels)
            y = [int(train_labels[i]['retention_target'] == 'EXCLUDE') for i in indices]
            if set(y) != {0, 1}:
                raise models.BackendFailure('INSUFFICIENT_TRAINING_DATA', 'fit')
            feature_time = time.perf_counter() - begin
            stage = 'init'; estimator, backend_version, params = models.make(model_id, seed, checkpoint)
            # Preserve mixed native CatBoost types; other adapters receive numeric arrays.
            train_x = [x[i] for i in indices]
            if kind != 'categorical':
                import numpy as np
                train_x = np.asarray(train_x, dtype=float); xv = np.asarray(xv, dtype=float).reshape(-1, len(schema['columns']))
            stage = 'fit'; begin = time.perf_counter(); estimator.fit(train_x, y); fit_time = time.perf_counter() - begin
            stage = 'predict'; begin = time.perf_counter()
            probs = training.probabilities(estimator, xv) if rows else []
            predict_time = time.perf_counter() - begin
            p = comparison.predictions(rows, probs, manifest, fold, eval_ids)
            part = 'dev' if fold is None else 'oof'
            predictions[part].extend(p.values()); labels[part].extend(ys)
            probabilities[part].extend({'mail_id': r['unit']['mail_id'], 'unit_index': r['unit']['unit_index'],
                                        'p_keep': pr[0], 'p_exclude': pr[1], **({'fold': fold} if fold is not None else {})}
                                       for r, pr in zip(rows, probs))
            folds.append({'fold': fold, 'fit_mail_ids': fit_ids, 'validation_mail_ids': eval_ids,
                          'fit_rows': len(train_rows), 'validation_rows': len(rows), 'supervised_rows': len(indices),
                          'statistics_sha256': stats_sha, 'schema_sha256': report['feature_schema_sha256'],
                          'feature_seconds': feature_time, 'fit_seconds': fit_time, 'predict_seconds': predict_time})
            report['backend_version'] = backend_version; report['model_parameters'] = params
        stage = 'evaluate'
        artifacts = {'tabular-feature-schema.json': schema, 'tabular-folds.json': folds}
        for part in ('oof', 'dev'):
            pred = {'dataset_sha256': report['dataset_sha256'], 'manifest_sha256': report['manifest_sha256'], 'records': predictions[part]}
            result = (metrics.evaluate_oof if part == 'oof' else metrics.evaluate)(data, manifest, pred)
            report[part] = result
            report[part + '_probability'] = comparison._probability_metrics(labels[part], [[p['p_keep'], p['p_exclude']] for p in probabilities[part]])
            report[part + '_critical_retention_rate'] = critical_rate([by[p['mail_id']] for p in predictions[part]], result)
            artifacts[part + '.json'] = pred; artifacts[part + '-probabilities.json'] = probabilities[part]
        stage = 'artifact'
        for name, value in artifacts.items():
            write_json(target / name, value)
            if fingerprint(read_json(target / name)) != fingerprint(value):
                raise ContractError('artifact readback mismatch')
        report['overall_status'] = 'PASS'
    except models.BackendFailure as exc:
        report.update(overall_status=exc.status, stage=exc.stage, fold=fold)
    except ContractError:
        report.update(overall_status='CONTRACT_ERROR', stage=stage, fold=fold)
    except models.exceptions(model_id) as exc:
        report.update(overall_status='FAILED', stage=stage, fold=fold, exception_type=type(exc).__name__)
    report['timing'] = {'total_seconds': time.perf_counter() - started}
    write_json(target / 'tabular-comparison-report.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', required=True); parser.add_argument('--splits', required=True)
    parser.add_argument('--out', required=True); parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--model', choices=models.MODELS, required=True); parser.add_argument('--tabicl-model')
    args = parser.parse_args()
    try:
        result = run(dataset.load(args.dataset), read_json(args.splits), args.model, args.out, args.seed, args.tabicl_model)
    except (ContractError, OSError) as exc:
        message = dataset.EVALUATION_DENIED if str(exc) == dataset.EVALUATION_DENIED else type(exc).__name__
        print(message, file=sys.stderr)
        return 1
    print(result['overall_status'])
    return 0 if result['overall_status'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
