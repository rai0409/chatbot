"""Fit-only document and unit frequencies, and sparse character TF-IDF."""
import math
from collections import Counter
from .contracts import ContractError, fingerprint
from .features import extract, ngrams, normalize
from .units import make_units

DEFAULT_CONFIG = {'min_df': 2, 'max_features': 200000}
# A single schema-scoped cache bounds memory and never shares across fold schemas.
_LAST_LOOKUP = None


def fit(records, config=None):
    config = dict(DEFAULT_CONFIG if config is None else config)
    if set(config) != {'min_df', 'max_features'} or any(type(config[k]) is not int or config[k] < 1 for k in config):
        raise ContractError('invalid feature configuration')
    df, unit_counts, sender = Counter(), Counter(), {}
    gram_df = {name: Counter() for name in ngrams('')}
    for r in sorted(records, key=lambda x: x['mail_id']):
        values = [normalize(r['text'][u['start']:u['end']]) for u in make_units(r['mail_id'], r['text'])]
        unit_counts.update(values); df.update(set(values))
        if r['sender_group_id'] is not None:
            sender.setdefault(r['sender_group_id'], Counter()).update(set(values))
        gram_sets = {name: set() for name in gram_df}
        for value in values:
            for name, grams in ngrams(value).items(): gram_sets[name].update(grams)
        for name, grams in gram_sets.items(): gram_df[name].update(grams)
    count = len(records); vocab = {}; idf = {}; vocab_df = {}
    for name, counts in gram_df.items():
        vocab[name] = sorted((g for g, n in counts.items() if n >= config['min_df']), key=lambda g: (-counts[g], g))[:config['max_features']]
        vocab_df[name] = [counts[g] for g in vocab[name]]
        idf[name] = [math.log((1+count)/(1+counts[g]))+1 for g in vocab[name]]
    stats = {'documents': count, 'unit_frequency': dict(sorted(unit_counts.items())), 'document_frequency': dict(sorted(df.items())), 'sender_document_frequency': {key: dict(sorted(value.items())) for key, value in sorted(sender.items())}, 'ngram_document_frequency': vocab_df, 'idf': idf}
    example = extract({'mail_id': 'schema', 'text': 'x', 'subject': ''})[0]
    schema = {'version': 2, 'dense_features': sorted(example['dense']), 'categorical_features': sorted(example['categorical']), 'frequency_features': ['document', 'unit', 'sender_document'], 'vocabulary': vocab, 'weighting': 'count * (log((1 + mail_count)/(1 + mail_df)) + 1)'}
    return {'config': config, 'schema': schema, 'statistics': stats, 'schema_sha256': fingerprint(schema), 'statistics_sha256': fingerprint(stats)}


def prepare_lookup(model):
    if model.get('schema', {}).get('version') != 2:
        raise ContractError('unsupported feature schema version')
    global _LAST_LOOKUP
    if _LAST_LOOKUP is None or _LAST_LOOKUP[0] is not model['schema']:
        _LAST_LOOKUP = (model['schema'], {name: {g: i for i, g in enumerate(values)} for name, values in model['schema']['vocabulary'].items()})
    return _LAST_LOOKUP


def transform(record, model, lookup=None):
    if model.get('schema', {}).get('version') != 2:
        raise ContractError('unsupported feature schema version')
    rows = extract(record); stats = model['statistics']
    if lookup is None: lookup = prepare_lookup(model)
    if lookup[0] is not model['schema']: raise ContractError('lookup belongs to another schema')
    lookup = lookup[1]
    for row in rows:
        u = row['unit']; value = normalize(record['text'][u['start']:u['end']]); sparse = {}
        for name, counts in ngrams(value).items():
            sparse[name] = [[lookup[name][g], n * stats['idf'][name][lookup[name][g]]] for g, n in counts.items() if g in lookup[name]]
            sparse[name].sort(key=lambda pair: pair[0])
        sender_id = record['sender_group_id']
        row['frequency'] = {'document': stats['document_frequency'].get(value, 0), 'unit': stats['unit_frequency'].get(value, 0), 'sender_document': stats['sender_document_frequency'].get(sender_id, {}).get(value, 0) if sender_id in stats['sender_document_frequency'] else None}
        row['sparse'] = sparse
    return rows
