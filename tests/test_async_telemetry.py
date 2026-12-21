import queue
import time
import unittest
from unittest.mock import patch

from qdrant_client import QdrantClient

from pilotcore.retrieval.backends.base import IndexConfig
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend
from pilotcore.tracing import telemetry
from TracePilot.backend.app.tracing.trace_manager import compute_latency_percentiles


class TestAsyncTelemetry(unittest.TestCase):
    def test_emit_event_p99_under_1ms_when_tracepilot_throttled(self):
        def slow_post(*args, **kwargs):
            time.sleep(2.0)
            raise ConnectionError("Simulated throttled TracePilot")

        latencies_ms = []
        with patch.object(telemetry._get_session(), "post", side_effect=slow_post):
            for i in range(100):
                t0 = time.perf_counter()
                ok = telemetry.emit_event("bench.event", {"i": i})
                latencies_ms.append((time.perf_counter() - t0) * 1000)
                self.assertTrue(ok)

        pcts = compute_latency_percentiles(latencies_ms)
        self.assertLess(pcts["p99_ms"], 1.0, f"P99 telemetry overhead too high: {pcts}")

    def test_drop_on_full_backpressure_never_blocks(self):
        tiny_q = queue.Queue(maxsize=2)
        with (
            patch.object(telemetry, "_TELEMETRY_QUEUE", tiny_q),
            patch.object(telemetry, "_ensure_worker", lambda: None),
        ):
            self.assertTrue(telemetry.enqueue_http_post("http://127.0.0.1:59999/e", {"a": 1}))
            self.assertTrue(telemetry.enqueue_http_post("http://127.0.0.1:59999/e", {"a": 2}))
            # 3rd item must drop cleanly without blocking or raising
            t0 = time.perf_counter()
            ok = telemetry.enqueue_http_post("http://127.0.0.1:59999/e", {"a": 3})
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertFalse(ok)
            self.assertLess(elapsed_ms, 1.0)

    def test_qdrant_search_p99_unaffected_by_offline_tracepilot(self):
        client = QdrantClient(":memory:")
        backend = QdrantBackend(
            client=client,
            index_config=IndexConfig(dimension=4, shard_number=4, quantization="bq"),
        )
        backend.upsert_chunks(
            user_id="u1",
            chunks=[{"document_id": "d1", "chunk_id": "c1", "text": "fast search"}],
            embeddings=[[1.0, 0.0, 0.0, 0.0]],
        )

        latencies_ms = []
        with patch.object(telemetry, "TRACEPILOT_URL", "http://127.0.0.1:59999"):
            for _ in range(50):
                t0 = time.perf_counter()
                res = backend.search(
                    user_id="u1",
                    query_embedding=[1.0, 0.0, 0.0, 0.0],
                    top_k=5,
                )
                latencies_ms.append((time.perf_counter() - t0) * 1000)
                self.assertEqual(len(res.retrieved_chunks), 1)

        pcts = compute_latency_percentiles(latencies_ms)
        # Previously synchronous WinError 10061 took ~2000 ms per search
        self.assertLess(pcts["p99_ms"], 50.0, f"Search P99 blocked by telemetry: {pcts}")


if __name__ == "__main__":
    unittest.main()

