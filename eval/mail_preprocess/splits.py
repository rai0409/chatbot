"""Deterministic connected-component partition and OOF planning."""
import hashlib
import unicodedata
from collections import Counter
from .contracts import ContractError, canonical, fingerprint, integer
from . import dataset

PARTS = ('train', 'dev', 'calibration', 'test')

def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()

def components(records):
    records = sorted(records, key=lambda r: r['mail_id'])
    parent = list(range(len(records)))
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    seen = {}
    for i, r in enumerate(records):
        values = [(k, r[k]) for k in ('sender_group_id', 'thread_group_id', 'duplicate_group_id') if r[k] is not None]
        values.append(('text', digest(' '.join(unicodedata.normalize('NFKC', r['text']).split()))))
        for key in values:
            if key in seen:
                parent[root(i)] = root(seen[key])
            else:
                seen[key] = i
    groups = {}
    for i, r in enumerate(records):
        groups.setdefault(root(i), []).append(r['mail_id'])
    return {fingerprint(ids): ids for ids in groups.values()}

def make(data, seed):
    dataset.validate(data)
    if not integer(seed):
        raise ContractError('seed must be integer')
    groups = components(data['records'])
    if len(groups) < 6:
        raise ContractError('at least six independent components required')
    ordered = sorted(groups, key=lambda c: (digest(f'{seed}:{c}'), c))
    remaining = len(ordered) - 6
    weights = (6, 2, 1, 1)
    counts = [3, 1, 1, 1]
    for i, w in enumerate(weights):
        counts[i] += remaining * w // 10
    left = len(ordered) - sum(counts)
    for i in sorted(range(4), key=lambda i: (-(remaining * weights[i] % 10), i))[:left]:
        counts[i] += 1
    partitions = {}
    pos = 0
    by_id = {r['mail_id']: r for r in data['records']}
    stats = {}
    for part, count in zip(PARTS, counts):
        cs = ordered[pos:pos + count]
        pos += count
        ids = sorted(x for c in cs for x in groups[c])
        partitions[part] = {'components': cs, 'mail_ids': ids}
        labels = Counter()
        chars = 0
        for mid in ids:
            r = by_id[mid]
            chars += len(r['text'])
            for s in r['spans']:
                labels[s['structure']] += sum(not ch.isspace() for ch in r['text'][s['start']:s['end']])
        stats[part] = {'components': count, 'mails': len(ids), 'characters': chars, 'structure_non_whitespace': dict(sorted(labels.items())), 'component_ratio': count / len(groups)}
    train = partitions['train']['components']
    folds = []
    for n in range(3):
        val = set(train[n::3])
        folds.append({'fold': n, 'train_mail_ids': sorted(x for c in train if c not in val for x in groups[c]), 'validation_mail_ids': sorted(x for c in train if c in val for x in groups[c])})
    unknown = {key: sum(r[key] is None for r in data['records']) for key in ('sender_group_id', 'thread_group_id', 'duplicate_group_id')}
    result = {'schema_version': 1, 'dataset_sha256': fingerprint(data), 'seed': seed, 'target_ratios': dict(zip(PARTS, (0.6, 0.2, 0.1, 0.1))), 'components': groups, 'partitions': partitions, 'statistics': stats, 'unknown_groups': unknown, 'unknown_sender_fully_separable': unknown['sender_group_id'] == 0, 'oof': folds}
    result['manifest_sha256'] = fingerprint(result)
    return result

def verify(data, manifest):
    dataset.validate(data)
    if (not isinstance(manifest, dict) or not integer(manifest.get('schema_version'))
            or manifest['schema_version'] != 1 or not integer(manifest.get('seed'))
            or not isinstance(manifest.get('manifest_sha256'), str)):
        raise ContractError('invalid manifest')
    body = {key: value for key, value in manifest.items() if key != 'manifest_sha256'}
    if fingerprint(body) != manifest['manifest_sha256']:
        raise ContractError('manifest fingerprint mismatch')
    if canonical(manifest) != canonical(make(data, manifest['seed'])):
        raise ContractError('manifest or dataset fingerprint mismatch')
