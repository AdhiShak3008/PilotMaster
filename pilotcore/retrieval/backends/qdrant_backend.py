from collections import Counter
import re
import time
import uuid
import zlib
from typing import Any, Optional

from qdrant_client import QdrantClient, models

from pilotcore.config import (
    QDRANT_API_KEY,
    QDRANT_COLLECTION_PREFIX,
    QDRANT_GRPC_PORT,
    QDRANT_MEMMAP_THRESHOLD_KB,
    QDRANT_PREFER_GRPC,
    QDRANT_QUANTIZATION,
    QDRANT_REPLICATION_FACTOR,
    QDRANT_SHARD_NUMBER,
    QDRANT_URL,
)
from pilotcore.retrieval.backends.base import IndexConfig, VectorStoreBackend
from pilotcore.retrieval.bm25 import tokenize
from pilotcore.schemas.chunk import Chunk
from pilotcore.schemas.retrieval import RetrievalResult, RetrievedChunk
from pilotcore.tracing.telemetry import emit_event

DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "sparse"
UAP_ARCHIVE_COLLECTION = "docpilot_uap_archive"
UAP_ARCHIVE_INDEX_CONFIG = IndexConfig(
    dimension=768,
    shard_number=4,
    on_disk=True,
    hnsw_on_disk=True,
    memmap_threshold_kb=20000,
    quantization="bq",
    oversampling=4.0,
    rescore=True,
)
_POINT_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


def encode_sparse_bm25(text: str, k1: float = 1.2) -> models.SparseVector:
    """Deterministically encode text into a BM25-TF sparse vector; Qdrant Modifier.IDF applies IDF."""
    tokens = tokenize(text or "")
    if not tokens:
        return models.SparseVector(indices=[], values=[])

    counts = Counter(tokens)
    hashed: dict[int, float] = {}
    for tok, tf in counts.items():
        idx = zlib.crc32(tok.encode("utf-8")) & 0x7FFFFFFF
        tf_weight = (tf * (k1 + 1.0)) / (tf + k1)
        # Sum on rare hash collision so indices remain strictly unique
        hashed[idx] = hashed.get(idx, 0.0) + float(tf_weight)

    sorted_items = sorted(hashed.items())
    return models.SparseVector(
        indices=[i for i, _ in sorted_items],
        values=[v for _, v in sorted_items],
    )


def _slugify(value: Optional[str]) -> str:
    if not value:
        return "default"
    return re.sub(r"[^a-zA-Z0-9_-]", "_", value.split("/")[-1].lower())


def _deterministic_point_id(
    user_id: int | str | None,
    document_id: int | str | None,
    chunk_id: int | str | None,
) -> str:
    if chunk_id is None:
        return str(uuid.uuid4())
    raw = f"{user_id}:{document_id}:{chunk_id}"
    return str(uuid.uuid5(_POINT_NAMESPACE, raw))


def _build_quantization_config(quantization: str):
    q = (quantization or "none").strip().lower()
    if q == "sq8":
        return models.ScalarQuantization(
            scalar=models.ScalarQuantizationConfig(
                type=models.ScalarType.INT8,
                quantile=0.99,
                always_ram=True,
            )
        )
    if q == "bq":
        return models.BinaryQuantization(
            binary=models.BinaryQuantizationConfig(
                always_ram=True,
            )
        )
    return None


class QdrantBackend(VectorStoreBackend):
    """Qdrant vector store backend with disk mmap, sharding, quantization, and native ACL pre-filtering."""

    def __init__(
        self,
        url: Optional[str] = None,
        grpc_port: Optional[int] = None,
        prefer_grpc: Optional[bool] = None,
        api_key: Optional[str] = None,
        collection_prefix: Optional[str] = None,
        index_config: Optional[IndexConfig] = None,
        client: Optional[QdrantClient] = None,
    ):
        self.url = url or QDRANT_URL
        self.grpc_port = grpc_port if grpc_port is not None else QDRANT_GRPC_PORT
        self.prefer_grpc = (
            prefer_grpc if prefer_grpc is not None else QDRANT_PREFER_GRPC
        )
        self.api_key = api_key if api_key is not None else QDRANT_API_KEY
        self.collection_prefix = collection_prefix or QDRANT_COLLECTION_PREFIX
        self.index_config = index_config or IndexConfig(
            shard_number=QDRANT_SHARD_NUMBER,
            replication_factor=QDRANT_REPLICATION_FACTOR,
            on_disk=True,
            hnsw_on_disk=True,
            memmap_threshold_kb=QDRANT_MEMMAP_THRESHOLD_KB,
            quantization=QDRANT_QUANTIZATION,
        )
        self._client = client
        self._initialized_collections: set[str] = set()

    @property
    def client(self) -> QdrantClient:
        if self._client is None:
            self._client = QdrantClient(
                url=self.url,
                grpc_port=self.grpc_port,
                prefer_grpc=self.prefer_grpc,
                api_key=self.api_key,
                timeout=60,
            )
        return self._client

    def resolve_collection_name(
        self,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> str:
        if collection_name:
            return collection_name
        slug = _slugify(embedding_model)
        if slug in ("all-mpnet-base-v2", "all_mpnet_base_v2"):
            slug = "default"
        return f"{self.collection_prefix}_{slug}"

    def ensure_collection(
        self,
        collection_name: str,
        dimension: int,
        index_config: Optional[IndexConfig] = None,
    ) -> None:
        if collection_name in self._initialized_collections:
            return

        cfg = index_config or self.index_config
        if not self.client.collection_exists(collection_name):
            quant_cfg = _build_quantization_config(cfg.quantization)
            self.client.create_collection(
                collection_name=collection_name,
                vectors_config={
                    DENSE_VECTOR_NAME: models.VectorParams(
                        size=dimension,
                        distance=models.Distance.COSINE,
                        on_disk=cfg.on_disk,
                    )
                },
                sparse_vectors_config={
                    SPARSE_VECTOR_NAME: models.SparseVectorParams(
                        modifier=models.Modifier.IDF,
                    )
                },
                shard_number=cfg.shard_number,
                replication_factor=cfg.replication_factor,
                hnsw_config=models.HnswConfigDiff(
                    m=cfg.hnsw_m,
                    ef_construct=cfg.hnsw_ef_construct,
                    on_disk=cfg.hnsw_on_disk,
                ),
                optimizers_config=models.OptimizersConfigDiff(
                    memmap_threshold=cfg.memmap_threshold_kb,
                ),
                quantization_config=quant_cfg,
                on_disk_payload=True,
            )

            # Create payload indexes for HNSW-aware multi-tenant ACL & archive pre-filtering
            for field_name, schema in [
                ("user_id", models.KeywordIndexParams(type="keyword", is_tenant=True)),
                ("document_id", models.PayloadSchemaType.KEYWORD),
                ("source", models.PayloadSchemaType.KEYWORD),
                ("acl_groups", models.PayloadSchemaType.KEYWORD),
                ("workspace_id", models.PayloadSchemaType.KEYWORD),
                ("source_corpus", models.PayloadSchemaType.KEYWORD),
                ("agency", models.PayloadSchemaType.KEYWORD),
                ("filename", models.PayloadSchemaType.KEYWORD),
                ("country", models.PayloadSchemaType.KEYWORD),
                ("state", models.PayloadSchemaType.KEYWORD),
                ("year", models.PayloadSchemaType.INTEGER),
            ]:
                try:
                    self.client.create_payload_index(
                        collection_name=collection_name,
                        field_name=field_name,
                        field_schema=schema,
                    )
                except Exception:
                    # In-memory test clients or pre-existing indexes may raise
                    pass

        self._initialized_collections.add(collection_name)

    def set_indexing_threshold(self, collection_name: str, threshold_kb: int) -> None:
        """Pause (0) or restore HNSW indexing threshold during bulk archive ingestion."""
        if not self.client.collection_exists(collection_name):
            return
        try:
            self.client.update_collection(
                collection_name=collection_name,
                optimizers_config=models.OptimizersConfigDiff(
                    indexing_threshold=threshold_kb,
                ),
            )
        except Exception:
            # In-memory test clients may not support update_collection
            pass

    def upsert_chunks(
        self,
        user_id: int | str,
        chunks: list[dict[str, Any]],
        embeddings: list[list[float]],
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
        batch_size: int = 256,
    ) -> int:
        if not chunks or not embeddings:
            return 0

        col_name = self.resolve_collection_name(embedding_model, collection_name)
        dimension = len(embeddings[0])
        self.ensure_collection(col_name, dimension=dimension)

        points: list[models.PointStruct] = []
        for chunk, vec in zip(chunks, embeddings):
            doc_id = str(chunk.get("document_id", ""))
            chunk_id = chunk.get("chunk_id")
            metadata = chunk.get("metadata") or {}
            acl_groups = chunk.get("acl_groups") or metadata.get("acl_groups") or []

            point_id = _deterministic_point_id(user_id, doc_id, chunk_id)
            text = chunk.get("text", "")
            payload = {
                "user_id": str(user_id) if user_id is not None else "",
                "document_id": doc_id,
                "chunk_id": str(chunk_id) if chunk_id is not None else point_id,
                "text": text,
                "source": chunk.get("source") or chunk.get("source_file"),
                "page": chunk.get("page"),
                "acl_groups": [str(g) for g in acl_groups],
                "metadata": metadata,
            }
            for key in ("workspace_id", "source_corpus", "agency", "filename", "country", "state"):
                val = chunk.get(key) if chunk.get(key) is not None else metadata.get(key)
                if val is not None:
                    payload[key] = str(val)
            year_val = chunk.get("year") if chunk.get("year") is not None else metadata.get("year")
            if year_val is not None:
                try:
                    payload["year"] = int(year_val)
                except (TypeError, ValueError):
                    pass
            points.append(
                models.PointStruct(
                    id=point_id,
                    vector={
                        DENSE_VECTOR_NAME: vec,
                        SPARSE_VECTOR_NAME: encode_sparse_bm25(text),
                    },
                    payload=payload,
                )
            )

        for i in range(0, len(points), batch_size):
            self.client.upsert(
                collection_name=col_name,
                points=points[i : i + batch_size],
                wait=True,
            )

        return len(points)

    def _build_filter(
        self,
        user_id: int | str | None,
        source: Optional[str] = None,
        document_ids: Optional[list[Any]] = None,
        acl_groups: Optional[list[str]] = None,
        extra_filters: Optional[dict[str, Any]] = None,
    ) -> Optional[models.Filter]:
        must: list[models.Condition] = []

        if user_id is not None:
            must.append(
                models.FieldCondition(
                    key="user_id",
                    match=models.MatchValue(value=str(user_id)),
                )
            )

        if document_ids:
            must.append(
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchAny(any=[str(d) for d in document_ids]),
                )
            )
        elif (
            source
            and not source.endswith("documents")
            and source != "All Documents"
        ):
            must.append(
                models.FieldCondition(
                    key="source",
                    match=models.MatchValue(value=source),
                )
            )

        if acl_groups:
            must.append(
                models.FieldCondition(
                    key="acl_groups",
                    match=models.MatchAny(any=[str(g) for g in acl_groups]),
                )
            )

        if extra_filters:
            for key in ("workspace_id", "source_corpus", "agency", "filename", "country", "state"):
                val = extra_filters.get(key)
                if val:
                    must.append(
                        models.FieldCondition(
                            key=key,
                            match=models.MatchValue(value=str(val)),
                        )
                    )
            year_min = extra_filters.get("year_min")
            year_max = extra_filters.get("year_max")
            if year_min is not None or year_max is not None:
                must.append(
                    models.FieldCondition(
                        key="year",
                        range=models.Range(
                            gte=int(year_min) if year_min is not None else None,
                            lte=int(year_max) if year_max is not None else None,
                        ),
                    )
                )

        return models.Filter(must=must) if must else None

    def _build_search_params(
        self, search_params: Optional[dict[str, Any]] = None
    ) -> Optional[models.SearchParams]:
        if not search_params and self.index_config.quantization == "none":
            return None

        sp = search_params or {}
        oversampling = sp.get("oversampling", self.index_config.oversampling)
        rescore = sp.get("rescore", self.index_config.rescore)
        hnsw_ef = sp.get("hnsw_ef")

        quant_params = None
        if (
            self.index_config.quantization != "none"
            or "oversampling" in sp
            or "rescore" in sp
        ):
            quant_params = models.QuantizationSearchParams(
                oversampling=float(oversampling) if oversampling else 1.0,
                rescore=bool(rescore),
            )

        return models.SearchParams(
            hnsw_ef=hnsw_ef,
            quantization=quant_params,
        )

    def _points_to_retrieved_chunks(
        self,
        points,
        user_id: int | str | None,
        mode: str = "dense",
    ) -> list[RetrievedChunk]:
        retrieved_chunks: list[RetrievedChunk] = []
        for rank, point in enumerate(points, start=1):
            payload = point.payload or {}
            doc_id = str(payload.get("document_id", ""))
            score = float(point.score) if point.score is not None else 0.0

            meta = dict(payload.get("metadata") or {})
            for key in ("source_corpus", "agency", "filename", "country", "state", "year", "page"):
                if payload.get(key) is not None and key not in meta:
                    meta[key] = payload[key]

            kwargs: dict[str, Any] = {
                "chunk": Chunk(
                    chunk_id=str(payload.get("chunk_id", point.id)),
                    document_id=doc_id,
                    user_id=str(user_id),
                    text=payload.get("text", ""),
                    source=payload.get("source"),
                    page_number=payload.get("page"),
                    metadata=meta,
                ),
                "score": score,
            }
            if mode == "dense":
                kwargs["dense_score"] = score
                kwargs["dense_rank"] = rank
                kwargs["retrieval_sources"] = ["dense"]
            elif mode == "sparse":
                kwargs["bm25_score"] = score
                kwargs["bm25_rank"] = rank
                kwargs["retrieval_sources"] = ["sparse_bm25"]
            else:
                kwargs["rrf_score"] = score
                kwargs["retrieval_sources"] = ["dense", "sparse_bm25"]

            retrieved_chunks.append(RetrievedChunk(**kwargs))
        return retrieved_chunks

    def search(
        self,
        user_id: int | str,
        query_embedding: list[float],
        trace_id: Optional[str] = None,
        source: Optional[str] = None,
        document_ids: Optional[list[Any]] = None,
        acl_groups: Optional[list[str]] = None,
        top_k: int = 10,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
        search_params: Optional[dict[str, Any]] = None,
        extra_filters: Optional[dict[str, Any]] = None,
    ) -> RetrievalResult:
        trace_id = trace_id or "default_trace"
        start_time = time.perf_counter()
        col_name = self.resolve_collection_name(embedding_model, collection_name)

        if not self.client.collection_exists(col_name):
            return RetrievalResult(
                trace_id=trace_id,
                query="embedding_query",
                retrieved_chunks=[],
                latency_ms=0,
                retriever_version="qdrant_v1",
            )

        query_filter = self._build_filter(
            user_id=user_id,
            source=source,
            document_ids=document_ids,
            acl_groups=acl_groups,
            extra_filters=extra_filters,
        )
        qdrant_search_params = self._build_search_params(search_params)

        response = self.client.query_points(
            collection_name=col_name,
            query=list(query_embedding),
            using=DENSE_VECTOR_NAME,
            query_filter=query_filter,
            limit=top_k,
            with_payload=True,
            search_params=qdrant_search_params,
        )

        retrieved_chunks = self._points_to_retrieved_chunks(
            response.points, user_id=user_id, mode="dense"
        )
        latency_ms = (time.perf_counter() - start_time) * 1000

        emit_event(
            "vector_retrieval.completed",
            {
                "trace_id": trace_id,
                "latency_ms": latency_ms,
                "retrieved_chunks": len(retrieved_chunks),
                "user_id": user_id,
                "backend": "qdrant",
                "collection": col_name,
            },
        )

        return RetrievalResult(
            trace_id=trace_id,
            query="embedding_query",
            retrieved_chunks=retrieved_chunks,
            latency_ms=latency_ms,
            retriever_version="qdrant_v1",
        )

    def search_sparse(
        self,
        user_id: int | str,
        query_text: str,
        trace_id: Optional[str] = None,
        source: Optional[str] = None,
        document_ids: Optional[list[Any]] = None,
        acl_groups: Optional[list[str]] = None,
        top_k: int = 10,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
        extra_filters: Optional[dict[str, Any]] = None,
    ) -> RetrievalResult:
        """Lexical sparse-vector search in Qdrant (replaces in-memory bm25.pkl)."""
        trace_id = trace_id or "default_trace"
        start_time = time.perf_counter()
        col_name = self.resolve_collection_name(embedding_model, collection_name)

        if not self.client.collection_exists(col_name):
            return RetrievalResult(
                trace_id=trace_id,
                query=query_text,
                retrieved_chunks=[],
                latency_ms=0,
                retriever_version="qdrant_sparse_v1",
            )

        query_filter = self._build_filter(
            user_id=user_id,
            source=source,
            document_ids=document_ids,
            acl_groups=acl_groups,
            extra_filters=extra_filters,
        )
        sparse_query = encode_sparse_bm25(query_text)
        response = self.client.query_points(
            collection_name=col_name,
            query=sparse_query,
            using=SPARSE_VECTOR_NAME,
            query_filter=query_filter,
            limit=top_k,
            with_payload=True,
        )

        retrieved_chunks = self._points_to_retrieved_chunks(
            response.points, user_id=user_id, mode="sparse"
        )
        latency_ms = (time.perf_counter() - start_time) * 1000

        emit_event(
            "sparse_retrieval.completed",
            {
                "trace_id": trace_id,
                "latency_ms": latency_ms,
                "retrieved_chunks": len(retrieved_chunks),
                "user_id": user_id,
                "backend": "qdrant",
                "collection": col_name,
            },
        )

        return RetrievalResult(
            trace_id=trace_id,
            query=query_text,
            retrieved_chunks=retrieved_chunks,
            latency_ms=latency_ms,
            retriever_version="qdrant_sparse_v1",
        )

    def search_hybrid(
        self,
        user_id: int | str,
        query_text: str,
        query_embedding: list[float],
        trace_id: Optional[str] = None,
        source: Optional[str] = None,
        document_ids: Optional[list[Any]] = None,
        acl_groups: Optional[list[str]] = None,
        top_k: int = 10,
        prefetch_limit: Optional[int] = None,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
        search_params: Optional[dict[str, Any]] = None,
        extra_filters: Optional[dict[str, Any]] = None,
    ) -> RetrievalResult:
        """Native Qdrant hybrid retrieval using Prefetch (dense + sparse) and Fusion.RRF."""
        trace_id = trace_id or "default_trace"
        start_time = time.perf_counter()
        col_name = self.resolve_collection_name(embedding_model, collection_name)

        if not self.client.collection_exists(col_name):
            return RetrievalResult(
                trace_id=trace_id,
                query=query_text,
                retrieved_chunks=[],
                latency_ms=0,
                retriever_version="qdrant_hybrid_rrf_v1",
            )

        query_filter = self._build_filter(
            user_id=user_id,
            source=source,
            document_ids=document_ids,
            acl_groups=acl_groups,
            extra_filters=extra_filters,
        )
        qdrant_search_params = self._build_search_params(search_params)
        pf_limit = prefetch_limit or max(top_k * 3, 30)
        sparse_query = encode_sparse_bm25(query_text)

        prefetch = [
            models.Prefetch(
                query=list(query_embedding),
                using=DENSE_VECTOR_NAME,
                filter=query_filter,
                limit=pf_limit,
                params=qdrant_search_params,
            ),
            models.Prefetch(
                query=sparse_query,
                using=SPARSE_VECTOR_NAME,
                filter=query_filter,
                limit=pf_limit,
            ),
        ]

        response = self.client.query_points(
            collection_name=col_name,
            prefetch=prefetch,
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=top_k,
            with_payload=True,
        )

        retrieved_chunks = self._points_to_retrieved_chunks(
            response.points, user_id=user_id, mode="hybrid"
        )
        latency_ms = (time.perf_counter() - start_time) * 1000

        emit_event(
            "hybrid_retrieval.completed",
            {
                "trace_id": trace_id,
                "latency_ms": latency_ms,
                "retrieved_chunks": len(retrieved_chunks),
                "user_id": user_id,
                "backend": "qdrant",
                "collection": col_name,
            },
        )

        return RetrievalResult(
            trace_id=trace_id,
            query=query_text,
            retrieved_chunks=retrieved_chunks,
            latency_ms=latency_ms,
            retriever_version="qdrant_hybrid_rrf_v1",
        )

    def delete_by_document(
        self,
        user_id: int | str,
        document_id: int | str,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> None:
        col_name = self.resolve_collection_name(embedding_model, collection_name)
        if not self.client.collection_exists(col_name):
            return

        must: list[models.Condition] = [
            models.FieldCondition(
                key="document_id",
                match=models.MatchValue(value=str(document_id)),
            )
        ]
        if user_id is not None:
            must.append(
                models.FieldCondition(
                    key="user_id",
                    match=models.MatchValue(value=str(user_id)),
                )
            )

        self.client.delete(
            collection_name=col_name,
            points_selector=models.FilterSelector(filter=models.Filter(must=must)),
            wait=True,
        )

    def reset(
        self,
        user_id: int | str,
        collection_name: Optional[str] = None,
    ) -> None:
        if collection_name:
            if self.client.collection_exists(collection_name):
                if user_id is None:
                    self.client.delete_collection(collection_name)
                    self._initialized_collections.discard(collection_name)
                else:
                    self.client.delete(
                        collection_name=collection_name,
                        points_selector=models.FilterSelector(
                            filter=models.Filter(
                                must=[
                                    models.FieldCondition(
                                        key="user_id",
                                        match=models.MatchValue(value=str(user_id)),
                                    )
                                ]
                            )
                        ),
                        wait=True,
                    )
            return

        # Reset user points across all existing collections with our prefix
        collections = self.client.get_collections().collections
        for col in collections:
            if not col.name.startswith(self.collection_prefix):
                continue
            if user_id is None:
                self.client.delete_collection(col.name)
                self._initialized_collections.discard(col.name)
            else:
                self.client.delete(
                    collection_name=col.name,
                    points_selector=models.FilterSelector(
                        filter=models.Filter(
                            must=[
                                models.FieldCondition(
                                    key="user_id",
                                    match=models.MatchValue(value=str(user_id)),
                                )
                            ]
                        )
                    ),
                    wait=True,
                )

    def collection_stats(
        self,
        user_id: int | str,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> dict[str, Any]:
        col_name = self.resolve_collection_name(embedding_model, collection_name)
        if not self.client.collection_exists(col_name):
            return {"backend": "qdrant", "collection": col_name, "exists": False, "points_count": 0}

        info = self.client.get_collection(col_name)
        return {
            "backend": "qdrant",
            "collection": col_name,
            "exists": True,
            "points_count": info.points_count,
            "indexed_vectors_count": info.indexed_vectors_count,
            "segments_count": info.segments_count,
            "status": str(info.status),
        }

