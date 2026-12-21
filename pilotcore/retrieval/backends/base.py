from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

from pilotcore.schemas.retrieval import RetrievalResult


@dataclass
class IndexConfig:
    """Configuration for vector collection indexing, storage, and quantization."""

    dimension: int = 768
    shard_number: int = 4
    replication_factor: int = 1
    on_disk: bool = True
    hnsw_on_disk: bool = True
    memmap_threshold_kb: int = 20000
    hnsw_m: int = 16
    hnsw_ef_construct: int = 100
    quantization: str = "none"  # "none" | "sq8" | "bq"
    oversampling: float = 1.0
    rescore: bool = False


class VectorStoreBackend(ABC):
    """Abstract storage & retrieval backend for dense vector collections."""

    @abstractmethod
    def upsert_chunks(
        self,
        user_id: int | str,
        chunks: list[dict[str, Any]],
        embeddings: list[list[float]],
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> int:
        """Insert or update chunks and their precomputed embeddings. Returns count upserted."""

    @abstractmethod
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
    ) -> RetrievalResult:
        """Search dense vectors with optional tenant, document, source, and ACL filters."""

    @abstractmethod
    def delete_by_document(
        self,
        user_id: int | str,
        document_id: int | str,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> None:
        """Remove all vectors belonging to a specific document."""

    @abstractmethod
    def reset(
        self,
        user_id: int | str,
        collection_name: Optional[str] = None,
    ) -> None:
        """Clear all stored vectors for a user or collection."""

    @abstractmethod
    def collection_stats(
        self,
        user_id: int | str,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return vector count and backend-specific storage/index statistics."""

