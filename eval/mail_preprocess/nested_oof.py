"""Deterministic inner folds that never split outer-train components."""
import hashlib
from .contracts import ContractError


def plan(manifest, train_ids, seed=42):
    if type(seed) is not int or not isinstance(train_ids, list) or any(not isinstance(x, str) for x in train_ids):
        raise ContractError('invalid inner fold input')
    selected = set(train_ids)
    if len(selected) != len(train_ids): raise ContractError('duplicate training mail_id')
    if not selected <= set(manifest['partitions']['train']['mail_ids']): raise ContractError('unknown or non-training mail_id')
    components = [(cid, ids) for cid, ids in manifest['components'].items() if set(ids) & selected]
    if any(not set(ids) <= selected for _, ids in components):
        raise ContractError('partial component in training set')
    if len(components) < 2: raise ContractError('insufficient inner components')
    components.sort(key=lambda x: (hashlib.sha256(f'{seed}:{x[0]}'.encode()).hexdigest(), x[0]))
    n = min(3, len(components)); result = []
    for fold in range(n):
        val = sorted(mid for _, ids in components[fold::n] for mid in ids)
        result.append({'fold': fold, 'train_mail_ids': sorted(selected-set(val)), 'validation_mail_ids': val})
    return result
