"""Shared labels and strict JSON helpers."""
import hashlib
import json

STRUCTURES = set('CONTENT HEADER SIGNATURE LEGAL_FOOTER SOCIAL SEPARATOR OTHER'.split())
RETENTIONS = {'KEEP', 'EXCLUDE', 'UNKNOWN'}
IMPORTANCES = {'CRITICAL', 'NORMAL', 'UNKNOWN'}
ACTIONS = {'KEEP', 'EXCLUDE', 'REVIEW'}
SPEECH = set('APPROVAL ACKNOWLEDGEMENT REJECTION REQUEST QUESTION ANSWER REPORT CORRECTION CANCELLATION CONDITION APOLOGY HOLD THANKS GREETING COMMITMENT'.split())

class ContractError(ValueError):
    pass

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')

def fingerprint(value):
    return hashlib.sha256(canonical(value)).hexdigest()

def read_json(path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ContractError('duplicate JSON key')
            result[key] = value
        return result
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ContractError('invalid JSON constant')))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError('cannot read valid UTF-8 JSON') from exc

def write_json(path, data):
    with open(path, 'x', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write('\n')

def integer(value):
    return type(value) is int

def covering(spans, text, label_check):
    if not isinstance(spans, list):
        raise ContractError('spans must be an array')
    position = 0
    for span in spans:
        if not isinstance(span, dict) or not {'start', 'end'} <= span.keys():
            raise ContractError('invalid span fields')
        start, end = span['start'], span['end']
        if not integer(start) or not integer(end) or start != position or end <= start or end > len(text):
            raise ContractError('invalid span coverage or offset')
        label_check(span)
        position = end
    if position != len(text):
        raise ContractError('incomplete span coverage')
