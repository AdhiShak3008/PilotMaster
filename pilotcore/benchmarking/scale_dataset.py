from dataclasses import dataclass, field
import random
import time
from typing import Any, Iterator, Optional

import numpy as np

from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend


@dataclass
class EvalQuery:
    """A benchmark query with its embedding, text, and ground-truth relevant IDs."""

    query_id: str
    query_text: str
    query_embedding: list[float]
    relevant_ids: dict[str, float] = field(default_factory=dict)  # doc_id -> relevance grade
    user_id: Optional[str] = None
    acl_groups: Optional[list[str]] = None


DATASET_PRESETS = {
    "cohere-wikipedia": {
        "hf_name": "CohereLabs/wikipedia-2023-11-embed-multilingual-v3",
        "hf_config": "en",
        "split": "train",
        "dimension": 1024,
        "has_precomputed_embeddings": True,
    },
    "msmarco": {
        "hf_name": "BeIR/msmarco",
        "hf_config": "corpus",
        "split": "corpus",
        "dimension": 768,
        "has_precomputed_embeddings": False,
    },
    "synthetic": {
        "hf_name": None,
        "hf_config": None,
        "split": None,
        "dimension": 768,
        "has_precomputed_embeddings": True,
    },
}


def iter_synthetic_records(
    max_vectors: int = 10_000,
    dimension: int = 768,
    tenant_count: int = 10,
    acl_pool: Optional[list[str]] = None,
    seed: int = 42,
) -> Iterator[tuple[dict[str, Any], list[float]]]:
    """Generate deterministic L2-normalized synthetic corpus records for offline testing."""
    rng = np.random.default_rng(seed)
    acls = acl_pool or ["eng", "sales", "hr", "finance", "infra"]

    for i in range(max_vectors):
        vec = rng.standard_normal(dimension).astype(np.float32)
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec /= norm

        tenant_id = f"tenant_{i % max(tenant_count, 1)}"
        doc_acl = [acls[i % len(acls)]]
        chunk = {
            "document_id": f"syn_doc_{i}",
            "chunk_id": f"syn_chunk_{i}",
            "text": f"Synthetic benchmark passage {i} covering topic {i % 50} for {tenant_id}.",
            "source": f"synthetic_{i % 20}.txt",
            "page": (i % 10) + 1,
            "acl_groups": doc_acl,
            "metadata": {"user_id": tenant_id, "acl_groups": doc_acl},
        }
        yield chunk, vec.tolist()


def iter_hf_records(
    preset_name: str,
    max_vectors: int = 10_000_000,
    embedding_model: Optional[str] = None,
    tenant_count: int = 10,
    acl_pool: Optional[list[str]] = None,
) -> Iterator[tuple[dict[str, Any], list[float]]]:
    """Stream records from a Hugging Face dataset without loading it into RAM."""
    from datasets import load_dataset

    preset = DATASET_PRESETS.get(preset_name)
    if not preset or not preset["hf_name"]:
        raise ValueError(f"Unknown Hugging Face dataset preset: {preset_name}")

    acls = acl_pool or ["eng", "sales", "hr", "finance", "infra"]
    hf_cfg = preset.get("hf_config")
    ds = (
        load_dataset(preset["hf_name"], hf_cfg, split=preset["split"], streaming=True)
        if hf_cfg
        else load_dataset(preset["hf_name"], split=preset["split"], streaming=True)
    )

    if preset["has_precomputed_embeddings"]:
        for i, row in enumerate(ds):
            if i >= max_vectors:
                break
            emb = row.get("emb") or row.get("embedding")
            if emb is None:
                continue
            doc_id = str(row.get("id") or row.get("_id") or f"{preset_name}_{i}")
            tenant_id = f"tenant_{i % max(tenant_count, 1)}"
            doc_acl = [acls[i % len(acls)]]
            chunk = {
                "document_id": doc_id,
                "chunk_id": f"{doc_id}_0",
                "text": row.get("text") or row.get("title") or "",
                "source": row.get("title") or preset_name,
                "page": 1,
                "acl_groups": doc_acl,
                "metadata": {"user_id": tenant_id, "acl_groups": doc_acl},
            }
            yield chunk, [float(x) for x in emb]
    else:
        from pilotcore.retrieval.embeddings import get_embeddings_batch

        buf_chunks: list[dict[str, Any]] = []
        buf_texts: list[str] = []
        batch_sz = 128

        for i, row in enumerate(ds):
            if i >= max_vectors:
                break
            text = row.get("text") or ""
            if not text:
                continue
            doc_id = str(row.get("_id") or row.get("id") or f"{preset_name}_{i}")
            tenant_id = f"tenant_{i % max(tenant_count, 1)}"
            doc_acl = [acls[i % len(acls)]]
            buf_chunks.append(
                {
                    "document_id": doc_id,
                    "chunk_id": f"{doc_id}_0",
                    "text": text,
                    "source": row.get("title") or preset_name,
                    "page": 1,
                    "acl_groups": doc_acl,
                    "metadata": {"user_id": tenant_id, "acl_groups": doc_acl},
                }
            )
            buf_texts.append(text)

            if len(buf_chunks) >= batch_sz:
                embs = get_embeddings_batch(buf_texts, embedding_model)
                for c, e in zip(buf_chunks, embs):
                    yield c, e
                buf_chunks.clear()
                buf_texts.clear()

        if buf_chunks:
            embs = get_embeddings_batch(buf_texts, embedding_model)
            for c, e in zip(buf_chunks, embs):
                yield c, e


def stream_ingest_to_qdrant(
    backend: QdrantBackend,
    collection_name: str,
    preset_name: str = "cohere-wikipedia",
    max_vectors: int = 10_000_000,
    batch_size: int = 512,
    dimension: int = 768,
    tenant_count: int = 10,
    embedding_model: Optional[str] = None,
    sample_queries_count: int = 100,
    seed: int = 42,
) -> tuple[int, list[EvalQuery]]:
    """
    Stream records into Qdrant in bounded batches and return (total_ingested, eval_queries).
    Uses reservoir sampling on ingested records + slight Gaussian perturbation to build
    reproducible ground-truth EvalQuery items when external qrels are not provided.
    """
    if preset_name == "synthetic":
        iterator = iter_synthetic_records(
            max_vectors=max_vectors,
            dimension=dimension,
            tenant_count=tenant_count,
            seed=seed,
        )
    else:
        iterator = iter_hf_records(
            preset_name=preset_name,
            max_vectors=max_vectors,
            embedding_model=embedding_model,
            tenant_count=tenant_count,
        )

    rng = random.Random(seed)
    np_rng = np.random.default_rng(seed)
    reservoir: list[tuple[dict[str, Any], list[float]]] = []

    batch_chunks: list[dict[str, Any]] = []
    batch_embs: list[list[float]] = []
    total = 0
    t0 = time.perf_counter()

    for idx, (chunk, emb) in enumerate(iterator):
        batch_chunks.append(chunk)
        batch_embs.append(emb)

        # Reservoir sample for ground-truth eval queries
        if sample_queries_count > 0:
            if len(reservoir) < sample_queries_count:
                reservoir.append((chunk, emb))
            else:
                j = rng.randint(0, idx)
                if j < sample_queries_count:
                    reservoir[j] = (chunk, emb)

        if len(batch_chunks) >= batch_size:
            backend.upsert_chunks(
                user_id=None,
                chunks=batch_chunks,
                embeddings=batch_embs,
                collection_name=collection_name,
                batch_size=batch_size,
            )
            total += len(batch_chunks)
            batch_chunks.clear()
            batch_embs.clear()

    if batch_chunks:
        backend.upsert_chunks(
            user_id=None,
            chunks=batch_chunks,
            embeddings=batch_embs,
            collection_name=collection_name,
            batch_size=batch_size,
        )
        total += len(batch_chunks)

    elapsed = time.perf_counter() - t0
    print(f"[ScaleIngest] Ingested {total} vectors into '{collection_name}' in {elapsed:.2f}s")

    eval_queries: list[EvalQuery] = []
    for q_idx, (chunk, emb) in enumerate(reservoir):
        # Add mild query noise so ANN/quantization recall is meaningfully tested
        arr = np.array(emb, dtype=np.float32)
        noise = np_rng.normal(0, 0.03, size=arr.shape).astype(np.float32)
        q_vec = arr + noise
        norm = np.linalg.norm(q_vec)
        if norm > 0:
            q_vec /= norm

        eval_queries.append(
            EvalQuery(
                query_id=f"q_{q_idx}",
                query_text=chunk.get("text", "")[:256],
                query_embedding=q_vec.tolist(),
                relevant_ids={str(chunk["document_id"]): 1.0},
                user_id=None,
                acl_groups=None,
            )
        )

    return total, eval_queries

