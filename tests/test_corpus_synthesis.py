import unittest

from pilotcore.generation.corpus_synthesis import (
    chunk_batches_by_budget,
    run_corpus_synthesis,
)
from pilotcore.schemas.chunk import Chunk
from pilotcore.schemas.retrieval import RetrievalResult, RetrievedChunk


def _make_chunk(idx: int, text: str, source: str) -> RetrievedChunk:
    return RetrievedChunk(
        chunk=Chunk(
            chunk_id=f"c_{idx}",
            document_id=f"doc_{idx}",
            user_id="1",
            text=text,
            source=source,
            page_number=idx + 1,
        ),
        score=0.9 - idx * 0.01,
    )


class TestCorpusSynthesis(unittest.TestCase):
    def test_chunk_batches_by_budget(self):
        chunks = [_make_chunk(i, "x" * 1000, f"f_{i}.txt") for i in range(5)]
        batches = chunk_batches_by_budget(chunks, max_chars_per_batch=2500)
        self.assertEqual(len(batches), 3)  # [2, 2, 1]

    def test_run_corpus_synthesis_map_reduce(self):
        chunks = [_make_chunk(i, f"Q{i+1} revenue was ${100*(i+1)}M.", f"q{i+1}.pdf") for i in range(4)]

        def fake_retrieve(**kwargs):
            self.assertEqual(kwargs["top_k"], 40)
            return RetrievalResult(
                trace_id=kwargs["trace_id"],
                query=kwargs["query"],
                retrieved_chunks=chunks,
                latency_ms=5.0,
                retriever_version="test",
            )

        calls = []

        def fake_llm(system_prompt: str, user_prompt: str, model_id: str) -> str:
            calls.append((system_prompt, user_prompt, model_id))
            if "Extracted Notes" in user_prompt:
                return "Total revenue across Q1-Q4 is $1,000M."
            return "Extracted batch note."

        res = run_corpus_synthesis(
            query="Summarize total revenue across the fiscal year",
            max_chars_per_batch=60,
            retrieve_fn=fake_retrieve,
            llm_fn=fake_llm,
        )
        self.assertEqual(res["chunks_analyzed"], 4)
        self.assertGreater(res["batches_processed"], 1)
        self.assertIn("$1,000M", res["answer"])
        self.assertEqual(len(res["sources"]), 4)
        # N map calls + 1 reduce call
        self.assertEqual(len(calls), res["batches_processed"] + 1)


if __name__ == "__main__":
    unittest.main()

