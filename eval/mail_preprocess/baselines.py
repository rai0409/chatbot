"""Deterministic baselines independent of annotations."""
import re
from . import dataset, splits
from .contracts import ContractError

MODELS = frozenset({'KEEP_ALL', 'CONSERVATIVE_SEPARATOR'})

SEPARATOR = re.compile(r'^[ \t]*([-=_*])\1{2,}[ \t]*(?:\r?\n|\r)?$')

def predict(data, manifest, model):
    dataset.require_synthetic_evaluation(data)
    splits.verify(data, manifest)
    if not isinstance(model, str) or model not in MODELS:
        raise ContractError('unknown baseline model')
    return _predict(data, manifest, model, manifest['partitions']['dev']['mail_ids'])


def _predict(data, manifest, model, ids):
    records = []
    selected = set(ids)
    for r in sorted(data['records'], key=lambda x: x['mail_id']):
        if r['mail_id'] not in selected: continue
        text = r['text']
        spans = []
        pos = 0
        for line in text.splitlines(keepends=True):
            end = pos + len(line)
            match = SEPARATOR.fullmatch(line) if model == 'CONSERVATIVE_SEPARATOR' else None
            if match:
                start = pos + match.start(1)
                stop = start
                while stop < end and text[stop] == match.group(1): stop += 1
                if start > pos: spans.append({'start': pos, 'end': start, 'action': 'KEEP'})
                spans.append({'start': start, 'end': stop, 'action': 'EXCLUDE'})
                if stop < end: spans.append({'start': stop, 'end': end, 'action': 'KEEP'})
            else:
                spans.append({'start': pos, 'end': end, 'action': 'KEEP'})
            pos = end
        records.append({'mail_id': r['mail_id'], 'spans': spans})
    return {'dataset_sha256': manifest['dataset_sha256'], 'manifest_sha256': manifest['manifest_sha256'], 'records': records}
