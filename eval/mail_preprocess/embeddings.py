"""Offline Ruri-v3 embeddings, scoped to a single comparison invocation."""
from pathlib import Path
import hashlib
import json
import importlib.metadata
import os
from .contracts import ContractError
from .units import make_units

PREFIX = 'トピック: '
MODEL_ID = 'cl-nagoya/ruri-v3-130m'
REVISION = 'e3114c6ee10dbab8b4b235fbc6dcf9dd4d5ac1a6'


def inspect_model(path):
    root = Path(path)
    if not root.is_dir(): raise ContractError('local model directory unavailable')
    required = ('config.json', 'modules.json', 'sentence_bert_config.json', 'tokenizer.json', 'tokenizer_config.json', 'model.safetensors', '1_Pooling/config.json')
    digests = {}
    for name in required:
        source = root / name
        if not source.is_file() or source.stat().st_size == 0: raise ContractError('model file missing or empty')
        h = hashlib.sha256()
        with source.open('rb') as f:
            for block in iter(lambda: f.read(1024*1024), b''): h.update(block)
        digests[name] = h.hexdigest()
    try:
        config = json.loads((root/'config.json').read_text(encoding='utf-8'))
        pooling = json.loads((root/'1_Pooling/config.json').read_text(encoding='utf-8'))
        tokenizer = json.loads((root/'tokenizer.json').read_text(encoding='utf-8'))
        modules = json.loads((root/'modules.json').read_text(encoding='utf-8'))
        json.loads((root/'tokenizer_config.json').read_text(encoding='utf-8'))
        json.loads((root/'sentence_bert_config.json').read_text(encoding='utf-8'))
        weights = root/'model.safetensors'
        with weights.open('rb') as f:
            length = int.from_bytes(f.read(8), 'little')
            if length <= 0 or length > 16*1024*1024 or length + 8 >= weights.stat().st_size: raise ContractError('invalid model weights')
            header = json.loads(f.read(length).decode('utf-8'))
        if not isinstance(header, dict) or not isinstance(config, dict) or not isinstance(pooling, dict) or not isinstance(tokenizer, dict): raise ContractError('invalid model configuration')
        tensors = [entry for key, entry in header.items() if key != '__metadata__']
        if not tensors or any(not isinstance(t, dict) or not isinstance(t.get('data_offsets'), list) or len(t['data_offsets']) != 2 or any(type(x) is not int for x in t['data_offsets']) or not 0 <= t['data_offsets'][0] <= t['data_offsets'][1] <= weights.stat().st_size-length-8 for t in tensors): raise ContractError('invalid model weights')
    except (OSError, UnicodeError, json.JSONDecodeError) as exc: raise ContractError('invalid model configuration') from exc
    if ('ruri-v3-pt-130m' not in config.get('_name_or_path', '') or config.get('hidden_size') != 512 or pooling.get('word_embedding_dimension') != 512 or not pooling.get('pooling_mode_mean_tokens') or any(pooling.get(key, False) for key in ('pooling_mode_cls_token', 'pooling_mode_max_tokens', 'pooling_mode_mean_sqrt_len_tokens', 'pooling_mode_weightedmean_tokens', 'pooling_mode_lasttoken')) or not isinstance(tokenizer.get('model'), dict) or not isinstance(modules, list) or not any('Pooling' in module.get('type','') for module in modules if isinstance(module, dict))):
        raise ContractError('model configuration mismatch')
    return {'expected_model_id': MODEL_ID, 'expected_revision': REVISION, 'sha256': digests, 'hidden_size': config['hidden_size'], 'pooling': pooling, 'provenance_status': 'UNVERIFIED_NO_INDEPENDENT_HASH_MANIFEST'}


def input_parts(record):
    text = record['text']; units = make_units(record['mail_id'], text)
    values = [text[u['start']:u['end']] for u in units]
    return [{'mail_id': record['mail_id'], 'unit_index': i, 'target': value,
             'subject': record['subject'], 'before': values[max(0, i-2):i], 'after': values[i+1:i+3]} for i, value in enumerate(values)]


class LocalRuri:
    def __init__(self, path, device='cpu'):
        if device != 'cpu' or not Path(path).is_dir(): raise ContractError('local Ruri model unavailable')
        self.identity = inspect_model(path)
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
        from sentence_transformers import SentenceTransformer
        self.model = SentenceTransformer(str(Path(path).resolve()), device=device, local_files_only=True)
        self.model.eval(); self.model.max_seq_length = 512
        if self.model.get_sentence_embedding_dimension() != 512: raise ContractError('invalid embedding dimension')
        self.tokenizer = self.model.tokenizer; self.path = str(Path(path).resolve()); self.cache = {}

    def metadata(self):
        return {'identity': self.identity, 'sentence_transformers_version': importlib.metadata.version('sentence-transformers'), 'torch_version': importlib.metadata.version('torch'), 'local_files_only': True, 'actual_dimensions': self.model.get_sentence_embedding_dimension(), 'actual_max_tokens': self.model.max_seq_length, 'actual_device': str(self.model.device), 'actual_pooling': self.identity['pooling']}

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
