import unittest
from unittest.mock import patch

from fastapi import HTTPException
from qdrant_client import QdrantClient

from DocPilot.backend.app.api.workspaces import (
    acquire_workspace_lock,
    compute_content_hash,
    inspect_hf_dataset_schema,
)
from pilotcore.retrieval.backends.base import IndexConfig
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend


class TestCorpusWorkspaces(unittest.TestCase):
    def test_acquire_workspace_lock_mutex_prevents_race(self):
        with acquire_workspace_lock("ws_test_lock"):
            with self.assertRaises(HTTPException) as ctx:
                with acquire_workspace_lock("ws_test_lock"):
                    pass
            self.assertEqual(ctx.exception.status_code, 409)

        # Released cleanly after exit
        with acquire_workspace_lock("ws_test_lock"):
            pass

    def test_compute_content_hash_deterministic(self):
        h1 = compute_content_hash(b"fiscal year 2026 report")
        h2 = compute_content_hash(b"fiscal year 2026 report")
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)

    def test_inspect_hf_dataset_schema_auto_suggests_columns(self):
        fake_rows = iter(
            [
                {
                    "cik": "0000320193",
                    "year": 2024,
                    "section_1": "Apple Inc. designs, manufactures, and markets smartphones...",
                }
            ]
        )
        with patch("datasets.load_dataset", return_value=fake_rows):
            res = inspect_hf_dataset_schema("eloukas/edgar-corpus")
        self.assertEqual(res["suggested_text_column"], "section_1")
        self.assertIn("year", res["suggested_metadata_columns"])
        self.assertIn("cik", res["suggested_metadata_columns"])

    def test_shared_workspace_qdrant_retrieval_across_users(self):
        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(dimension=4, shard_number=4, quantization="bq"),
        )
        # Admin uploads a doc into workspace 42
        backend.upsert_chunks(
            user_id=None,
            chunks=[
                {
                    "document_id": "doc_org_1",
                    "chunk_id": "c1",
                    "text": "FY2026 consolidated revenue grew 18% YoY.",
                    "source": "fy26.pdf",
                    "workspace_id": "42",
                },
                {
                    "document_id": "doc_other_ws",
                    "chunk_id": "c2",
                    "text": "Other workspace confidential memo.",
                    "source": "other.pdf",
                    "workspace_id": "99",
                },
            ],
            embeddings=[[1.0, 0.0, 0.0, 0.0], [0.95, 0.05, 0.0, 0.0]],
        )

        # Member queries workspace 42 via extra_filters
        res = backend.search_hybrid(
            user_id=None,
            query_text="FY2026 revenue growth",
            query_embedding=[1.0, 0.0, 0.0, 0.0],
            extra_filters={"workspace_id": "42"},
            top_k=5,
        )
        self.assertEqual(len(res.retrieved_chunks), 1)
        self.assertEqual(res.retrieved_chunks[0].chunk.document_id, "doc_org_1")


if __name__ == "__main__":
    unittest.main()

