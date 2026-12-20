import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
import random
import time
from typing import Callable, Optional
import uuid

import httpx
import numpy as np
from qdrant_client import QdrantClient

from pilotcore.benchmarking.ir_metrics import measure_ram_mb
from pilotcore.benchmarking.scale_dataset import stream_ingest_to_qdrant
from pilotcore.config import TRACEPILOT_URL
from pilotcore.retrieval.backends.base import IndexConfig
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend
from TracePilot.backend.app.tracing.trace_manager import compute_latency_percentiles


@dataclass
class StressTestConfig:
    collection_name: str = "pilotmaster_stress_test"
    dimension: int = 768
    shard_number: int = 4
    quantization: str = "sq8"
    initial_vectors: int = 2_000
    total_queries: int = 200
    concurrency: int = 16
    tenant_count: int = 10
    acl_pool: tuple[str, ...] = ("eng", "sales", "hr", "finance", "infra")
    enable_acl_prefilter: bool = True
    enable_day2_churn: bool = True
    churn_interval_ms: int = 50
    skip_ingest: bool = False
    top_k: int = 10
    tracepilot_url: str = TRACEPILOT_URL
    emit_traces: bool = True
    drop_after_test: bool = True


@dataclass
class StressTestReport:
    collection_name: str
    total_queries: int
    concurrency: int
    error_count: int
    qps: float
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float
    churn_upserts: int
    churn_deletes: int
    ram_mb: float
    traces_logged: int


async def _emit_tracepilot_record(
    http_client: Optional[httpx.AsyncClient],
    tracepilot_url: str,
    trace_id: str,
    query_text: str,
    latency_ms: float,
    user_id: str,
    acl_groups: list[str],
    retrieved_chunks: list,
    scenario: str,
) -> bool:
    if http_client is None:
        return False

    scores = [c.score for c in retrieved_chunks]
    avg_score = sum(scores) / len(scores) if scores else 0.0
    top_score = max(scores) if scores else 0.0

    payload = {
        "trace_id": trace_id,
        "query": query_text,
        "response": f"[stress_test:{scenario}] retrieved {len(retrieved_chunks)} chunks",
        "prompt": "",
        "latency": round(latency_ms, 3),
        "model_name": "stress_test_qdrant",
        "retrieved_chunks": [
            {
                "chunk_id": c.chunk.chunk_id,
                "text": c.chunk.text[:200],
                "score": c.score,
                "rank": idx + 1,
                "dense_score": c.dense_score,
                "dense_rank": c.dense_rank,
                "retrieval_sources": c.retrieval_sources,
                "document_id": c.chunk.document_id,
                "source_file": c.chunk.source,
            }
            for idx, c in enumerate(retrieved_chunks[:5])
        ],
        "retrieval_score_avg": round(avg_score, 4),
        "top_retrieval_score": round(top_score, 4),
        "chunk_count": len(retrieved_chunks),
        "response_length": 0,
        "retrieval_quality": "high" if retrieved_chunks else "none",
        "grounded": bool(retrieved_chunks),
        "user_id": user_id,
        "source": scenario,
        "retriever_version": "qdrant_v1",
        "mode": "stress_test",
        "pipeline_config": {
            "retrieval_strategy": "vector",
            "acl_groups": acl_groups,
        },
    }

    try:
        resp = await http_client.post(f"{tracepilot_url}/ingest", json=payload, timeout=5.0)
        return resp.status_code < 300
    except Exception:
        return False


async def _day2_churn_worker(
    backend: QdrantBackend,
    cfg: StressTestConfig,
    stop_event: asyncio.Event,
    counters: dict[str, int],
) -> None:
    """Continuously simulate Day-2 document updates, deletions, and compaction pressure."""
    rng = random.Random(101)
    np_rng = np.random.default_rng(101)
    step = 0

    while not stop_event.is_set():
        step += 1
        tenant_id = f"tenant_{step % max(cfg.tenant_count, 1)}"
        acl = [cfg.acl_pool[step % len(cfg.acl_pool)]]
        doc_id = f"churn_doc_{step % 50}"

        vec = np_rng.standard_normal(cfg.dimension).astype(np.float32)
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec /= norm

        chunk = {
            "document_id": doc_id,
            "chunk_id": f"{doc_id}_c0",
            "text": f"Day-2 updated chunk {step} for {tenant_id}",
            "source": "day2_churn.txt",
            "page": 1,
            "acl_groups": acl,
            "metadata": {"user_id": tenant_id, "acl_groups": acl},
        }

        try:
            # Upsert new/updated document
            await asyncio.to_thread(
                backend.upsert_chunks,
                user_id=None,
                chunks=[chunk],
                embeddings=[vec.tolist()],
                collection_name=cfg.collection_name,
            )
            counters["upserts"] += 1

            # Delete an older document on every 2nd step to create tombstones & compaction work
            if step % 2 == 0:
                victim_id = f"syn_doc_{rng.randint(0, max(cfg.initial_vectors - 1, 1))}"
                await asyncio.to_thread(
                    backend.delete_by_document,
                    user_id=None,
                    document_id=victim_id,
                    collection_name=cfg.collection_name,
                )
                counters["deletes"] += 1
        except Exception:
            pass

        await asyncio.sleep(cfg.churn_interval_ms / 1000.0)


async def run_stress_test(
    cfg: StressTestConfig,
    client_factory: Optional[Callable[[], QdrantClient]] = None,
) -> StressTestReport:
    """Run concurrent scatter-gather + ACL pre-filter + Day-2 churn stress test."""
    idx_cfg = IndexConfig(
        dimension=cfg.dimension,
        shard_number=cfg.shard_number,
        on_disk=True,
        hnsw_on_disk=True,
        memmap_threshold_kb=20000,
        quantization=cfg.quantization,
    )
    client = client_factory() if client_factory else None
    backend = QdrantBackend(index_config=idx_cfg, client=client)

    if not cfg.skip_ingest:
        backend.reset(user_id=None, collection_name=cfg.collection_name)
        stream_ingest_to_qdrant(
            backend=backend,
            collection_name=cfg.collection_name,
            preset_name="synthetic",
            max_vectors=cfg.initial_vectors,
            batch_size=256,
            dimension=cfg.dimension,
            tenant_count=cfg.tenant_count,
            sample_queries_count=0,
        )

    np_rng = np.random.default_rng(7)
    sem = asyncio.Semaphore(max(cfg.concurrency, 1))
    latencies: list[float] = []
    errors = 0
    traces_logged = 0
    churn_counters = {"upserts": 0, "deletes": 0}
    stop_event = asyncio.Event()

    http_client = httpx.AsyncClient() if cfg.emit_traces else None
    churn_task = (
        asyncio.create_task(_day2_churn_worker(backend, cfg, stop_event, churn_counters))
        if cfg.enable_day2_churn
        else None
    )

    async def _run_one(q_idx: int) -> None:
        nonlocal errors, traces_logged
        async with sem:
            vec = np_rng.standard_normal(cfg.dimension).astype(np.float32)
            norm = np.linalg.norm(vec)
            if norm > 0:
                vec /= norm

            tenant_id = f"tenant_{q_idx % max(cfg.tenant_count, 1)}"
            acl = [cfg.acl_pool[q_idx % len(cfg.acl_pool)]] if cfg.enable_acl_prefilter else None
            trace_id = f"stress_{uuid.uuid4().hex[:12]}"

            t0 = time.perf_counter()
            try:
                res = await asyncio.to_thread(
                    backend.search,
                    user_id=None,  # tenant_id stored in metadata/acl_groups on synthetic corpus
                    query_embedding=vec.tolist(),
                    trace_id=trace_id,
                    acl_groups=acl,
                    top_k=cfg.top_k,
                    collection_name=cfg.collection_name,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000
                latencies.append(elapsed_ms)

                if cfg.emit_traces:
                    ok = await _emit_tracepilot_record(
                        http_client=http_client,
                        tracepilot_url=cfg.tracepilot_url,
                        trace_id=trace_id,
                        query_text=f"stress_query_{q_idx}",
                        latency_ms=elapsed_ms,
                        user_id=tenant_id,
                        acl_groups=acl or [],
                        retrieved_chunks=res.retrieved_chunks,
                        scenario="scatter_gather_acl_churn" if cfg.enable_day2_churn else "scatter_gather_acl",
                    )
                    if ok:
                        traces_logged += 1
            except Exception:
                errors += 1

    wall_t0 = time.perf_counter()
    await asyncio.gather(*[_run_one(i) for i in range(cfg.total_queries)])
    wall_elapsed = max(time.perf_counter() - wall_t0, 1e-6)

    stop_event.set()
    if churn_task:
        await churn_task

    if http_client:
        await http_client.aclose()

    ram_mb = measure_ram_mb()
    if cfg.drop_after_test:
        backend.reset(user_id=None, collection_name=cfg.collection_name)

    pcts = compute_latency_percentiles(latencies)
    return StressTestReport(
        collection_name=cfg.collection_name,
        total_queries=cfg.total_queries,
        concurrency=cfg.concurrency,
        error_count=errors,
        qps=round(len(latencies) / wall_elapsed, 2),
        min_ms=pcts["min_ms"],
        p50_ms=pcts["p50_ms"],
        p95_ms=pcts["p95_ms"],
        p99_ms=pcts["p99_ms"],
        max_ms=pcts["max_ms"],
        mean_ms=pcts["mean_ms"],
        churn_upserts=churn_counters["upserts"],
        churn_deletes=churn_counters["deletes"],
        ram_mb=ram_mb,
        traces_logged=traces_logged,
    )


def main():
    parser = argparse.ArgumentParser(description="PilotMaster Phase 3 Production Stress Test")
    parser.add_argument("--collection", default="pilotmaster_stress_test")
    parser.add_argument("--skip-ingest", action="store_true")
    parser.add_argument("--vectors", type=int, default=2000)
    parser.add_argument("--queries", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--shards", type=int, default=4)
    parser.add_argument("--quantization", default="sq8", choices=["none", "sq8", "bq"])
    parser.add_argument("--no-churn", action="store_true")
    parser.add_argument("--no-traces", action="store_true")
    args = parser.parse_args()

    cfg = StressTestConfig(
        collection_name=args.collection,
        skip_ingest=args.skip_ingest,
        initial_vectors=args.vectors,
        total_queries=args.queries,
        concurrency=args.concurrency,
        shard_number=args.shards,
        quantization=args.quantization,
        enable_day2_churn=not args.no_churn,
        emit_traces=not args.no_traces,
    )
    report = asyncio.run(run_stress_test(cfg))
    print(json.dumps(asdict(report), indent=2))


if __name__ == "__main__":
    main()

