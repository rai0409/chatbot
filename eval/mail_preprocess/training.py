"""Sparse text and fixed numeric training inputs."""
import math
from . import frequency, units
from .contracts import ContractError

NAMESPACES = ('raw_1_3', 'raw_3_5', 'placeholder_1_3', 'placeholder_3_5')


def sparse_matrix(rows, schema):
    from scipy.sparse import csr_matrix
    offsets = {}; width = 0
    for name in NAMESPACES:
        offsets[name] = width; width += len(schema['vocabulary'][name])
    indptr = [0]; indices = []; values = []
    for row in rows:
        for name in NAMESPACES:
            for index, value in row['sparse'][name]:
                indices.append(offsets[name]+index); values.append(value)
        indptr.append(len(indices))
    return csr_matrix((values, indices, indptr), shape=(len(rows), width)), offsets


def rows_for(records, model):
    rows, labels = [], []
    for r in records:
        transformed = frequency.transform(r, model)
        rows.extend(transformed); labels.extend(units.targets(r, [row['unit'] for row in transformed]))
    return rows, labels


def supervised(labels):
    return [i for i, label in enumerate(labels) if label['retention_target'] in ('KEEP', 'EXCLUDE')]


def fit_lr(rows, labels, schema, seed=42):
    from sklearn.linear_model import LogisticRegression
    indices = supervised(labels)
    y = [int(labels[i]['retention_target'] == 'EXCLUDE') for i in indices]
    if set(y) != {0, 1}: raise ContractError('training requires KEEP and EXCLUDE')
    matrix, offsets = sparse_matrix(rows, schema)
    if matrix.shape[1] == 0: raise ContractError('empty vocabulary')
    clf = LogisticRegression(C=1.0, max_iter=1000, random_state=seed)
    clf.fit(matrix[indices], y)
    return clf, offsets


def probabilities(model, matrix):
    result = model.predict_proba(matrix)
    if list(model.classes_) != [0, 1]: raise ContractError('invalid class order')
    values = [[float(x) for x in pair] for pair in result]
    if any(not all(math.isfinite(x) and 0 <= x <= 1 for x in pair) or abs(sum(pair)-1) > 1e-6 for pair in values):
        raise ContractError('invalid probabilities')
    return values


def numeric(rows, schema, use_frequency=True):
    names = schema['dense_features'] + (['frequency_document', 'frequency_unit', 'frequency_sender', 'frequency_sender_missing'] if use_frequency else [])
    values = []
    for row in rows:
        data = [row['dense'][key] for key in schema['dense_features']]
        if use_frequency:
            f = row['frequency']; data += [f['document'], f['unit'], f['sender_document'] if f['sender_document'] is not None else 0, int(f['sender_document'] is None)]
        values.append(data)
    return values, names


def exclude_component_frequency(records, component_for):
    """Fit counts from other components for each training mail, without changing vocabulary."""
    from .features import normalize
    grouped = {}
    for record in records: grouped.setdefault(component_for[record['mail_id']], []).append(record)
    models = {cid: frequency.fit([r for r in records if component_for[r['mail_id']] != cid]) for cid in grouped}
    result = {}
    for cid, group in grouped.items():
        for r in group:
            stats = models[cid]['statistics']; sender = r['sender_group_id']; values = []
            for u in units.make_units(r['mail_id'], r['text']):
                val = normalize(r['text'][u['start']:u['end']]); per_sender = stats['sender_document_frequency'].get(sender)
                values.append({'document': stats['document_frequency'].get(val, 0), 'unit': stats['unit_frequency'].get(val, 0), 'sender_document': per_sender.get(val, 0) if per_sender is not None else None})
            result[r['mail_id']] = values
    return result


def fit_embedding(vectors, labels, kind, seed=42):
    import warnings
    from sklearn.linear_model import LogisticRegression
    from sklearn.neural_network import MLPClassifier
    from sklearn.exceptions import ConvergenceWarning
    indices = supervised(labels)
    y = [int(labels[i]['retention_target'] == 'EXCLUDE') for i in indices]
    if set(y) != {0, 1}: raise ContractError('training requires KEEP and EXCLUDE')
    if kind == 'lr': model = LogisticRegression(C=1.0, max_iter=1000, random_state=seed)
    elif kind == 'mlp': model = MLPClassifier(hidden_layer_sizes=(64,), activation='relu', max_iter=300, early_stopping=False, random_state=seed)
    else: raise ContractError('unknown embedding head')
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always', ConvergenceWarning)
        model.fit(vectors[indices], y)
    return model, any(issubclass(w.category, ConvergenceWarning) for w in caught)
