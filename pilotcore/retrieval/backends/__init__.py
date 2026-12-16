from typing import Optional

from pilotcore.config import VECTOR_BACKEND
from pilotcore.retrieval.backends.base import IndexConfig, VectorStoreBackend
from pilotcore.retrieval.backends.faiss_backend import FaissBackend
from pilotcore.retrieval.backends.qdrant_backend import QdrantBackend

_DEFAULT_BACKEND: Optional[VectorStoreBackend] = None


def get_vector_backend(
    backend_name: Optional[str] = None,
    index_config: Optional[IndexConfig] = None,
) -> VectorStoreBackend:
    """Return a configured VectorStoreBackend ('faiss' or 'qdrant')."""
    global _DEFAULT_BACKEND
    name = (backend_name or VECTOR_BACKEND or "faiss").strip().lower()

    if backend_name is None and index_config is None:
        if _DEFAULT_BACKEND is None:
            _DEFAULT_BACKEND = (
                QdrantBackend() if name == "qdrant" else FaissBackend()
            )
        return _DEFAULT_BACKEND

    if name == "qdrant":
        return QdrantBackend(index_config=index_config)
    return FaissBackend()


__all__ = [
    "IndexConfig",
    "VectorStoreBackend",
    "FaissBackend",
    "QdrantBackend",
    "get_vector_backend",
]

