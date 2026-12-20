import argparse
import asyncio
from dataclasses import asdict
import json
from typing import Callable, Optional

from qdrant_client import QdrantClient

from pilotcore.benchmarking.quantization_benchmark import (
    DEFAULT_QUANTIZATION_PROFILES,
    evaluate_quantization_profile,
)
from pilotcore.benchmarking.scale_dataset import EvalQuery, iter_hf_records, iter_synthetic_records
from pilotcore.benchmarking.stress_test import StressTestConfig, run_stress_test


def _build_eval_queries(
    preset_name: str,
    max_vectors: int,
    dimension: int,
    sample_queries_count: int,
) -> list[EvalQuery]:
    import random
    import numpy as np

    if sample_queries_count <= 0:
        return []

    rng = random.Random(42)
    np_rng = np.random.default_rng(42)
    iterator = (
        iter_synthetic_records(max_vectors=max_vectors, dimension=dimension, seed=42)
        if preset_name == "synthetic"
        else iter_hf_records(preset_name=preset_name, max_vectors=max_vectors)
    )
    reservoir = []
    for idx, (chunk, emb) in enumerate(iterator):
        if len(reservoir) < sample_queries_count:
            reservoir.append((chunk, emb))
        else:
            j = rng.randint(0, idx)
            if j < sample_queries_count:
                reservoir[j] = (chunk, emb)

    queries: list[EvalQuery] = []
    for q_idx, (chunk, emb) in enumerate(reservoir):
        arr = np.array(emb, dtype=np.float32)
        q_vec = arr + np_rng.normal(0, 0.03, size=arr.shape).astype(np.float32)
        norm = np.linalg.norm(q_vec)
        if norm > 0:
            q_vec /= norm
        queries.append(
            EvalQuery(
                query_id=f"q_{q_idx}",
                query_text=chunk.get("text", "")[:256],
                query_embedding=q_vec.tolist(),
                relevant_ids={str(chunk["document_id"]): 1.0},
            )
        )
    return queries


def run_full_10m_suite(
    preset_name: str = "cohere-wikipedia",
    max_vectors: int = 10_000_000,
    dimension: int = 768,
    shard_number: int = 4,
    batch_size: int = 512,
    sample_queries_count: int = 100,
    stress_profile_name: str = "sq8_rescore",
    stress_queries: int = 200,
    stress_concurrency: int = 16,
    enable_day2_churn: bool = True,
    emit_traces: bool = True,
    drop_after_suite: bool = True,
    client_factory: Optional[Callable[[], QdrantClient]] = None,
    rerank_fn: Optional[Callable] = None,
) -> dict:
    """
    Unified Phase 1 + 2 + 3 runner:
    1. Streams corpus into 4-shard on-disk Qdrant collections.
    2. Benchmarks Float32 HNSW, SQ8, and BQ + Cross-Encoder (Recall@10, NDCG@10, RAM).
    3. Reuses the target profile's populated collection for Phase 3 concurrency, ACL, and Day-2 churn stress testing.
    """
    collection_prefix = "suite_10m"
    eval_queries = _build_eval_queries(
        preset_name=preset_name,
        max_vectors=max_vectors,
        dimension=dimension,
        sample_queries_count=sample_queries_count,
    )

    quant_results = []
    stress_quantization = "sq8"

    for profile in DEFAULT_QUANTIZATION_PROFILES:
        keep_for_stress = profile.name == stress_profile_name
        if keep_for_stress:
            stress_quantization = profile.quantization

        res = evaluate_quantization_profile(
            profile=profile,
            eval_queries=eval_queries,
            preset_name=preset_name,
            max_vectors=max_vectors,
            dimension=dimension,
            shard_number=shard_number,
            batch_size=batch_size,
            collection_prefix=collection_prefix,
            client_factory=client_factory,
            rerank_fn=rerank_fn,
            drop_after_eval=not keep_for_stress,
        )
        quant_results.append(res)

    stress_collection = f"{collection_prefix}_{stress_profile_name}"
    stress_cfg = StressTestConfig(
        collection_name=stress_collection,
        dimension=dimension,
        shard_number=shard_number,
        quantization=stress_quantization,
        initial_vectors=max_vectors,
        total_queries=stress_queries,
        concurrency=stress_concurrency,
        enable_acl_prefilter=True,
        enable_day2_churn=enable_day2_churn,
        emit_traces=emit_traces,
        skip_ingest=True,
        drop_after_test=drop_after_suite,
    )
    stress_report = asyncio.run(run_stress_test(stress_cfg, client_factory=client_factory))

    return {
        "preset": preset_name,
        "max_vectors": max_vectors,
        "shard_number": shard_number,
        "quantization_results": [asdict(r) for r in quant_results],
        "stress_test_report": asdict(stress_report),
    }


def main():
    parser = argparse.ArgumentParser(description="PilotMaster Unified 10M+ Benchmark Suite (Phases 1-3)")
    parser.add_argument("--preset", default="cohere-wikipedia", choices=["cohere-wikipedia", "msmarco", "synthetic"])
    parser.add_argument("--max-vectors", type=int, default=10_000_000)
    parser.add_argument("--dimension", type=int, default=768)
    parser.add_argument("--shards", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--eval-queries", type=int, default=100)
    parser.add_argument("--stress-profile", default="sq8_rescore")
    parser.add_argument("--stress-queries", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--no-churn", action="store_true")
    parser.add_argument("--no-traces", action="store_true")
    parser.add_argument("--keep-collection", action="store_true")
    args = parser.parse_args()

    summary = run_full_10m_suite(
        preset_name=args.preset,
        max_vectors=args.max_vectors,
        dimension=args.dimension,
        shard_number=args.shards,
        batch_size=args.batch_size,
        sample_queries_count=args.eval_queries,
        stress_profile_name=args.stress_profile,
        stress_queries=args.stress_queries,
        stress_concurrency=args.concurrency,
        enable_day2_churn=not args.no_churn,
        emit_traces=not args.no_traces,
        drop_after_suite=not args.keep_collection,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

