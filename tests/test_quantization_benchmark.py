import unittest

from qdrant_client import QdrantClient

from pilotcore.benchmarking.benchmark_models import BenchmarkResult
from pilotcore.benchmarking.ir_metrics import ndcg_at_k, recall_at_k
from pilotcore.benchmarking.quantization_benchmark import (
    QuantizationProfile,
    evaluate_quantization_profile,
    run_quantization_benchmark,
)


def _stub_reranker(query, candidate_chunks, top_k=10, model_key="tinybert"):
    return list(candidate_chunks)[:top_k]


class TestQuantizationBenchmark(unittest.TestCase):
    def test_ir_metrics_math(self):
        retrieved = ["d3", "d1", "d4", "d2"]
        relevant = {"d1", "d2"}
        self.assertAlmostEqual(recall_at_k(retrieved, relevant, k=2), 0.5)
        self.assertAlmostEqual(recall_at_k(retrieved, relevant, k=10), 1.0)
        self.assertAlmostEqual(ndcg_at_k(["d1", "d2"], {"d1": 1.0, "d2": 1.0}, k=10), 1.0)
        self.assertEqual(recall_at_k([], relevant, k=10), 0.0)

    def test_benchmark_result_backward_compatibility(self):
        res = BenchmarkResult(config_name="legacy_cfg", faithfulness=0.9)
        self.assertEqual(res.recall_at_10, 0.0)
        self.assertEqual(res.quantization, "none")

    def test_quantization_matrix_end_to_end_synthetic(self):
        results = run_quantization_benchmark(
            preset_name="synthetic",
            max_vectors=150,
            dimension=32,
            shard_number=4,
            batch_size=50,
            sample_queries_count=10,
            client_factory=lambda: QdrantClient(":memory:"),
            rerank_fn=_stub_reranker,
        )
        self.assertEqual(len(results), 3)
        names = [r.config_name for r in results]
        self.assertEqual(
            names,
            ["float32_hnsw_mmap", "sq8_rescore", "bq_oversample_cross_encoder"],
        )
        for r in results:
            self.assertGreater(r.recall_at_10, 0.7)
            self.assertGreater(r.ndcg_at_10, 0.7)
            self.assertGreater(r.ram_mb, 0.0)
            self.assertGreaterEqual(r.latency, 0.0)

    def test_qdrant_hybrid_recall_parity(self):
        client = QdrantClient(":memory:")
        hybrid_profile = QuantizationProfile(
            name="bq_hybrid_rrf",
            quantization="bq",
            oversampling=4.0,
            rescore=True,
            use_hybrid=True,
        )
        res = evaluate_quantization_profile(
            profile=hybrid_profile,
            eval_queries=[],
            preset_name="synthetic",
            max_vectors=120,
            dimension=32,
            batch_size=40,
            client_factory=lambda: client,
        )
        self.assertGreater(res.recall_at_10, 0.7)
        self.assertGreater(res.ndcg_at_10, 0.7)


if __name__ == "__main__":
    unittest.main()

