"""Dataset validation, without exposing mail content in errors."""
from .contracts import ContractError, STRUCTURES, RETENTIONS, IMPORTANCES, SPEECH, covering, fingerprint, integer, read_json

REQUIRED = {'mail_id', 'corpus_id', 'sender_group_id', 'thread_group_id', 'duplicate_group_id', 'subject', 'text', 'spans'}

EVALUATION_DENIED = 'TRAINING_GATE=HOLD: real-data evaluation is not authorized'


def require_synthetic_evaluation(data):
    if not isinstance(data, dict) or data.get('dataset_kind') != 'synthetic':
        raise ContractError(EVALUATION_DENIED)


def validate(data):
    if not isinstance(data, dict) or not {'schema_version', 'dataset_id', 'dataset_kind', 'annotation_policy_version', 'records'} <= data.keys():
        raise ContractError('missing dataset fields')
    if not integer(data['schema_version']) or data['schema_version'] != 1:
        raise ContractError('unsupported schema version')
    if data['dataset_kind'] not in ('synthetic', 'real') or not all(isinstance(data[k], str) and data[k] for k in ('dataset_id', 'annotation_policy_version')) or not isinstance(data['records'], list):
        raise ContractError('invalid dataset fields')
    seen = set()
    for i, record in enumerate(data['records']):
        ident = record.get('mail_id') if isinstance(record, dict) else None
        # Do not echo arbitrary identifiers, which could contain personal data.
        safe_id = ident if isinstance(ident, str) and len(ident) <= 80 and ident.isascii() and all(c.isalnum() or c in '-_.' for c in ident) else '<invalid>'
        try:
            if not isinstance(record, dict) or not REQUIRED <= record.keys():
                raise ContractError('missing record fields')
            for key in ('mail_id', 'corpus_id'):
                if not isinstance(record[key], str) or not record[key]:
                    raise ContractError('invalid identifier')
            if ident in seen:
                raise ContractError('duplicate mail_id')
            seen.add(ident)
            for key in ('sender_group_id', 'thread_group_id', 'duplicate_group_id'):
                if record[key] is not None and (not isinstance(record[key], str) or not record[key]):
                    raise ContractError('invalid group identifier')
            if not isinstance(record['subject'], str) or not isinstance(record['text'], str):
                raise ContractError('invalid text type')
            def check(span):
                if not {'structure', 'retention', 'importance', 'speech_acts', 'quote_depth'} <= span.keys():
                    raise ContractError('missing annotation fields')
                for key, allowed in (('structure', STRUCTURES), ('retention', RETENTIONS), ('importance', IMPORTANCES)):
                    if not isinstance(span[key], str) or span[key] not in allowed:
                        raise ContractError('invalid ' + key)
                acts = span['speech_acts']
                if acts is not None and (not isinstance(acts, list) or any(not isinstance(a, str) or a not in SPEECH for a in acts) or len(set(acts)) != len(acts)):
                    raise ContractError('invalid speech_acts')
                depth = span['quote_depth']
                if depth is not None and (not integer(depth) or depth < 0):
                    raise ContractError('invalid quote_depth')
                if span['importance'] == 'CRITICAL' and span['retention'] != 'KEEP':
                    raise ContractError('CRITICAL requires KEEP')
            covering(record['spans'], record['text'], check)
        except ContractError as exc:
            raise ContractError(f'record {i} ({safe_id}): {exc}') from exc
    return {'schema_version': 1, 'dataset_id': data['dataset_id'], 'record_count': len(data['records']), 'dataset_sha256': fingerprint(data)}

def load(path):
    data = read_json(path)
    validate(data)
    return data
