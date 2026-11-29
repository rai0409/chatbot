"""Fold-local tabular inputs, without building a sparse vocabulary."""
import math
import re
from collections import Counter, defaultdict

from . import features, training, units
from .contracts import ContractError, fingerprint

DENSE = sorted(features.extract({'mail_id': 'schema', 'text': 'x', 'subject': ''})[0]['dense'])
LEGACY = DENSE + ['frequency_document', 'frequency_unit', 'frequency_sender', 'frequency_sender_missing']
ENGLISH = {
    'request': r'please|request(?:ed|s)?|could you|would you|must',
    'approval': r'approve(?:d|s)?|approval|agreed|accepted',
    'rejection': r'reject(?:ed|s)?|declin(?:e|ed|es)|refus(?:e|ed|es)',
    'negation': r'not|never|cannot|no|don[’\']t|won[’\']t|can[’\']t',
    'correction': r'correct(?:ed|ion)?|instead|amend(?:ed|ment)?|revis(?:e|ed|ion)',
    'cancellation': r'cancel(?:led|ed|lation)?|disregard|withdraw(?:n)?|void',
    'condition': r'if|unless|provided that|subject to|only when',
}
IMPROVED = DENSE + ['log_document', 'log_unit', 'document_rate', 'unit_rate',
                    'mail_count_zero', 'unit_count_zero', 'ascii_letter_ratio', 'ja_en_mixed'] + [
                        'english_' + key for key in ENGLISH]
COLUMNS = {'legacy': LEGACY, 'improved': IMPROVED, 'categorical': IMPROVED + ['shape']}


def schema(kind):
    if kind not in COLUMNS:
        raise ContractError('unknown tabular feature kind')
    return {'version': 1, 'kind': kind, 'columns': list(COLUMNS[kind]),
            'categorical_indices': [len(IMPROVED)] if kind == 'categorical' else [],
            'dense_source': 'features.extract v2', 'english_patterns': dict(ENGLISH) if kind != 'legacy' else {},
            'frequency_scope': 'fit only; training excludes own component',
            'ratio_denominators': 'eligible mails/units; ASCII letters / normalized nonspace code points',
            'normalization': 'features.normalize (NFKC, casefold, whitespace collapse)',
            'english_boundary': 'ASCII alphanumeric/underscore lookarounds'}


def values(record):
    return [features.normalize(record['text'][u['start']:u['end']]) for u in units.make_units(record['mail_id'], record['text'])]


def fit(records, component_for):
    """Only raw fit text and metadata; no target or vocabulary access."""
    docs, counts, senders, mails, local_units = Counter(), Counter(), defaultdict(Counter), Counter(), Counter()
    sender_mails = Counter()
    local_docs, local_counts = defaultdict(Counter), defaultdict(Counter)
    for r in records:
        cid = component_for[r['mail_id']]
        vs = values(r)
        docs.update(set(vs)); counts.update(vs)
        local_docs[cid].update(set(vs)); local_counts[cid].update(vs)
        mails[cid] += 1; local_units[cid] += len(vs)
        if r['sender_group_id'] is not None:
            senders[r['sender_group_id']].update(set(vs)); sender_mails[r['sender_group_id']] += 1
    stats = {'documents': len(records), 'units': sum(counts.values()), 'document_frequency': dict(docs),
             'unit_frequency': dict(counts), 'sender_document_frequency': {k: dict(v) for k, v in senders.items()},
             'sender_mails': dict(sender_mails), 'component_mails': dict(mails), 'component_units': dict(local_units),
             'component_docs': {k: dict(v) for k, v in local_docs.items()},
             'component_counts': {k: dict(v) for k, v in local_counts.items()}}
    return stats, fingerprint(stats)


def matrix(records, stats, component_for, kind, training_rows=False):
    """Rows and targets remain separate. No gold data enters the matrix."""
    rows, labels, result = [], [], []
    if kind not in COLUMNS:
        raise ContractError('unknown tabular feature kind')
    for r in records:
        rr = features.extract(r)
        labels.extend(units.targets(r, [row['unit'] for row in rr]))
        cid = component_for[r['mail_id']]
        nm, nu = stats['documents'], stats['units']
        if training_rows:
            nm -= stats['component_mails'][cid]; nu -= stats['component_units'][cid]
        for row in rr:
            u = row['unit']; norm = features.normalize(r['text'][u['start']:u['end']])
            d = stats['document_frequency'].get(norm, 0); n = stats['unit_frequency'].get(norm, 0)
            sender = r['sender_group_id']
            sf = stats['sender_document_frequency'].get(sender, {}).get(norm, 0) if sender in stats['sender_mails'] else None
            if training_rows:
                d -= stats['component_docs'][cid].get(norm, 0); n -= stats['component_counts'][cid].get(norm, 0)
                # Existing split contract groups every known sender into a single component.
                sf = None
            if not (0 <= d <= nm and 0 <= n <= nu):
                raise ContractError('frequency outside eligible scope')
            row['frequency'] = {'document': d, 'unit': n, 'sender_document': sf}
            v = [row['dense'][k] for k in DENSE]
            if kind == 'legacy':
                v, names = training.numeric([row], {'dense_features': DENSE})
                if names != LEGACY:
                    raise ContractError('legacy feature drift')
                v = v[0]
            else:
                nonspace = [c for c in norm if not c.isspace()]
                letters = sum(c.isascii() and c.isalpha() for c in nonspace)
                ja = any(features.shape(c) in 'HKJ' for c in nonspace)
                v += [math.log1p(d), math.log1p(n), d/nm if nm else 0, n/nu if nu else 0,
                      int(nm == 0), int(nu == 0), letters/len(nonspace) if nonspace else 0, int(ja and letters > 0)]
                v += [int(bool(re.search(r'(?<![a-z0-9_])(?:' + p + r')(?![a-z0-9_])', norm))) for p in ENGLISH.values()]
                if kind == 'categorical':
                    v.append(row['categorical']['shape'])
            numeric = v[:-1] if kind == 'categorical' else v
            if len(v) != len(COLUMNS[kind]) or not all(math.isfinite(x) for x in numeric):
                raise ContractError('invalid tabular row')
            rows.append(row); result.append(v)
    return rows, labels, result
