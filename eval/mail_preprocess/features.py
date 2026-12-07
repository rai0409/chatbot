"""Deterministic text, Japanese and within-mail context features."""
import itertools
import re
import unicodedata
from collections import Counter

from .units import make_units

PATTERNS = {
    'approval': r'承知|了解|承認|問題ありません', 'negation': r'不要|いいえ|拒否|できません|ません',
    'request': r'お願い|依頼|ください|必要|義務', 'question': r'[?？]|確認|でしょうか',
    'correction': r'訂正|変更|取消|取り消|キャンセル', 'condition': r'条件|場合|ただし|除き',
    'apology': r'申し訳|すみません|お詫び', 'hold': r'保留|検討中|お待ち',
    'greeting': r'こんにちは|お世話|ありがとう|よろしく', 'commitment': r'予定|いたします|対応します|約束',
    'date_time': r'\d{1,4}[/年-]\d{1,2}|\d{1,2}月\d{1,2}日|\d{1,2}[:時]\d{0,2}|[月火水木金土日]曜日',
    'amount': r'\d[\d,]*(?:円|万円|個|件|台)',
    'contact': r'[\w.+-]+@[\w.-]+\.[a-z]{2,}|https?://\S+|\d{2,4}[- ]\d{2,4}[- ]\d{3,4}',
    'identifier': r'(?:注文|受付|番号|id|no\.?)[\s:：#-]*[a-z0-9-]{3,}',
}


def normalize(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


def placeholder(text):
    text = re.sub(r'(?<![\d-])(?:\+?\d{1,3}[- ]?)?0\d{1,4}[- ]\d{1,4}[- ]\d{3,4}(?![\d-])', '<PHONE>', text)
    text = re.sub(r'(?i)(注文|受付|番号|id|no\.?)([\s:：#-]*)([a-z0-9-]*\d[a-z0-9-]*)', r'\1\2<ID>', text)
    text = re.sub(r'\d{1,4}[/年-]\d{1,2}(?:[/月-]\d{1,2}日?)?|\d{1,2}月\d{1,2}日', '<DATE>', text)
    text = re.sub(r'\d{1,2}[:時]\d{1,2}(?:分)?', '<TIME>', text)
    text = re.sub(r'\d[\d,]*(?=円|万円)', '<AMOUNT>', text)
    return re.sub(r'\d+', '<NUM>', text)


def ngrams(text):
    variants = {'raw_1_3': (text, 1, 3), 'raw_3_5': (text, 3, 5), 'placeholder_1_3': (placeholder(text), 1, 3), 'placeholder_3_5': (placeholder(text), 3, 5)}
    return {name: Counter(value[i:i+n] for n in range(low, high + 1) for i in range(max(0, len(value)-n+1))) for name, (value, low, high) in variants.items()}


def shape(c):
    if c.isdigit(): return 'D'
    if '\u3040' <= c <= '\u309f': return 'H'
    if '\u30a0' <= c <= '\u30ff': return 'K'
    if '\u4e00' <= c <= '\u9fff': return 'J'
    if c.isascii() and c.isalpha(): return 'A'
    if c.isspace(): return 'W'
    return 'P'


def structural(text):
    stripped = text.strip()
    return {'quote_depth': len(re.match(r'^\s*(>*)', text).group(1)), 'header_candidate': int(bool(re.match(r'(?i)^(from|to|cc|subject|date|差出人|件名)\s*[:：]', stripped))), 'signature_candidate': int(bool(re.search(r'署名|株式会社|内線|電話|tel:', stripped, re.I))), 'separator_candidate': int(bool(re.fullmatch(r'([-=_*])\1{2,}', stripped)))}


def extract(record):
    text = record['text']; subject = normalize(record['subject']); units = make_units(record['mail_id'], text)
    lines = []
    for u in units:
        start = u['start']
        if text[start] in '\r\n':
            lines.append('')
        else:
            left = max(text.rfind('\n', 0, start), text.rfind('\r', 0, start)) + 1
            end = re.search(r'[\r\n]', text[start:])
            right = start + end.start() if end else len(text)
            lines.append(text[left:right])
    structures = [structural(line) for line in lines]
    rows = []
    for i, unit in enumerate(units):
        raw = text[unit['start']:unit['end']]; norm = normalize(raw); length = len(raw)
        counts = Counter(shape(c) for c in raw)
        nonspace = sum(not c.isspace() for c in raw)
        dense = {'raw_length': length, 'non_whitespace': nonspace, 'position_start': unit['start']/len(text), 'position_end': (len(text)-unit['end'])/len(text), 'ascii_ratio': sum(c.isascii() for c in raw)/length, 'japanese_ratio': sum(counts[x] for x in 'HKJ')/length, 'digit_ratio': counts['D']/length, 'symbol_ratio': sum(unicodedata.category(c).startswith(('P','S')) for c in raw)/length, 'line_length': len(lines[i]), 'leading_whitespace': int(bool(raw and raw[0].isspace())), 'trailing_whitespace': int(bool(raw and raw[-1].isspace())), 'preceding_newline': int(unit['start'] > 0 and text[unit['start']-1] in '\r\n'), 'following_newline': int(unit['end'] < len(text) and text[unit['end']] in '\r\n'), 'previous_blank_line': int(bool(re.search(r'(?:\r?\n)[ \t]*(?:\r?\n)$', text[:unit['start']]))), 'next_blank_line': int(bool(re.match(r'[ \t]*(?:\r?\n)[ \t]*(?:\r?\n)', text[unit['end']:])))}
        dense.update(structures[i]); dense.update({'japanese_'+name: int(bool(re.search(pattern, norm, re.I))) for name, pattern in PATTERNS.items()})
        a, b = set(norm), set(subject); dense['subject_char_jaccard'] = len(a & b)/len(a | b) if a | b else 0.0
        for delta in (-2, -1, 1, 2):
            context = structures[i+delta] if 0 <= i+delta < len(units) else None
            dense[f'context_{delta}_exists'] = int(context is not None)
            for key in ('quote_depth', 'header_candidate', 'signature_candidate', 'separator_candidate'):
                dense[f'context_{delta}_{key}'] = context[key] if context is not None else 0
        pattern = ''.join(k for k, _ in itertools.groupby(map(shape, raw)))
        categorical = {'shape': pattern}
        for size in (4, 8, 16):
            categorical[f'prefix_{size}'] = norm[:size]; categorical[f'suffix_{size}'] = norm[-size:]
        rows.append({'unit': unit, 'dense': dense, 'categorical': categorical})
    return rows
