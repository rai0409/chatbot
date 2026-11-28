"""Shared labels and strict JSON helpers."""
import hashlib
import json
import math

STRUCTURES = set('CONTENT HEADER SIGNATURE LEGAL_FOOTER SOCIAL SEPARATOR OTHER'.split())
RETENTIONS = {'KEEP', 'EXCLUDE', 'UNKNOWN'}
IMPORTANCES = {'CRITICAL', 'NORMAL', 'UNKNOWN'}
ACTIONS = {'KEEP', 'EXCLUDE', 'REVIEW'}
SPEECH = set('APPROVAL ACKNOWLEDGEMENT REJECTION REQUEST QUESTION ANSWER REPORT CORRECTION CANCELLATION CONDITION APOLOGY HOLD THANKS GREETING COMMITMENT'.split())

class ContractError(ValueError):
    pass

def canonical(value):
    def check(item):
        if item is None or type(item) in (bool, int, str):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is list:
            for element in item:
                check(element)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for element in item.values():
                check(element)
            return
        raise ContractError('invalid JSON value')
    check(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    except UnicodeError as exc:
        raise ContractError('invalid Unicode') from exc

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
            value = json.load(f, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ContractError('invalid JSON constant')))
            canonical(value)
            return value
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError('cannot read valid UTF-8 JSON') from exc

def write_json(path, data):
    canonical(data)
    encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n'
    with open(path, 'x', encoding='utf-8') as f:
        f.write(encoded)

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
