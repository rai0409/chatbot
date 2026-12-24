"""Selection and cutover safety. Never contact a server or open an existing store."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from rag_core import store, vector_backend as vb


class TestQdrantDefault(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(config, "VECTORSTORE_DIR", str(self.root)))
        self.enterContext(patch.dict(os.environ, VECTOR_BACKEND="", APP_ENV="development",
                                     QDRANT_PATH="", QDRANT_URL=""))

    def test_new_development_store(self):
        self.assertEqual(vb.backend_name(), "qdrant")
        self.assertEqual(vb._connection_settings(), (str(self.root / "qdrant"), ""))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_chroma_file_blocks_implicit_switch_before_client_creation(self):
        os.environ.pop("VECTOR_BACKEND")
        os.environ["QDRANT_URL"] = "http://example.invalid:6333"
        marker = self.root / "chroma.sqlite3"
        marker.write_bytes(b"synthetic")
        with patch.object(vb, "_client") as client:
            with self.assertRaisesRegex(RuntimeError, "Existing Chroma"):
                store.get_vectorstore("probe", verify_embedding_fingerprint=False)
            self.assertFalse(vb.health()["qdrant"]["ok"])
            client.assert_not_called()
        self.assertEqual(marker.read_bytes(), b"synthetic")
        self.assertEqual(list(self.root.iterdir()), [marker])

    def test_old_parquet_layout_blocks_implicit_switch(self):
        for name in ("chroma-collections.parquet", "chroma-embeddings.parquet"):
            with self.subTest(name=name):
                marker = self.root / name
                marker.touch()
                with self.assertRaisesRegex(RuntimeError, "Existing Chroma"):
                    vb.backend_name()
                marker.unlink()

    def test_legacy_selection_rejected(self):
        os.environ.update(VECTOR_BACKEND=" Chroma ", QDRANT_PATH=str(self.root), QDRANT_URL="http://localhost")
        with self.assertRaisesRegex(ValueError, "VECTOR_BACKEND"):
            vb.backend_name()
        self.assertFalse(vb.health()["qdrant"]["ok"])
        with self.assertRaises(ValueError):
            vb._connection_settings()

    def test_invalid_selection_never_falls_back(self):
        os.environ["VECTOR_BACKEND"] = "qdrnat"
        with self.assertRaisesRegex(ValueError, "VECTOR_BACKEND"):
            vb.backend_name()
        self.assertFalse(vb.health()["qdrant"]["ok"])

    def test_explicit_qdrant_keeps_existing_endpoint(self):
        os.environ["VECTOR_BACKEND"] = " Qdrant "
        self.assertEqual(vb.backend_name(), "qdrant")
        self.assertEqual(vb._connection_settings(), ("", "http://127.0.0.1:6333"))

    def test_server_endpoint_is_preserved(self):
        os.environ.update(APP_ENV="production", QDRANT_URL="https://example.invalid:6333")
        self.assertEqual(vb._connection_settings(), ("", "https://example.invalid:6333"))

    def test_local_path_precedes_server(self):
        os.environ.update(QDRANT_PATH=str(self.root), QDRANT_URL="https://example.invalid:6333")
        self.assertEqual(vb._connection_settings()[0], str(self.root))

    def test_unconfigured_production_cannot_create_development_store(self):
        os.environ["APP_ENV"] = "production"
        with self.assertRaisesRegex(RuntimeError, "QDRANT_URL"):
            vb._connection_settings()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_default_local_query_and_delete_are_tenant_scoped(self):
        self.addCleanup(vb.close_clients)
        collection = store.get_vectorstore("scoped", verify_embedding_fingerprint=False)
        self.assertIsInstance(collection, vb.QdrantCollection)
        collection.upsert(
            ids=["row-a", "row-b"], documents=["alpha", "beta"],
            embeddings=[[1.0, 0.0], [0.0, 1.0]],
            metadatas=[{"tenant_id": "a"}, {"tenant_id": "b"}],
        )
        query = collection.query([[0.0, 1.0]], where={"tenant_id": "a"}, n_results=2)
        self.assertEqual(query["ids"], [["row-a"]])
        self.assertEqual(query["documents"], [["alpha"]])
        collection.delete(ids=["row-a", "row-b"], where={"tenant_id": "a"})
        self.assertEqual(collection.get(include=[])["ids"], ["row-b"])
        self.assertTrue((self.root / "qdrant").is_dir())

    def test_public_search_requires_searchable_and_tenant_even_without_type(self):
        self.addCleanup(vb.close_clients)
        c = store.get_vectorstore("public", verify_embedding_fingerprint=False)
        c.upsert(ids=["visible", "mail", "hidden", "other"], documents=["public", "m", "h", "o"],
                 embeddings=[[1., 0.]] * 4, metadatas=[
                     {"tenant_id": "a", "searchable": 1},
                     {"tenant_id": "a", "searchable": 1, "type": "email"},
                     {"tenant_id": "a", "searchable": 0},
                     {"tenant_id": "b", "searchable": 1}])
        where = {"$and": [{"tenant_id": "a"}, {"searchable": 1}, {"type": {"$ne": "email"}}]}
        self.assertEqual(c.query([[1., 0.]], where=where)["ids"], [["visible"]])

    def test_production_path_cannot_override_server(self):
        os.environ.update(APP_ENV="production", VECTOR_BACKEND="qdrant",
                          QDRANT_URL="http://localhost", QDRANT_PATH=str(self.root))
        with self.assertRaisesRegex(RuntimeError, "QDRANT_PATH"):
            vb._connection_settings()
        self.assertFalse(vb.health()["qdrant"]["ok"])
        self.assertEqual(list(self.root.iterdir()), [])
