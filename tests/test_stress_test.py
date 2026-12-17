import asyncio
import unittest

from qdrant_client import QdrantClient

from pilotcore.benchmarking.stress_test import StressTestConfig, run_stress_test
from TracePilot.backend.app.tracing.trace_manager import compute_latency_percentiles


class TestStressTest(unittest.TestCase):
    def test_latency_percentiles_math(self):
        empty = compute_latency_percentiles([])
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["p99_ms"], 0.0)

        vals = [float(i) for i in range(1, 101)]  # 1..100
        stats = compute_latency_percentiles(vals)
        self.assertEqual(stats["count"], 100)
        self.assertAlmostEqual(stats["p50_ms"], 50.5, places=2)
        self.assertAlmostEqual(stats["p95_ms"], 95.05, places=2)
        self.assertAlmostEqual(stats["p99_ms"], 99.01, places=2)
        self.assertEqual(stats["min_ms"], 1.0)
        self.assertEqual(stats["max_ms"], 100.0)

    def test_stress_test_end_to_end_with_acl_and_churn(self):
        cfg = StressTestConfig(
            collection_name="test_stress_col",
            dimension=32,
            shard_number=4,
            quantization="sq8",
            initial_vectors=120,
            total_queries=30,
            concurrency=6,
            enable_acl_prefilter=True,
            enable_day2_churn=True,
            churn_interval_ms=10,
            emit_traces=False,
            drop_after_test=True,
        )
        report = asyncio.run(
            run_stress_test(cfg, client_factory=lambda: QdrantClient(":memory:"))
        )
        self.assertEqual(report.error_count, 0)
        self.assertEqual(report.total_queries, 30)
        self.assertGreater(report.qps, 0.0)
        self.assertLessEqual(report.p50_ms, report.p95_ms)
        self.assertLessEqual(report.p95_ms, report.p99_ms)
        self.assertGreater(report.churn_upserts, 0)
        self.assertGreater(report.ram_mb, 0.0)


if __name__ == "__main__":
    unittest.main()

