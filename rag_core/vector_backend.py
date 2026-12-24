"""Qdrant behind the Chroma collection interface used by this code base (v2_06).

store.get_vectorstore() defaults to Qdrant on new installations;
retrieval, ingestion and evaluation keep calling the Chroma-style methods
(query / get / upsert / add / delete / count / modify / metadata / name).

Connection: QDRANT_URL plus QDRANT_API_KEY, or
QDRANT_PATH for the embedded local mode (development only: no HNSW, no
quantization). Vectors are cosine; the collection is created on the first
upsert with the vector size of that batch.
Tuning (measured with eval.bench): QDRANT_HNSW_M, QDRANT_HNSW_EF_CONSTRUCT,
QDRANT_SEARCH_EF, QDRANT_QUANTIZATION=int8 (scalar, rescored).
2026-11-22: hnsw_ef = max(QDRANT_SEARCH_EF, limit); QDRANT_SEARCH_EXACT=true
(exact search), QDRANT_OVERSAMPLING (default 2.0, int8 rescoring). HNSW and
quantization settings only apply at creation: a collection created with other
values is reported once per process (warning in the log).

Ids: Qdrant needs UUIDs, so each string id becomes uuid5(id); the original id
is kept in the payload (_id). Chroma-style where clauses ($and, $or, equality,
$eq, $ne, $in, $nin, $gt/$gte/$lt/$lte) are translated to Qdrant filters.
Collection metadata (embedding fingerprint) is kept in Qdrant itself, in the
payload of one point of QDRANT_META_COLLECTION (default "_kuraden_meta"), so
every API node sees the same value; the sidecar JSON file under
VECTORSTORE_DIR/qdrant_meta/ is still written and read as a fallback.

Connection and resilience (stage 10): QDRANT_PREFER_GRPC=true uses gRPC
(port QDRANT_GRPC_PORT, default 6334), QDRANT_CA_CERT verifies a private CA
over https, transient errors are retried (QDRANT_RETRIES, default 2, with
backoff), upserts and deletes go in batches (QDRANT_UPSERT_BATCH, default
256), several query vectors use one batch request, collection existence is
cached for QDRANT_EXISTS_CACHE_SECONDS (default 60), and tenant_id is a
tenant-optimised payload index (Qdrant >= 1.11). health() is on /admin/health.
close_clients() closes the cached clients (application shutdown, CLIs, tests).
QDRANT_PATH is locked by one process: a second process gets a clear error
(use WEB_CONCURRENCY=1 or QDRANT_URL).
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional, Sequence

import config

_ID_NAMESPACE = uuid.UUID("6f1c3c58-6a8e-4c43-9a3e-2d6f0f9b1d10")
_ID_KEY = "_id"
_DOC_KEY = "_document"
_INDEXED_KEYWORD_FIELDS = ("tenant_id", "source_doc", "doc_id", "doc_type", "chunk_type", "chunk_role", "type", "quality", "index_generation")
_INDEXED_INTEGER_FIELDS = ("searchable", "chunk_index")

_CLIENT_LOCK = Lock()
_CLIENT: Dict[str, Any] = {}
# Keyed by (client, collection): a new client (other server or path) starts fresh.
_EXISTS: Dict[tuple, float] = {}
_META_CACHE: Dict[tuple, tuple] = {}
_TRANSIENT_NAMES = {
    "ResponseHandlingException", "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout",
    "PoolTimeout", "RemoteProtocolError", "TimeoutException", "_InactiveRpcError", "RpcError",
}

logger = logging.getLogger(__name__)


_ENV_WARNED: set = set()


def _warn_invalid_env(name: str, raw: str, default) -> None:
    if (name, raw) not in _ENV_WARNED:
        _ENV_WARNED.add((name, raw))
        logger.warning("invalid %s=%r; using %s", name, raw, default)


def _env_int(name: str, default: int) -> int:
    raw = str(os.getenv(name, "")).strip()
    try:
        return int(raw or default)
    except ValueError:
        _warn_invalid_env(name, raw, default)
        return default


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    return type(exc).__name__ in _TRANSIENT_NAMES


def with_retry(call, *args, **kwargs):
    """Run a Qdrant call, retrying connection/timeout errors with backoff."""
    retries = _env_int("QDRANT_RETRIES", 2)
    for attempt in range(retries + 1):
        try:
            return call(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if attempt >= retries or not _transient(exc):
                raise
            time.sleep(min(2.0, 0.2 * (2 ** attempt)))
    raise RuntimeError("unreachable")


def backend_name() -> str:
    selected = os.getenv("VECTOR_BACKEND", "").strip().lower()
    if selected:
        if selected not in {"qdrant", "chroma"}:
            raise ValueError("VECTOR_BACKEND must be qdrant or chroma")
        return selected
    # An old deployment may have QDRANT_URL set in its sample .env even
    # though all of its documents still live in the original store.
    root = Path(config.VECTORSTORE_DIR)
    for marker in ("chroma.sqlite3", "chroma-collections.parquet", "chroma-embeddings.parquet"):
        try:
            (root / marker).lstat()
        except FileNotFoundError:
            continue
        raise RuntimeError(
            "Existing Chroma data detected. Verify migration before selecting VECTOR_BACKEND explicitly."
        )
    return "qdrant"


def _connection_settings() -> tuple[str, str]:
    path = os.getenv("QDRANT_PATH", "").strip()
    url = os.getenv("QDRANT_URL", "").strip()
    if path or url:
        return path, url
    if os.getenv("VECTOR_BACKEND", "").strip().lower() == "qdrant":
        # Preserve the server address of explicit Qdrant deployments.
        return "", "http://127.0.0.1:6333"
    if backend_name() != "qdrant":
        raise RuntimeError("Set QDRANT_PATH or QDRANT_URL for the migration target")
    if os.getenv("APP_ENV", "").strip().lower() not in {"", "dev", "development", "local", "test"}:
        raise RuntimeError("Configure QDRANT_URL or QDRANT_PATH for this environment")
    return str(Path(config.VECTORSTORE_DIR) / "qdrant"), ""


def _client():
    from qdrant_client import QdrantClient

    path, url = _connection_settings()
    key = f"path:{path}" if path else f"url:{url}"
    with _CLIENT_LOCK:
        client = _CLIENT.get(key)
        if client is None:
            if path:
                client = _open_local_client(QdrantClient, path)
            else:
                kwargs: Dict[str, Any] = {
                    "url": url,
                    "api_key": os.getenv("QDRANT_API_KEY") or None,
                    "timeout": float(os.getenv("QDRANT_TIMEOUT_SECONDS", "30")),
                }
                if str(os.getenv("QDRANT_PREFER_GRPC", "")).strip().lower() in {"1", "true", "yes", "on"}:
                    kwargs["prefer_grpc"] = True
                    kwargs["grpc_port"] = _env_int("QDRANT_GRPC_PORT", 6334)
                ca = str(os.getenv("QDRANT_CA_CERT", "")).strip()
                try:
                    # Extra keyword arguments go to the HTTP client (verify = CA bundle).
                    client = QdrantClient(**kwargs, **({"verify": ca} if ca else {}))
                except TypeError:
                    client = QdrantClient(**kwargs)
            _CLIENT[key] = client
        return client


def _open_local_client(factory, path: str):
    """Open the embedded (QDRANT_PATH) client; its storage folder is locked by one process."""
    try:
        return factory(path=path)
    except RuntimeError as exc:
        if "already accessed" not in str(exc):
            raise
        raise RuntimeError(
            f"QDRANT_PATH={path} is already opened by another process. The embedded Qdrant mode is "
            "single-process: run the API with WEB_CONCURRENCY=1 (one worker) and no other CLI on the same "
            "path, or use a Qdrant server (QDRANT_URL) for several workers or nodes."
        ) from exc


def close_clients() -> None:
    """Close every cached Qdrant client and forget the per-client caches.

    Called at application shutdown (after the ingestion jobs have stopped) and by
    CLIs and tests, so the embedded mode releases its folder lock and the HTTP /
    gRPC connections are not left to the interpreter teardown.
    """
    with _CLIENT_LOCK:
        clients = list(_CLIENT.values())
        _CLIENT.clear()
        _EXISTS.clear()
        _META_CACHE.clear()
        for client in clients:
            close = getattr(client, "close", None)
            if close is None:
                continue
            try:
                close()
            except Exception:  # noqa: BLE001 - shutdown must close the remaining clients
                logger.warning("closing a Qdrant client failed", exc_info=True)


def health() -> Dict[str, Any]:
    started = time.monotonic()
    try:
        if backend_name() != "qdrant":
            return {}
        with_retry(_client().get_collections)
        return {"qdrant": {"ok": True, "ms": round((time.monotonic() - started) * 1000, 1)}}
    except Exception as exc:  # noqa: BLE001
        return {"qdrant": {"ok": False, "error": type(exc).__name__}}


def point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(_ID_NAMESPACE, str(chunk_id)))


def _scope_filter(ids, where):
    """One filter for ids AND where, so an id of another tenant never matches."""
    from qdrant_client import models

    must = []
    if ids is not None:
        must.append(models.HasIdCondition(has_id=[point_id(i) for i in ids]))
    extra = translate_where(where)
    if extra is not None:
        must.append(extra)
    return models.Filter(must=must) if must else None


def _validate_upsert_inputs(ids, documents, embeddings, metadatas) -> None:
    """Reject a malformed batch before anything is written (collection creation included)."""
    import math

    count = len(ids)
    if not (len(documents) == len(embeddings) == len(metadatas) == count):
        raise ValueError(
            f"upsert length mismatch: ids={count} documents={len(documents)} "
            f"embeddings={len(embeddings)} metadatas={len(metadatas)}"
        )
    seen = set()
    for chunk_id in ids:
        key = str(chunk_id)
        if not key.strip():
            raise ValueError("upsert id must be a non-empty string")
        if key in seen:
            raise ValueError(f"duplicate id in one upsert batch: {key}")
        seen.add(key)
    dim = len(embeddings[0])
    if dim < 1:
        raise ValueError("embedding must not be empty")
    for vector in embeddings:
        if len(vector) != dim:
            raise ValueError(f"embedding dimension mismatch in one upsert batch: {dim} vs {len(vector)}")
        for value in vector:
            if not math.isfinite(float(value)):
                raise ValueError("embedding contains a non-finite value")


# --- where translation -----------------------------------------------------------------


def translate_where(where: Optional[Dict[str, Any]]):
    """Chroma where dict -> qdrant_client.models.Filter (None for no filter)."""
    from qdrant_client import models

    def _field(key: str, cond: Any) -> List[Any]:
        if not isinstance(cond, dict):
            cond = {"$eq": cond}
        must: List[Any] = []
        must_not: List[Any] = []
        for op, value in cond.items():
            if op == "$eq":
                must.append(models.FieldCondition(key=key, match=models.MatchValue(value=value)))
            elif op == "$ne":
                must_not.append(models.FieldCondition(key=key, match=models.MatchValue(value=value)))
            elif op == "$in":
                must.append(models.FieldCondition(key=key, match=models.MatchAny(any=list(value))))
            elif op == "$nin":
                must_not.append(models.FieldCondition(key=key, match=models.MatchAny(any=list(value))))
            elif op in {"$gt", "$gte", "$lt", "$lte"}:
                must.append(models.FieldCondition(key=key, range=models.Range(**{op[1:]: value})))
            else:
                raise ValueError(f"unsupported where operator {op}")
        if must_not:
            return [models.Filter(must=must or None, must_not=must_not)]
        return must

    def _node(node: Dict[str, Any]):
        if "$and" in node:
            return models.Filter(must=[_node(n) for n in node["$and"]])
        if "$or" in node:
            return models.Filter(should=[_node(n) for n in node["$or"]])
        conditions: List[Any] = []
        for key, cond in node.items():
            conditions.extend(_field(key, cond))
        return models.Filter(must=conditions)

    if not where:
        return None
    return _node(where)


# --- search and collection settings -----------------------------------------------------


def _env_float(name: str, default: float) -> float:
    raw = str(os.getenv(name, "")).strip()
    try:
        return float(raw or default)
    except ValueError:
        _warn_invalid_env(name, raw, default)
        return default


def _env_bool(name: str) -> bool:
    return str(os.getenv(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def search_params(limit: int):
    """SearchParams of one query.

    hnsw_ef is max(QDRANT_SEARCH_EF, limit): an ef below the number of results
    asked for cannot return that many good neighbours. QDRANT_SEARCH_EXACT=true
    searches without the HNSW index (exact; for measuring recall or small
    collections). With QDRANT_QUANTIZATION=int8 the quantized search is
    rescored with the full vectors, oversampled QDRANT_OVERSAMPLING (2.0) times."""
    from qdrant_client import models

    quantized = str(os.getenv("QDRANT_QUANTIZATION", "")).strip().lower() == "int8"
    oversampling = max(1.0, _env_float("QDRANT_OVERSAMPLING", 2.0))
    return models.SearchParams(
        hnsw_ef=max(_env_int("QDRANT_SEARCH_EF", 128), int(limit)),
        exact=_env_bool("QDRANT_SEARCH_EXACT"),
        quantization=models.QuantizationSearchParams(rescore=True, oversampling=oversampling) if quantized else None,
    )


def _desired_collection_settings() -> Dict[str, Any]:
    return {
        "hnsw_m": _env_int("QDRANT_HNSW_M", 16),
        "hnsw_ef_construct": _env_int("QDRANT_HNSW_EF_CONSTRUCT", 128),
        "quantization": "int8" if str(os.getenv("QDRANT_QUANTIZATION", "")).strip().lower() == "int8" else "",
    }


def _actual_collection_settings(info) -> Dict[str, Any]:
    config_ = getattr(info, "config", None)
    hnsw = getattr(config_, "hnsw_config", None)
    quant = getattr(config_, "quantization_config", None)
    quant_name = ""
    if quant is not None:
        scalar = getattr(quant, "scalar", None)
        kind = str(getattr(scalar, "type", "") or "").lower()
        quant_name = "int8" if "int8" in kind else (type(quant).__name__ or "other")
    return {
        "hnsw_m": getattr(hnsw, "m", None),
        "hnsw_ef_construct": getattr(hnsw, "ef_construct", None),
        "quantization": quant_name,
    }


def collection_settings_drift(info) -> Dict[str, Dict[str, Any]]:
    """{setting: {"env": ..., "collection": ...}} for settings that differ.

    QDRANT_HNSW_M / QDRANT_HNSW_EF_CONSTRUCT / QDRANT_QUANTIZATION only apply
    when a collection is created; changing them later does nothing until the
    collection is rebuilt (or updated with update_collection)."""
    desired = _desired_collection_settings()
    actual = _actual_collection_settings(info)
    drift: Dict[str, Dict[str, Any]] = {}
    for key, wanted in desired.items():
        have = actual.get(key)
        if have is None:  # the server did not report it
            continue
        if have != wanted:
            drift[key] = {"env": wanted, "collection": have}
    return drift


_DRIFT_WARNED: set = set()


# --- collection --------------------------------------------------------------------------


class QdrantCollection:
    def __init__(self, name: str, *, client=None):
        self.name = name
        self._client = client or _client()

    @property
    def _cache_key(self) -> tuple:
        return (id(self._client), self.name)

    # metadata (shared in Qdrant, sidecar file as fallback) ------------------------------
    def _meta_path(self) -> Path:
        return Path(config.VECTORSTORE_DIR) / "qdrant_meta" / f"{self.name}.json"

    @staticmethod
    def _meta_collection() -> str:
        return str(os.getenv("QDRANT_META_COLLECTION", "_kuraden_meta")).strip() or "_kuraden_meta"

    def _remote_meta(self) -> Optional[Dict[str, Any]]:
        cached = _META_CACHE.get(self._cache_key)
        if cached and time.monotonic() - cached[0] < 30:
            return dict(cached[1])
        try:
            meta_name = self._meta_collection()
            if not self._client.collection_exists(meta_name):
                return None
            records = with_retry(self._client.retrieve, meta_name, ids=[point_id(self.name)], with_payload=True)
        except Exception:  # noqa: BLE001 - fall back to the sidecar file
            return None
        if not records:
            return None
        meta = json.loads(str((records[0].payload or {}).get("metadata") or "{}"))
        _META_CACHE[self._cache_key] = (time.monotonic(), meta)
        return dict(meta)

    def _write_remote_meta(self, meta: Dict[str, Any]) -> None:
        from qdrant_client import models

        meta_name = self._meta_collection()
        if not self._client.collection_exists(meta_name):
            self._client.create_collection(
                collection_name=meta_name, vectors_config=models.VectorParams(size=1, distance=models.Distance.DOT)
            )
        point = models.PointStruct(
            id=point_id(self.name),
            vector=[1.0],
            payload={"collection": self.name, "metadata": json.dumps(meta, ensure_ascii=False)},
        )
        with_retry(self._client.upsert, meta_name, points=[point], wait=True)
        _META_CACHE[self._cache_key] = (time.monotonic(), dict(meta))

    def _sidecar_meta(self) -> Dict[str, Any]:
        try:
            return json.loads(self._meta_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    @property
    def metadata(self) -> Dict[str, Any]:
        remote = self._remote_meta()
        return remote if remote is not None else self._sidecar_meta()

    def modify(self, metadata: Optional[Dict[str, Any]] = None, **_ignored) -> None:
        merged = {**self.metadata, **dict(metadata or {})}
        try:
            self._write_remote_meta(merged)
        except Exception:  # noqa: BLE001
            logger.warning("qdrant collection metadata kept only in the sidecar file (%s)", self.name)
        path = self._meta_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    # lifecycle ----------------------------------------------------------------------------
    def exists(self) -> bool:
        # Positive answers are cached: query() used to ask the server on every call.
        seen = _EXISTS.get(self._cache_key)
        if seen is not None and time.monotonic() - seen < _env_int("QDRANT_EXISTS_CACHE_SECONDS", 60):
            return True
        found = bool(with_retry(self._client.collection_exists, self.name))
        if found:
            _EXISTS[self._cache_key] = time.monotonic()
        else:
            _EXISTS.pop(self._cache_key, None)
        return found

    def _ensure(self, dim: int) -> None:
        from qdrant_client import models

        if self.exists():
            return
        quantization = None
        if str(os.getenv("QDRANT_QUANTIZATION", "")).strip().lower() == "int8":
            quantization = models.ScalarQuantization(
                scalar=models.ScalarQuantizationConfig(type=models.ScalarType.INT8, always_ram=True)
            )
        self._client.create_collection(
            collection_name=self.name,
            vectors_config=models.VectorParams(size=int(dim), distance=models.Distance.COSINE),
            hnsw_config=models.HnswConfigDiff(
                m=int(os.getenv("QDRANT_HNSW_M", "16")),
                ef_construct=int(os.getenv("QDRANT_HNSW_EF_CONSTRUCT", "128")),
            ),
            quantization_config=quantization,
        )
        _EXISTS[self._cache_key] = time.monotonic()
        for field in _INDEXED_KEYWORD_FIELDS:
            schema: Any = models.PayloadSchemaType.KEYWORD
            if field == "tenant_id":
                try:
                    # Tenant-optimised index: points of one tenant are stored
                    # together and tenant-filtered search is faster (>= 1.11).
                    schema = models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD, is_tenant=True)
                except (AttributeError, TypeError):
                    schema = models.PayloadSchemaType.KEYWORD
            try:
                self._client.create_payload_index(self.name, field_name=field, field_schema=schema)
            except Exception:  # noqa: BLE001 - older server without is_tenant
                self._client.create_payload_index(self.name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD)
        for field in _INDEXED_INTEGER_FIELDS:
            self._client.create_payload_index(self.name, field_name=field, field_schema=models.PayloadSchemaType.INTEGER)

    def _warn_config_drift_once(self) -> None:
        if self._cache_key in _DRIFT_WARNED:
            return
        _DRIFT_WARNED.add(self._cache_key)
        try:
            info = with_retry(self._client.get_collection, self.name)
            drift = collection_settings_drift(info)
        except Exception as exc:  # noqa: BLE001 - only a diagnostic (external call), logged
            logger.warning("qdrant collection %s: index settings drift check skipped: %s", self.name, type(exc).__name__)
            return
        if drift:
            logger.warning(
                "qdrant collection %s was created with other index settings than the environment %s; "
                "they only apply at creation (rebuild the collection to change them)",
                self.name, json.dumps(drift, ensure_ascii=False, default=str),
            )

    def count(self) -> int:
        if not self.exists():
            return 0
        return int(with_retry(self._client.count, self.name, exact=True).count)

    # writes --------------------------------------------------------------------------------
    def upsert(self, ids: Sequence[str], documents: Sequence[str], embeddings: Sequence[Sequence[float]], metadatas: Sequence[Dict[str, Any]]) -> None:
        from qdrant_client import models

        if not ids:
            return
        _validate_upsert_inputs(ids, documents, embeddings, metadatas)
        self._ensure(len(embeddings[0]))
        points = [
            models.PointStruct(
                id=point_id(chunk_id),
                vector=list(map(float, vector)),
                payload={**dict(meta or {}), _ID_KEY: str(chunk_id), _DOC_KEY: str(doc or "")},
            )
            for chunk_id, doc, vector, meta in zip(ids, documents, embeddings, metadatas)
        ]
        batch = max(1, _env_int("QDRANT_UPSERT_BATCH", 256))
        for start in range(0, len(points), batch):
            with_retry(self._client.upsert, self.name, points=points[start:start + batch], wait=True)

    add = upsert

    def delete(self, ids: Optional[Sequence[str]] = None, where: Optional[Dict[str, Any]] = None) -> None:
        from qdrant_client import models

        # An empty id list deletes nothing; ids and where are applied together.
        if ids is not None and len(ids) == 0:
            return
        if ids is None and not where:
            return
        if not self.exists():
            return
        if ids is None:
            parts = [None]
        else:
            batch = max(1, _env_int("QDRANT_UPSERT_BATCH", 256))
            id_list = list(ids)
            parts = [id_list[start:start + batch] for start in range(0, len(id_list), batch)]
        for part in parts:
            selector = models.FilterSelector(filter=_scope_filter(part, where))
            with_retry(self._client.delete, self.name, points_selector=selector, wait=True)

    def update(
        self,
        ids: Sequence[str],
        metadatas: Optional[Sequence[Dict[str, Any]]] = None,
        documents=None,
        embeddings=None,
    ) -> None:
        """Merge metadata into existing points; text and vector stay as they are."""
        if documents is not None or embeddings is not None:
            raise NotImplementedError("QdrantCollection.update only changes metadata")
        if not ids or metadatas is None:
            return
        if len(metadatas) != len(ids):
            raise ValueError(f"update length mismatch: ids={len(ids)} metadatas={len(metadatas)}")
        if not self.exists():
            return
        pids = [point_id(i) for i in ids]
        batch = max(1, _env_int("QDRANT_UPSERT_BATCH", 256))
        found = set()
        for start in range(0, len(pids), batch):
            records = with_retry(
                self._client.retrieve, self.name, ids=pids[start:start + batch], with_payload=False, with_vectors=False
            )
            found.update(str(record.id) for record in records)
        for pid, meta in zip(pids, metadatas):
            if pid not in found:
                continue
            payload = {k: v for k, v in dict(meta or {}).items() if k not in (_ID_KEY, _DOC_KEY)}
            if payload:
                with_retry(self._client.set_payload, self.name, payload=payload, points=[pid], wait=True)

    # reads -----------------------------------------------------------------------------------
    @staticmethod
    def _split(payload: Dict[str, Any]) -> tuple[str, str, Dict[str, Any]]:
        meta = dict(payload or {})
        chunk_id = str(meta.pop(_ID_KEY, ""))
        document = str(meta.pop(_DOC_KEY, ""))
        return chunk_id, document, meta

    def query(self, query_embeddings: Sequence[Sequence[float]], n_results: int = 10, where=None, include=None, **_ignored) -> Dict[str, Any]:
        from qdrant_client import models

        out: Dict[str, List[List[Any]]] = {"ids": [], "documents": [], "metadatas": [], "distances": []}
        if not self.exists():
            for key in out:
                out[key] = [[] for _ in query_embeddings]
            return out
        self._warn_config_drift_once()
        params = search_params(int(n_results))
        query_filter = translate_where(where)
        vectors = [list(map(float, v)) for v in query_embeddings]
        responses = None
        if len(vectors) > 1 and hasattr(self._client, "query_batch_points"):
            # One round trip for several query vectors.
            requests = [
                models.QueryRequest(query=v, limit=int(n_results), filter=query_filter, params=params, with_payload=True)
                for v in vectors
            ]
            responses = with_retry(self._client.query_batch_points, self.name, requests=requests)
        if responses is None:
            responses = [
                with_retry(
                    self._client.query_points,
                    self.name,
                    query=v,
                    limit=int(n_results),
                    query_filter=query_filter,
                    search_params=params,
                    with_payload=True,
                )
                for v in vectors
            ]
        for response in responses:
            ids, docs, metas, dists = [], [], [], []
            for point in response.points:
                chunk_id, document, meta = self._split(point.payload)
                ids.append(chunk_id)
                docs.append(document)
                metas.append(meta)
                dists.append(1.0 - float(point.score))  # cosine distance, as Chroma reports
            out["ids"].append(ids)
            out["documents"].append(docs)
            out["metadatas"].append(metas)
            out["distances"].append(dists)
        return out

    def get(self, ids: Optional[Sequence[str]] = None, where=None, include=None, limit: Optional[int] = None, offset: Optional[int] = None, **_ignored) -> Dict[str, Any]:
        out: Dict[str, List[Any]] = {"ids": [], "documents": [], "metadatas": []}
        # include=["embeddings"] returns vectors too (evaluation and migration
        # read the embedding size this way).
        with_vectors = bool(include and "embeddings" in include)
        if with_vectors:
            out["embeddings"] = []
        if ids is not None and len(ids) == 0:
            return out
        if not self.exists():
            return out
        skip = max(0, int(offset or 0))
        want = int(limit) if limit else None
        if ids is not None and not where:
            records = list(
                with_retry(
                    self._client.retrieve, self.name, ids=[point_id(i) for i in ids], with_payload=True, with_vectors=with_vectors
                )
            )
        else:
            # ids and where in one filter: an id of another tenant is never returned.
            scope = _scope_filter(ids, where)
            need = None if want is None else skip + want
            page = 256 if need is None else max(1, min(256, need))
            records, cursor = [], None
            while True:
                batch, cursor = with_retry(
                    self._client.scroll,
                    self.name,
                    scroll_filter=scope,
                    limit=page,
                    offset=cursor,
                    with_payload=True,
                    with_vectors=with_vectors,
                )
                records.extend(batch)
                if cursor is None or (need is not None and len(records) >= need):
                    break
        records = records[skip:]
        if want is not None:
            records = records[:want]
        for record in records:
            chunk_id, document, meta = self._split(record.payload)
            out["ids"].append(chunk_id)
            out["documents"].append(document)
            out["metadatas"].append(meta)
            if with_vectors:
                out["embeddings"].append(list(record.vector or []))
        return out


def get_collection(name: str, *, create_if_missing: bool = True) -> QdrantCollection:
    collection = QdrantCollection(name)
    if not create_if_missing and not collection.exists():
        raise ValueError(f"qdrant collection {name} does not exist")
    return collection
