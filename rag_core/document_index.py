"""Authenticate complete raw rows before any search-specific metadata mutations."""
from __future__ import annotations

import hashlib
import hmac
import json
import os

PROOF = "_document_proof"


def signing_key() -> bytes:
    key = os.getenv("DOCUMENT_INDEX_KEY", "").strip().encode()
    if len(key) < 32:
        raise ValueError("DOCUMENT_INDEX_KEY must contain at least 32 bytes")
    return key


def proof(key: bytes, lane: str, row: dict) -> str:
    # Include every field, including the full content, collection, stable document
    # UID, chunk ID and ledger-issued indexing generation. The vector backend
    # serializes some fields differently, so authenticate each representation.
    payload = json.dumps(["document-index-v1", lane, row], ensure_ascii=False, sort_keys=True,
                         allow_nan=False, separators=(",", ":")).encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def authentic(row: dict, lane: str) -> bool:
    raw = dict(row)
    tag = raw.pop(PROOF, None)
    try:
        return isinstance(tag, str) and hmac.compare_digest(tag, proof(signing_key(), lane, raw))
    except (ValueError, TypeError, RecursionError):
        return False
