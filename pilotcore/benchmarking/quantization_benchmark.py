import argparse
from dataclasses import asdict, dataclass
import json
import time
from typing import Callable, Optional

from qdrant_client import QdrantClient

from pilotcore.benchmarking.benchmark_models import BenchmarkResult
from pilotcore.benchmarking.ir_metrics import (
    measure_dir_disk_mb,
    measure_ram_mb,
    ndcg_at_k,
    recall_at_k,
)
from pilotcore.benchmarking.scale_dataset import EvalQuery, stream_ingest_to_qdrant
from pilotcore.retrieval.backends.base import IndexConfig
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend
from pilotcore.retrieval.reranker import rerank_chunks


@dataclass
class QuantizationProfile:
    """Defines a single quantization + rescoring benchmark configuration."""

    name: str
    quantization: str  # "none" | "sq8" | "bq"
    oversampling: float = 1.0
    rescore: bool = False
    cross_encoder_rerank: bool = False
    cross_encoder_model: str = "tinybert"
    candidate_k: int = 10
    use_hybrid: bool = False


DEFAULT_QUANTIZATION_PROFILES = [
    QuantizationProfile(
        name="float32_hnsw_mmap",
        quantization="none",
        oversampling=1.0,
        rescore=False,
        cross_encoder_rerank=False,
        candidate_k=10,
    ),
    QuantizationProfile(
        name="sq8_rescore",
        quantization="sq8",
        oversampling=2.0,
        rescore=True,
        cross_encoder_rerank=False,
        candidate_k=10,
    ),
    QuantizationProfile(
        name="bq_oversample_cross_encoder",
        quantization="bq",
        oversampling=4.0,
        rescore=True,
        cross_encoder_rerank=True,
        cross_encoder_model="tinybert",
        candidate_k=40,
    ),
]


def evaluate_quantization_profile(
    profile: QuantizationProfile,
    eval_queries: list[EvalQuery],
    preset_name: str = "cohere-wikipedia",
    max_vectors: int = 10_000_000,
    dimension: int = 768,
    shard_number: int = 4,
    batch_size: int = 512,
    top_k: int = 10,
    collection_prefix: str = "bench_quant",
    storage_dir: str = "./storage/qdrant",
    client_factory: Optional[Callable[[], QdrantClient]] = None,
    rerank_fn: Optional[Callable] = None,
    drop_after_eval: bool = True,
) -> BenchmarkResult:
    """Ingest corpus under a quantization profile and measure RAM, Recall@10, NDCG@10, and latency."""
    idx_cfg = IndexConfig(
        dimension=dimension,
        shard_number=shard_number,
        on_disk=True,
        hnsw_on_disk=True,
        memmap_threshold_kb=20000,
        quantization=profile.quantization,
        oversampling=profile.oversampling,
        rescore=profile.rescore,
    )
    client = client_factory() if client_factory else None
    backend = QdrantBackend(index_config=idx_cfg, client=client)
    col_name = f"{collection_prefix}_{profile.name}"

    # Ensure clean collection for fair memory & recall measurement
    backend.reset(user_id=None, collection_name=col_name)

    _, generated_queries = stream_ingest_to_qdrant(
        backend=backend,
        collection_name=col_name,
        preset_name=preset_name,
        max_vectors=max_vectors,
        batch_size=batch_size,
        dimension=dimension,
        sample_queries_count=0 if eval_queries else 100,
    )
    queries = eval_queries or generated_queries

    ram_mb = measure_ram_mb()
    disk_mb = measure_dir_disk_mb(storage_dir)

    recalls: list[float] = []
    ndcgs: list[float] = []
    latencies_ms: list[float] = []

    reranker = rerank_fn or rerank_chunks
    fetch_k = max(top_k, profile.candidate_k)

    for q in queries:
        t0 = time.perf_counter()
        if profile.use_hybrid:
            res = backend.search_hybrid(
                user_id=q.user_id,
                query_text=q.query_text,
                query_embedding=q.query_embedding,
                acl_groups=q.acl_groups,
                top_k=fetch_k,
                collection_name=col_name,
                search_params={
                    "oversampling": profile.oversampling,
                    "rescore": profile.rescore,
                },
            )
        else:
            res = backend.search(
                user_id=q.user_id,
                query_embedding=q.query_embedding,
                acl_groups=q.acl_groups,
                top_k=fetch_k,
                collection_name=col_name,
                search_params={
                    "oversampling": profile.oversampling,
                    "rescore": profile.rescore,
                },
            )
        chunks = res.retrieved_chunks

        if profile.cross_encoder_rerank and chunks:
            chunks = reranker(
                query=q.query_text,
                candidate_chunks=chunks,
                top_k=top_k,
                model_key=profile.cross_encoder_model,
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000
        latencies_ms.append(elapsed_ms)

        retrieved_doc_ids = [c.chunk.document_id for c in chunks[:top_k]]
        recalls.append(recall_at_k(retrieved_doc_ids, set(q.relevant_ids.keys()), k=top_k))
        ndcgs.append(ndcg_at_k(retrieved_doc_ids, q.relevant_ids, k=top_k))

    if drop_after_eval:
        backend.reset(user_id=None, collection_name=col_name)

    n = max(len(queries), 1)
    return BenchmarkResult(
        config_name=profile.name,
        latency=round(sum(latencies_ms) / n, 3),
        recall_at_10=round(sum(recalls) / n, 4),
        ndcg_at_10=round(sum(ndcgs) / n, 4),
        ram_mb=ram_mb,
        disk_mb=disk_mb,
        quantization=profile.quantization,
        oversampling=profile.oversampling,
        rescore=profile.rescore,
        cross_encoder_rerank=profile.cross_encoder_rerank,
    )


def run_quantization_benchmark(
    profiles: Optional[list[QuantizationProfile]] = None,
    preset_name: str = "cohere-wikipedia",
    max_vectors: int = 10_000_000,
    dimension: int = 768,
    shard_number: int = 4,
    batch_size: int = 512,
    sample_queries_count: int = 100,
    client_factory: Optional[Callable[[], QdrantClient]] = None,
    rerank_fn: Optional[Callable] = None,
    drop_after_eval: bool = True,
) -> list[BenchmarkResult]:
    """Run Float32 vs SQ8 vs BQ+CrossEncoder benchmark suite and return BenchmarkResult list."""
    active_profiles = profiles or DEFAULT_QUANTIZATION_PROFILES

    # Pre-generate consistent eval queries from the first pass if needed
    eval_queries: list[EvalQuery] = []
    if sample_queries_count > 0:
        # Build queries from a lightweight dry stream of the same seed
        from pilotcore.benchmarking.scale_dataset import iter_hf_records, iter_synthetic_records
        import numpy as np
        import random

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

        for q_idx, (chunk, emb) in enumerate(reservoir):
            arr = np.array(emb, dtype=np.float32)
            q_vec = arr + np_rng.normal(0, 0.03, size=arr.shape).astype(np.float32)
            norm = np.linalg.norm(q_vec)
            if norm > 0:
                q_vec /= norm
            eval_queries.append(
                EvalQuery(
                    query_id=f"q_{q_idx}",
                    query_text=chunk.get("text", "")[:256],
                    query_embedding=q_vec.tolist(),
                    relevant_ids={str(chunk["document_id"]): 1.0},
                )
            )

    results: list[BenchmarkResult] = []
    for profile in active_profiles:
        res = evaluate_quantization_profile(
            profile=profile,
            eval_queries=eval_queries,
            preset_name=preset_name,
            max_vectors=max_vectors,
            dimension=dimension,
            shard_number=shard_number,
            batch_size=batch_size,
            client_factory=client_factory,
            rerank_fn=rerank_fn,
            drop_after_eval=drop_after_eval,
        )
        results.append(res)
    return results


def main():
    parser = argparse.ArgumentParser(description="GaugePilot 10M+ Quantization & Recall Benchmark")
    parser.add_argument("--preset", default="cohere-wikipedia", choices=["cohere-wikipedia", "msmarco", "synthetic"])
    parser.add_argument("--max-vectors", type=int, default=10_000_000)
    parser.add_argument("--dimension", type=int, default=768)
    parser.add_argument("--shards", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--queries", type=int, default=100)
    args = parser.parse_args()

    results = run_quantization_benchmark(
        preset_name=args.preset,
        max_vectors=args.max_vectors,
        dimension=args.dimension,
        shard_number=args.shards,
        batch_size=args.batch_size,
        sample_queries_count=args.queries,
    )
    print(json.dumps([asdict(r) for r in results], indent=2))


if __name__ == "__main__":
    main()

