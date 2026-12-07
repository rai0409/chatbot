"""Raw, annotation-independent units and separate intersection targets."""
import re
from collections import Counter

BOUNDARY = re.compile(r'\r\n|\r|\n|[。！？!?]')


def make_units(mail_id, text):
    units = []
    start = 0
    for match in BOUNDARY.finditer(text):
        end = match.end()
        units.append({'mail_id': mail_id, 'unit_index': len(units), 'start': start, 'end': end})
        start = end
    if start < len(text):
        units.append({'mail_id': mail_id, 'unit_index': len(units), 'start': start, 'end': len(text)})
    return units


def targets(record, units):
    result = []
    for unit in units:
        structure, retention = Counter(), Counter()
        critical = 0
        for span in record['spans']:
            start, end = max(span['start'], unit['start']), min(span['end'], unit['end'])
            if start >= end:
                continue
            count = sum(not c.isspace() for c in record['text'][start:end])
            if count:
                structure[span['structure']] += count
                retention[span['retention']] += count
                if span.get('importance') == 'CRITICAL':
                    critical += count
        target = 'KEEP' if retention['KEEP'] else 'UNKNOWN' if retention['UNKNOWN'] else 'EXCLUDE' if retention['EXCLUDE'] else None
        result.append({'mail_id': unit['mail_id'], 'unit_index': unit['unit_index'], 'structure_counts': dict(sorted(structure.items())), 'retention_counts': dict(sorted(retention.items())), 'retention_target': target, 'non_whitespace': sum(retention.values()), 'critical_characters': critical})
    return result
