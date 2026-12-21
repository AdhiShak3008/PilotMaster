import os
import tempfile
import unittest
from unittest.mock import patch

from qdrant_client import QdrantClient, models

from pilotcore.retrieval.backends import (
    FaissBackend,
    IndexConfig,
    QdrantBackend,
    get_vector_backend,
)
from pilotcore.retrieval.backends.qdrant_backend import _build_quantization_config
from pilotcore.retrieval import vector_store


class TestVectorBackends(unittest.TestCase):
    def test_backward_compatible_exports(self):
        for attr in (
            "DEFAULT_DIMENSION",
            "load_user_documents",
            "load_user_index",
            "load_user_bm25",
            "add_chunks_batch",
            "add_vector",
            "search_vectors",
            "reset_vector_store",
            "rebuild_index_without_document",
        ):
            self.assertTrue(hasattr(vector_store, attr), f"Missing export: {attr}")

    def test_index_config_defaults_for_16gb_host(self):
        cfg = IndexConfig()
        self.assertEqual(cfg.shard_number, 4)
        self.assertTrue(cfg.on_disk)
        self.assertTrue(cfg.hnsw_on_disk)
        self.assertEqual(cfg.memmap_threshold_kb, 20000)
        self.assertEqual(cfg.quantization, "none")

    def test_quantization_config_builders(self):
        self.assertIsNone(_build_quantization_config("none"))
        sq = _build_quantization_config("sq8")
        self.assertIsInstance(sq, models.ScalarQuantization)
        bq = _build_quantization_config("bq")
        self.assertIsInstance(bq, models.BinaryQuantization)

    def test_faiss_backend_roundtrip_and_acl_filter(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("pilotcore.retrieval.backends.faiss_backend.VECTOR_STORE_DIR", tmpdir):
                backend = FaissBackend()
                chunks = [
                    {
                        "document_id": "doc_1",
                        "chunk_id": "c1",
                        "text": "Qdrant supports memory mapped storage.",
                        "source": "arch.md",
                        "page": 1,
                        "metadata": {"acl_groups": ["eng"]},
                    },
                    {
                        "document_id": "doc_2",
                        "chunk_id": "c2",
                        "text": "HR payroll policy details.",
                        "source": "hr.md",
                        "page": 1,
                        "metadata": {"acl_groups": ["hr"]},
                    },
                ]
                embeddings = [
                    [1.0, 0.0, 0.0, 0.0],
                    [0.9, 0.1, 0.0, 0.0],
                ]
                upserted = backend.upsert_chunks(
                    user_id=42, chunks=chunks, embeddings=embeddings
                )
                self.assertEqual(upserted, 2)

                res = backend.search(
                    user_id=42,
                    query_embedding=[1.0, 0.0, 0.0, 0.0],
                    acl_groups=["eng"],
                    top_k=5,
                )
                self.assertEqual(len(res.retrieved_chunks), 1)
                self.assertEqual(res.retrieved_chunks[0].chunk.document_id, "doc_1")

                stats = backend.collection_stats(user_id=42)
                self.assertEqual(stats["backend"], "faiss")
                self.assertEqual(stats["ntotal"], 2)

                backend.reset(user_id=42)
                stats_after = backend.collection_stats(user_id=42)
                self.assertEqual(stats_after["ntotal"], 0)

    def test_qdrant_backend_roundtrip_acl_and_delete(self):
        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(dimension=4, shard_number=4, quantization="none"),
        )

        chunks_u1 = [
            {
                "document_id": "doc_1",
                "chunk_id": "c1",
                "text": "Shard scatter-gather query latency.",
                "source": "infra.md",
                "page": 1,
                "acl_groups": ["eng", "infra"],
            },
            {
                "document_id": "doc_2",
                "chunk_id": "c2",
                "text": "Executive compensation summary.",
                "source": "exec.md",
                "page": 2,
                "acl_groups": ["exec"],
            },
        ]
        chunks_u2 = [
            {
                "document_id": "doc_3",
                "chunk_id": "c3",
                "text": "Other tenant document.",
                "source": "other.md",
                "page": 1,
                "acl_groups": ["eng"],
            }
        ]

        backend.upsert_chunks(
            user_id="tenant_a",
            chunks=chunks_u1,
            embeddings=[[1.0, 0.0, 0.0, 0.0], [0.95, 0.05, 0.0, 0.0]],
        )
        backend.upsert_chunks(
            user_id="tenant_b",
            chunks=chunks_u2,
            embeddings=[[1.0, 0.0, 0.0, 0.0]],
        )

        # Tenant isolation + ACL pre-filter
        res = vector_store.search_vectors(
            user_id="tenant_a",
            query_embedding=[1.0, 0.0, 0.0, 0.0],
            acl_groups=["eng"],
            top_k=5,
            backend=backend,
        )
        self.assertEqual(len(res.retrieved_chunks), 1)
        self.assertEqual(res.retrieved_chunks[0].chunk.document_id, "doc_1")
        self.assertEqual(res.retriever_version, "qdrant_v1")

        # Targeted delete without rebuilding index
        vector_store.rebuild_index_without_document(
            user_id="tenant_a",
            document_id="doc_1",
            backend=backend,
        )
        res_after_del = backend.search(
            user_id="tenant_a",
            query_embedding=[1.0, 0.0, 0.0, 0.0],
            top_k=5,
        )
        self.assertEqual(len(res_after_del.retrieved_chunks), 1)
        self.assertEqual(res_after_del.retrieved_chunks[0].chunk.document_id, "doc_2")

        stats = backend.collection_stats(user_id="tenant_a")
        self.assertEqual(stats["backend"], "qdrant")
        self.assertEqual(stats["points_count"], 2)  # doc_2 (tenant_a) + doc_3 (tenant_b)

    def test_qdrant_hybrid_rrf_skips_bm25_pkl(self):
        from pilotcore.retrieval.runtime import retrieve
        from pilotcore.runtime.experiment_config import ExperimentConfig
        from pilotcore.tracing.trace_manager import create_trace

        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(
                dimension=4,
                shard_number=4,
                quantization="bq",
                oversampling=4.0,
                rescore=True,
            ),
        )
        chunks = [
            {
                "document_id": "doc_1",
                "chunk_id": "c1",
                "text": "Qdrant binary quantization oversampling and RRF fusion",
                "source": "qdrant.md",
                "page": 1,
                "acl_groups": ["infra"],
            },
            {
                "document_id": "doc_2",
                "chunk_id": "c2",
                "text": "Unrelated HR holiday policy",
                "source": "hr.md",
                "page": 1,
                "acl_groups": ["hr"],
            },
        ]
        backend.upsert_chunks(
            user_id="tenant_a",
            chunks=chunks,
            embeddings=[[1.0, 0.0, 0.0, 0.0], [0.1, 0.9, 0.0, 0.0]],
        )

        # Direct hybrid RRF search with ACL pre-filter
        hybrid_res = backend.search_hybrid(
            user_id="tenant_a",
            query_text="binary quantization RRF",
            query_embedding=[1.0, 0.0, 0.0, 0.0],
            acl_groups=["infra"],
            top_k=5,
        )
        self.assertEqual(len(hybrid_res.retrieved_chunks), 1)
        self.assertEqual(hybrid_res.retrieved_chunks[0].chunk.document_id, "doc_1")
        self.assertEqual(hybrid_res.retriever_version, "qdrant_hybrid_rrf_v1")

        # Verify runtime.retrieve(strategy='hybrid') NEVER calls load_user_bm25 or load_user_documents
        trace = create_trace("t_hybrid", "binary quantization RRF")
        cfg = ExperimentConfig(retrieval_method="hybrid", reranker=False, deduplication=False)
        with (
            patch("pilotcore.retrieval.retriever.load_user_bm25", side_effect=AssertionError("bm25.pkl must not be loaded")),
            patch("pilotcore.retrieval.retriever.load_user_documents", side_effect=AssertionError("documents.pkl must not be loaded")),
            patch("pilotcore.retrieval.embeddings.get_embedding", return_value=[1.0, 0.0, 0.0, 0.0]),
        ):
            res = retrieve(
                strategy="hybrid",
                query="binary quantization RRF",
                user_id="tenant_a",
                acl_groups=["infra"],
                trace_id="t_hybrid",
                trace=trace,
                top_k=5,
                experiment_config=cfg,
                backend=backend,
            )
        self.assertEqual(len(res.retrieved_chunks), 1)
        self.assertEqual(res.retrieved_chunks[0].chunk.document_id, "doc_1")


if __name__ == "__main__":
    unittest.main()

