import math
import os
import subprocess
from typing import Iterable, Mapping, Optional, Sequence


def recall_at_k(
    retrieved_ids: Sequence[str],
    relevant_ids: set[str] | Sequence[str],
    k: int = 10,
) -> float:
    """Compute Recall@K: fraction of relevant items retrieved in the top-K results."""
    rel_set = {str(r) for r in relevant_ids}
    if not rel_set:
        return 0.0
    top_k = [str(doc_id) for doc_id in retrieved_ids[:k]]
    hits = len(rel_set.intersection(top_k))
    return hits / len(rel_set)


def ndcg_at_k(
    retrieved_ids: Sequence[str],
    relevance_map: Mapping[str, float] | set[str] | Sequence[str],
    k: int = 10,
) -> float:
    """Compute NDCG@K with binary or graded relevance judgments."""
    if isinstance(relevance_map, Mapping):
        rel_scores = {str(doc_id): float(score) for doc_id, score in relevance_map.items() if score > 0}
    else:
        rel_scores = {str(doc_id): 1.0 for doc_id in relevance_map}

    if not rel_scores:
        return 0.0

    dcg = 0.0
    seen: set[str] = set()
    for rank, doc_id in enumerate(retrieved_ids[:k], start=1):
        key = str(doc_id)
        if key in seen:
            continue
        seen.add(key)
        gain = rel_scores.get(key, 0.0)
        if gain > 0:
            dcg += gain / math.log2(rank + 1)

    ideal_gains = sorted(rel_scores.values(), reverse=True)[:k]
    idcg = sum(gain / math.log2(rank + 1) for rank, gain in enumerate(ideal_gains, start=1))
    if idcg == 0.0:
        return 0.0
    return dcg / idcg


def _parse_docker_mem_to_mb(mem_str: str) -> Optional[float]:
    """Parse Docker stats memory string like '1.42GiB / 10GiB' into MB."""
    used = mem_str.split("/")[0].strip()
    multipliers = {
        "B": 1 / (1024 * 1024),
        "KiB": 1 / 1024,
        "KB": 1 / 1000,
        "MiB": 1.0,
        "MB": 1.0,
        "GiB": 1024.0,
        "GB": 1000.0,
    }
    for unit, mult in sorted(multipliers.items(), key=lambda x: -len(x[0])):
        if used.endswith(unit):
            try:
                val = float(used[: -len(unit)].strip())
                return round(val * mult, 2)
            except ValueError:
                return None
    return None


def measure_ram_mb(container_name: str = "pilotmaster-qdrant") -> float:
    """Measure Qdrant container RAM via `docker stats` if available, else current process RSS."""
    try:
        out = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container_name],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        if out:
            parsed = _parse_docker_mem_to_mb(out)
            if parsed is not None:
                return parsed
    except Exception:
        pass

    # Fallback: current Python process RSS (e.g. in-memory test or FAISS)
    try:
        import psutil

        return round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 2)
    except Exception:
        return 0.0


def measure_dir_disk_mb(path: str) -> float:
    """Compute total size on disk (MB) for a storage directory."""
    if not path or not os.path.exists(path):
        return 0.0
    total_bytes = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total_bytes += os.path.getsize(fp)
            except OSError:
                pass
    return round(total_bytes / (1024 * 1024), 2)

