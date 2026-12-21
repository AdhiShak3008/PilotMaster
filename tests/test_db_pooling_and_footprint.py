import asyncio
import json
import unittest
from unittest.mock import MagicMock, patch

from qdrant_client import QdrantClient
from sqlalchemy.pool import QueuePool

from DocPilot.backend.app.api.documents import _apply_chunk_metadata
from DocPilot.backend.app.models.document import Document
from pilotcore.benchmarking.stress_test import StressTestConfig, run_stress_test
from TracePilot.backend.app.db import database as trace_db


class TestDbPoolingAndFootprint(unittest.TestCase):
    def test_docpilot_engine_uses_queue_pool(self):
        from DocPilot.backend.app.db import database as doc_db

        if doc_db._is_sqlite:
            self.skipTest("SQLite active in local .env; QueuePool tested on Postgres DSN.")
        self.assertIsInstance(doc_db.engine.pool, QueuePool)
        self.assertEqual(doc_db.engine.pool.size(), 20)
        self.assertEqual(doc_db.engine.pool._max_overflow, 20)
        self.assertTrue(doc_db.engine.pool._pre_ping)

    def test_tracepilot_pooled_connection_returns_to_pool(self):
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.getconn.return_value = mock_conn

        with patch.object(trace_db, "get_pool", return_value=mock_pool):
            conn = trace_db.get_connection()
            conn.cursor()
            conn.commit()
            conn.close()
            # Calling close twice must only return once
            conn.close()

        mock_pool.getconn.assert_called_once()
        mock_pool.putconn.assert_called_once_with(mock_conn)
        mock_conn.close.assert_not_called()

    def test_chunks_json_skipped_on_qdrant_reduces_footprint_over_90_pct(self):
        sample_chunks = [
            {"chunk_id": f"c_{i}", "text": "x" * 1000, "page": 1} for i in range(10)
        ]

        doc_faiss = Document(
            owner_id=1, filename="report.pdf", filepath="/tmp/report.pdf", file_size=12000
        )
        _apply_chunk_metadata(doc_faiss, sample_chunks, vector_backend="faiss")
        self.assertIsNotNone(doc_faiss.chunks_json)
        self.assertEqual(doc_faiss.chunk_count, 10)

        doc_qdrant = Document(
            owner_id=1, filename="report.pdf", filepath="/tmp/report.pdf", file_size=12000
        )
        _apply_chunk_metadata(doc_qdrant, sample_chunks, vector_backend="qdrant")
        self.assertIsNone(doc_qdrant.chunks_json)
        self.assertEqual(doc_qdrant.chunk_count, 10)
        self.assertEqual(doc_qdrant.status, "processed")

        faiss_bytes = len((doc_faiss.chunks_json or "").encode("utf-8")) + len(doc_faiss.filename)
        qdrant_bytes = len(doc_qdrant.filename) + len(doc_qdrant.filepath)
        reduction = 1.0 - (qdrant_bytes / faiss_bytes)
        self.assertGreater(reduction, 0.90)

    def test_stress_test_concurrency_64_zero_errors(self):
        cfg = StressTestConfig(
            collection_name="test_stress_c64",
            dimension=32,
            shard_number=4,
            quantization="bq",
            initial_vectors=150,
            total_queries=128,
            concurrency=64,
            enable_acl_prefilter=True,
            enable_day2_churn=True,
            churn_interval_ms=15,
            emit_traces=False,
            drop_after_test=True,
        )
        report = asyncio.run(
            run_stress_test(cfg, client_factory=lambda: QdrantClient(":memory:"))
        )
        self.assertEqual(report.error_count, 0)
        self.assertEqual(report.total_queries, 128)
        self.assertEqual(report.concurrency, 64)
        self.assertGreater(report.qps, 0.0)


if __name__ == "__main__":
    unittest.main()

