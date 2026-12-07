"""Fold-isolated DEV and OOF feature generation."""
from pathlib import Path
from . import dataset, frequency, splits
from .contracts import ContractError, fingerprint, write_json
from .units import targets


def generate(data, manifest, mode, out):
    dataset.require_synthetic_evaluation(data)
    splits.verify(data, manifest)
    if mode not in ('dev', 'oof'):
        raise ContractError('invalid feature mode')
    train = manifest['partitions']['train']['mail_ids']
    plans = [(None, train, sorted(train + manifest['partitions']['dev']['mail_ids']))] if mode == 'dev' else [(f['fold'], f['train_mail_ids'], f['validation_mail_ids']) for f in manifest['oof']]
    root = Path(out); root.mkdir(exist_ok=False)
    by_id = {r['mail_id']: r for r in data['records']}
    records = []
    for fold, fit_ids, transform_ids in plans:
        model = frequency.fit([by_id[mid] for mid in fit_ids])
        rows, labels = [], []
        for mid in transform_ids:
            feature_rows = frequency.transform(by_id[mid], model)
            rows.extend(feature_rows); labels.extend(targets(by_id[mid], [r['unit'] for r in feature_rows]))
        part = root / ('dev' if fold is None else f'fold-{fold}'); part.mkdir()
        write_json(part / 'features.json', rows)
        write_json(part / 'targets.json', labels)
        write_json(part / 'schema.json', model['schema'])
        write_json(part / 'statistics.json', model['statistics'])
        report = {'dataset_sha256': fingerprint(data), 'manifest_sha256': manifest['manifest_sha256'], 'mode': mode, 'fold': fold, 'fit_mail_ids': fit_ids, 'transform_mail_ids': transform_ids, 'config': model['config'], 'feature_schema_sha256': model['schema_sha256'], 'statistics_sha256': model['statistics_sha256']}
        write_json(part / 'manifest.json', report); records.append(report)
    write_json(root / 'manifest.json', {'mode': mode, 'fits': records})
