import json
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from qdrant_client import QdrantClient

from DocPilot.backend.app.services import ingest_queue
from pilotcore.chunking.runtime import ChunkingRuntime
from pilotcore.retrieval.backends.base import IndexConfig
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend


class TestClusterAndIdempotency(unittest.TestCase):
    def test_chunking_runtime_assigns_deterministic_chunk_ids(self):
        text = "Alpha sentence. " * 120
        c1 = ChunkingRuntime.chunk(text, strategy="fixed", document_id=42)
        c2 = ChunkingRuntime.chunk(text, strategy="fixed", document_id=42)
        self.assertGreater(len(c1), 1)
        self.assertEqual([x["chunk_id"] for x in c1], [x["chunk_id"] for x in c2])
        self.assertTrue(all(x["chunk_id"].startswith("42_c") for x in c1))

    def test_crash_recovery_idempotency_zero_duplicate_points(self):
        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(
                dimension=16,
                shard_number=8,
                replication_factor=2,
                quantization="bq",
            ),
        )
        text = "Distributed vector ingestion idempotency check. " * 80
        chunks = ChunkingRuntime.chunk(text, strategy="fixed", document_id="doc_99")
        for ch in chunks:
            ch["document_id"] = "doc_99"
            ch["source"] = "cluster.md"

        embs = [[1.0] + [0.0] * 15 for _ in chunks]
        backend.upsert_chunks(user_id="tenant_1", chunks=chunks, embeddings=embs)
        count_after_first = backend.collection_stats(user_id="tenant_1")["points_count"]

        # Simulate worker crash & full replay of the same document
        chunks_replay = ChunkingRuntime.chunk(text, strategy="fixed", document_id="doc_99")
        for ch in chunks_replay:
            ch["document_id"] = "doc_99"
            ch["source"] = "cluster.md"
        backend.upsert_chunks(user_id="tenant_1", chunks=chunks_replay, embeddings=embs)
        count_after_replay = backend.collection_stats(user_id="tenant_1")["points_count"]

        self.assertEqual(count_after_first, len(chunks))
        self.assertEqual(count_after_replay, count_after_first)

    def test_enqueue_ingest_job_uses_redis_when_configured(self):
        mock_redis = MagicMock()
        with patch.object(ingest_queue, "_get_redis_client", return_value=mock_redis):
            mode = ingest_queue.enqueue_ingest_job(
                file_path="/tmp/a.pdf",
                user_id=7,
                document_id=101,
                mime_type="application/pdf",
                chunker="fixed",
                embedding_model="all-mpnet-base-v2",
                redis_url="redis://localhost:6379/0",
            )
        self.assertIn(mode, ("redis_queue", "redis_arq"))
        if mode == "redis_queue":
            mock_redis.lpush.assert_called_once()
            key, raw = mock_redis.lpush.call_args[0]
            self.assertEqual(key, ingest_queue.INGEST_QUEUE_KEY)
            self.assertEqual(json.loads(raw)["document_id"], 101)

    def test_sustained_upsert_throughput_chunks_per_sec(self):
        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(dimension=64, shard_number=8, quantization="bq"),
        )
        n_chunks = 1000
        rng = np.random.default_rng(1)
        chunks = [
            {
                "document_id": f"doc_{i // 10}",
                "chunk_id": f"doc_{i // 10}_c{i % 10}",
                "text": f"Benchmark throughput chunk {i} with distributed Qdrant payload.",
                "source": "throughput.txt",
            }
            for i in range(n_chunks)
        ]
        embs = rng.standard_normal((n_chunks, 64)).astype(np.float32).tolist()

        t0 = time.perf_counter()
        upserted = backend.upsert_chunks(
            user_id="bench", chunks=chunks, embeddings=embs, batch_size=256
        )
        elapsed = max(time.perf_counter() - t0, 1e-6)
        cps = upserted / elapsed
        print(f"[Throughput] Upserted {upserted} chunks in {elapsed:.3f}s ({cps:.1f} chunks/sec)")
        self.assertEqual(upserted, n_chunks)
        self.assertGreater(cps, 200.0)


if __name__ == "__main__":
    unittest.main()

