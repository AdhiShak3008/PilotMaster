import argparse
import json
import os
import re
import time
from typing import Any, Callable, Iterator, Optional
import uuid

from qdrant_client import QdrantClient

from pilotcore.retrieval.backends.qdrant_backend import (
    QdrantBackend,
    UAP_ARCHIVE_COLLECTION,
    UAP_ARCHIVE_INDEX_CONFIG,
)
from pilotcore.retrieval.embeddings import get_embeddings_batch

NAMESPACE_UAP = uuid.UUID("9a5f2d10-4c7b-4f88-9b3a-7e2f4b1d9c01")
DEFAULT_EMBEDDING_MODEL = "all-mpnet-base-v2"


def _extract_year(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw if 1800 <= raw <= 2100 else None
    match = re.search(r"\b(1[89]\d{2}|20\d{2})\b", str(raw))
    return int(match.group(1)) if match else None


def parse_reducto_json(data: Any, agency: str, filename: str) -> list[dict[str, Any]]:
    """
    Parse pre-OCR'd Reducto JSON (handles nested result.result.chunks,
    top-level chunks/pages/blocks, and flat text fields) into archive chunk dicts.
    """
    chunks_out: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        return chunks_out

    # Locate Reducto chunks list across known wrapper shapes
    raw_chunks = None
    if isinstance(data.get("result"), dict):
        inner = data["result"]
        if isinstance(inner.get("result"), dict) and isinstance(inner["result"].get("chunks"), list):
            raw_chunks = inner["result"]["chunks"]
        elif isinstance(inner.get("chunks"), list):
            raw_chunks = inner["chunks"]
    elif isinstance(data.get("chunks"), list):
        raw_chunks = data["chunks"]

    doc_id = f"{agency}:{filename}"

    if raw_chunks:
        for idx, ch in enumerate(raw_chunks):
            if not isinstance(ch, dict):
                continue
            text = (ch.get("embed") or ch.get("content") or ch.get("text") or "").strip()
            if not text and isinstance(ch.get("blocks"), list):
                text = "\n".join(
                    (b.get("content") or b.get("text") or "").strip()
                    for b in ch["blocks"]
                    if isinstance(b, dict) and (b.get("content") or b.get("text"))
                ).strip()
            if not text:
                continue

            page = ch.get("page")
            if page is None and isinstance(ch.get("blocks"), list) and ch["blocks"]:
                b0 = ch["blocks"][0]
                if isinstance(b0, dict):
                    page = (b0.get("bbox") or {}).get("page") or b0.get("page")
            page_num = int(page) if isinstance(page, (int, float)) else 1

            chunk_uid = str(
                uuid.uuid5(NAMESPACE_UAP, f"{agency}:{filename}:{page_num}:{idx}")
            )
            chunks_out.append(
                {
                    "document_id": doc_id,
                    "chunk_id": chunk_uid,
                    "text": text,
                    "source": filename,
                    "page": page_num,
                    "source_corpus": "declassified_gov",
                    "agency": agency,
                    "filename": filename,
                    "metadata": {
                        "source_corpus": "declassified_gov",
                        "agency": agency,
                        "filename": filename,
                        "page": page_num,
                    },
                }
            )
        return chunks_out

    # Fallback: pages list or flat blocks/text
    if isinstance(data.get("pages"), list):
        for p_idx, p_obj in enumerate(data["pages"], start=1):
            if not isinstance(p_obj, dict):
                continue
            text = (p_obj.get("text") or p_obj.get("content") or "").strip()
            if not text and isinstance(p_obj.get("blocks"), list):
                text = "\n".join(
                    (b.get("content") or b.get("text") or "").strip()
                    for b in p_obj["blocks"]
                    if isinstance(b, dict)
                ).strip()
            if not text:
                continue
            page_num = int(p_obj.get("page") or p_idx)
            chunk_uid = str(uuid.uuid5(NAMESPACE_UAP, f"{agency}:{filename}:{page_num}:0"))
            chunks_out.append(
                {
                    "document_id": doc_id,
                    "chunk_id": chunk_uid,
                    "text": text,
                    "source": filename,
                    "page": page_num,
                    "source_corpus": "declassified_gov",
                    "agency": agency,
                    "filename": filename,
                    "metadata": {
                        "source_corpus": "declassified_gov",
                        "agency": agency,
                        "filename": filename,
                        "page": page_num,
                    },
                }
            )
        return chunks_out

    flat_text = (data.get("text") or data.get("content") or "").strip()
    if flat_text:
        chunk_uid = str(uuid.uuid5(NAMESPACE_UAP, f"{agency}:{filename}:1:0"))
        chunks_out.append(
            {
                "document_id": doc_id,
                "chunk_id": chunk_uid,
                "text": flat_text,
                "source": filename,
                "page": 1,
                "source_corpus": "declassified_gov",
                "agency": agency,
                "filename": filename,
                "metadata": {
                    "source_corpus": "declassified_gov",
                    "agency": agency,
                    "filename": filename,
                    "page": 1,
                },
            }
        )
    return chunks_out


def iter_reducto_ufocr(limit: Optional[int] = None) -> Iterator[dict[str, Any]]:
    """Sync `reducto/ufocr` dataset and yield parsed zero-OCR chunks."""
    from huggingface_hub import snapshot_download

    repo_dir = snapshot_download("reducto/ufocr", repo_type="dataset")
    emitted = 0
    for root, _, files in os.walk(repo_dir):
        norm_root = root.replace("\\", "/").lower()
        if "/dept_of_war" in norm_root or norm_root.endswith("dept_of_war"):
            agency = "dept_of_war"
        elif "/fbi" in norm_root or norm_root.endswith("fbi"):
            agency = "fbi"
        else:
            continue

        for fname in sorted(files):
            if not fname.lower().endswith(".json"):
                continue
            fpath = os.path.join(root, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue

            for ch in parse_reducto_json(data, agency=agency, filename=fname):
                yield ch
                emitted += 1
                if limit is not None and emitted >= limit:
                    return


def normalize_nuforc_record(row: dict[str, Any], idx: int) -> Optional[dict[str, Any]]:
    """Normalize a NUFORC/MUFON witness row into an archive chunk dict."""
    summary = (
        row.get("summary")
        or row.get("comments")
        or row.get("text")
        or row.get("description")
        or row.get("Context")
        or ""
    )
    summary = str(summary).strip()
    if not summary:
        return None

    country = str(row.get("country") or "us").strip().lower()
    state = str(row.get("state") or "").strip().upper() or None
    city = str(row.get("city") or "").strip()
    shape = str(row.get("shape") or "").strip()
    year = _extract_year(
        row.get("year") or row.get("datetime") or row.get("date_posted") or row.get("occurred")
    )

    row_id = str(row.get("id") or row.get("_id") or f"row_{idx}")
    doc_id = f"nuforc_{row_id}"
    chunk_uid = str(uuid.uuid5(NAMESPACE_UAP, f"nuforc:{row_id}:{summary[:64]}"))

    header_parts = [p for p in [city, state, country.upper() if country else None, str(year) if year else None, shape] if p]
    full_text = f"[{' | '.join(header_parts)}] {summary}" if header_parts else summary

    meta: dict[str, Any] = {
        "source_corpus": "nuforc_mufon",
        "country": country,
        "state": state,
        "year": year,
        "city": city,
        "shape": shape,
    }
    return {
        "document_id": doc_id,
        "chunk_id": chunk_uid,
        "text": full_text,
        "source": doc_id,
        "page": 1,
        "source_corpus": "nuforc_mufon",
        "country": country,
        "state": state,
        "year": year,
        "metadata": meta,
    }


def iter_nuforc_records(
    dataset_name: str = "cjc0013/Ufo_data_clustered",
    limit: Optional[int] = None,
) -> Iterator[dict[str, Any]]:
    """Stream NUFORC/MUFON witness sightings with fallback for malformed CSVs."""
    from datasets import load_dataset

    emitted = 0
    try:
        ds = load_dataset(dataset_name, split="train", streaming=True)
        for idx, row in enumerate(ds):
            chunk = normalize_nuforc_record(dict(row), idx)
            if chunk:
                yield chunk
                emitted += 1
                if limit is not None and emitted >= limit:
                    return
        return
    except Exception as exc:
        print(f"[UAPIngest] Primary dataset '{dataset_name}' stream fallback ({exc}); trying jason1966/NUFORC_ufo-sightings...")

    import pandas as pd
    from huggingface_hub import hf_hub_url

    csv_url = hf_hub_url(
        repo_id="jason1966/NUFORC_ufo-sightings",
        filename="complete.csv",
        repo_type="dataset",
    )
    row_idx = 0
    for df_chunk in pd.read_csv(csv_url, on_bad_lines="skip", chunksize=512, low_memory=False):
        for _, row in df_chunk.iterrows():
            chunk = normalize_nuforc_record(row.to_dict(), row_idx)
            row_idx += 1
            if chunk:
                yield chunk
                emitted += 1
                if limit is not None and emitted >= limit:
                    return


def ingest_uap_archive(
    source: str = "all",
    limit: Optional[int] = None,
    batch_size: int = 512,
    nuforc_dataset: str = "cjc0013/Ufo_data_clustered",
    collection_name: str = UAP_ARCHIVE_COLLECTION,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    client: Optional[QdrantClient] = None,
    embed_fn: Optional[Callable[[list[str], Optional[str]], list[list[float]]]] = None,
) -> dict[str, Any]:
    """Ingest declassified gov Reducto JSONs and/or NUFORC witness logs into docpilot_uap_archive."""
    backend = QdrantBackend(index_config=UAP_ARCHIVE_INDEX_CONFIG, client=client)
    backend.ensure_collection(collection_name, dimension=UAP_ARCHIVE_INDEX_CONFIG.dimension)
    backend.set_indexing_threshold(collection_name, 0)

    embed = embed_fn or get_embeddings_batch
    t0 = time.perf_counter()
    gov_count = 0
    nuforc_count = 0

    def _flush(buf: list[dict[str, Any]]) -> int:
        if not buf:
            return 0
        texts = [c["text"] for c in buf]
        embs = embed(texts, embedding_model)
        return backend.upsert_chunks(
            user_id=None,
            chunks=buf,
            embeddings=embs,
            collection_name=collection_name,
            batch_size=batch_size,
        )

    try:
        buf: list[dict[str, Any]] = []
        if source in ("all", "gov"):
            for ch in iter_reducto_ufocr(limit=limit):
                buf.append(ch)
                if len(buf) >= batch_size:
                    gov_count += _flush(buf)
                    buf.clear()
            if buf:
                gov_count += _flush(buf)
                buf.clear()

        if source in ("all", "nuforc"):
            for ch in iter_nuforc_records(dataset_name=nuforc_dataset, limit=limit):
                buf.append(ch)
                if len(buf) >= batch_size:
                    nuforc_count += _flush(buf)
                    buf.clear()
            if buf:
                nuforc_count += _flush(buf)
                buf.clear()
    finally:
        backend.set_indexing_threshold(collection_name, UAP_ARCHIVE_INDEX_CONFIG.memmap_threshold_kb)

    elapsed = time.perf_counter() - t0
    return {
        "collection": collection_name,
        "gov_chunks": gov_count,
        "nuforc_chunks": nuforc_count,
        "total_chunks": gov_count + nuforc_count,
        "elapsed_sec": round(elapsed, 2),
    }


def main():
    parser = argparse.ArgumentParser(description="PilotMaster Phase 5: Zero-OCR UAP Archive Ingester")
    parser.add_argument("--source", default="all", choices=["all", "gov", "nuforc"])
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--nuforc-dataset", default="cjc0013/Ufo_data_clustered")
    parser.add_argument("--collection", default=UAP_ARCHIVE_COLLECTION)
    args = parser.parse_args()

    stats = ingest_uap_archive(
        source=args.source,
        limit=args.limit,
        batch_size=args.batch_size,
        nuforc_dataset=args.nuforc_dataset,
        collection_name=args.collection,
    )
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()

