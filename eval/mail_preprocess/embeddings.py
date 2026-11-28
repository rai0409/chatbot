"""Offline Ruri-v3 embeddings, scoped to a single comparison invocation."""
from pathlib import Path
import os
from .contracts import ContractError
from .units import make_units

PREFIX = 'トピック: '


def input_parts(record):
    text = record['text']; units = make_units(record['mail_id'], text)
    values = [text[u['start']:u['end']] for u in units]
    return [{'mail_id': record['mail_id'], 'unit_index': i, 'target': value,
             'subject': record['subject'], 'before': values[max(0, i-2):i], 'after': values[i+1:i+3]} for i, value in enumerate(values)]


class LocalRuri:
    def __init__(self, path, device='cpu'):
        if device != 'cpu' or not Path(path).is_dir(): raise ContractError('local Ruri model unavailable')
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
        from sentence_transformers import SentenceTransformer
        self.model = SentenceTransformer(str(Path(path).resolve()), device=device, local_files_only=True)
        self.model.eval(); self.model.max_seq_length = 512
        if self.model.get_sentence_embedding_dimension() != 512: raise ContractError('invalid embedding dimension')
        self.tokenizer = self.model.tokenizer; self.path = str(Path(path).resolve()); self.cache = {}

    def prepare(self, part, mode):
        if mode not in ('UNIT', 'CONTEXT'): raise ContractError('unknown Ruri input mode')
        tokenizer = self.tokenizer
        def count(value): return len(tokenizer.encode(value, add_special_tokens=True))
        # Reserve room for the prefix and fixed target marker before adding any context.
        marker = PREFIX + ('対象: ' if mode == 'CONTEXT' else '')
        target = part['target']; allowed = max(1, 512 - count(marker) - 4)
        tokens = tokenizer.encode(target, add_special_tokens=False)
        truncated = len(tokens) > allowed
        target = tokenizer.decode(tokens[:allowed], skip_special_tokens=True) if truncated else target
        result = marker + target
        if mode == 'CONTEXT':
            extras = [('件名', part['subject'])] + [('前', x) for x in reversed(part['before'])] + [('後', x) for x in part['after']]
            for key, value in extras:
                suffix = '\n' + key + ': ' + value
                if count(result + suffix) <= 512: result += suffix
                elif value: truncated = True
        if count(result) > 512:
            truncated = True
            ids = tokenizer.encode(result, add_special_tokens=False)[:510]
            result = tokenizer.decode(ids, skip_special_tokens=True)
        return result, truncated

    def encode(self, records):
        import numpy as np
        parts = [part for r in records for part in input_parts(r)]
        for mode in ('UNIT', 'CONTEXT'):
            inputs = [self.prepare(part, mode) for part in parts]
            vectors = self.model.encode([x[0] for x in inputs], batch_size=16, show_progress_bar=False, normalize_embeddings=True, convert_to_numpy=True)
            if vectors.shape != (len(parts), 512) or not np.isfinite(vectors).all(): raise ContractError('invalid Ruri embedding')
            self.cache[mode] = {(p['mail_id'], p['unit_index']): vectors[i] for i, p in enumerate(parts)}
            self.cache[mode+'_truncated'] = sum(x[1] for x in inputs)
            self.cache[mode+'_truncation'] = [{'mail_id': p['mail_id'], 'unit_index': p['unit_index'], 'truncated': inputs[i][1]} for i, p in enumerate(parts)]
        return self.cache
