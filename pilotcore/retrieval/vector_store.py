from pilotcore.retrieval.backends import get_vector_backend
from pilotcore.retrieval.backends.faiss_backend import (
    DEFAULT_DIMENSION,
    get_bm25_path,
    get_docs_path,
    get_index_path,
    get_user_vector_dir,
    load_user_bm25,
    load_user_documents,
    load_user_index,
    save_index,
)
from pilotcore.retrieval.embeddings import get_embeddings_batch


def add_chunks_batch(
    user_id,
    chunks: list[dict],
    embedding_model: str | None = None,
    backend=None,
):
    """Fast batch insertion of document chunks into the configured vector backend."""
    if not chunks:
        return 0

    texts = [chunk["text"] for chunk in chunks]
    embeddings = get_embeddings_batch(texts, embedding_model)
    if not embeddings:
        return 0

    active_backend = backend or get_vector_backend()
    count = active_backend.upsert_chunks(
        user_id=user_id,
        chunks=chunks,
        embeddings=embeddings,
        embedding_model=embedding_model,
    )
    print(f"Batch saved {count} chunks for user {user_id}.")
    return count


def add_vector(
    user_id,
    embedding,
    text,
    source,
    page,
    chunk_id,
    document_id,
    metadata=None,
    embedding_model=None,
    backend=None,
):
    active_backend = backend or get_vector_backend()
    chunk = {
        "document_id": document_id,
        "text": text,
        "source": source,
        "page": page,
        "chunk_id": chunk_id,
        "metadata": metadata or {},
    }
    return active_backend.upsert_chunks(
        user_id=user_id,
        chunks=[chunk],
        embeddings=[list(embedding)],
        embedding_model=embedding_model,
    )


def search_vectors(
    user_id,
    query_embedding,
    trace_id: str | None = None,
    source=None,
    document_ids=None,
    acl_groups=None,
    top_k=10,
    embedding_model=None,
    collection_name=None,
    search_params=None,
    backend=None,
):
    active_backend = backend or get_vector_backend()
    return active_backend.search(
        user_id=user_id,
        query_embedding=query_embedding,
        trace_id=trace_id,
        source=source,
        document_ids=document_ids,
        acl_groups=acl_groups,
        top_k=top_k,
        embedding_model=embedding_model,
        collection_name=collection_name,
        search_params=search_params,
    )


def reset_vector_store(user_id: int, backend=None):
    active_backend = backend or get_vector_backend()
    active_backend.reset(user_id=user_id)


def rebuild_index_without_document(
    user_id: int,
    document_id: int,
    embedding_model: str | None = None,
    backend=None,
):
    active_backend = backend or get_vector_backend()
    active_backend.delete_by_document(
        user_id=user_id,
        document_id=document_id,
        embedding_model=embedding_model,
    )


__all__ = [
    "DEFAULT_DIMENSION",
    "get_user_vector_dir",
    "get_index_path",
    "get_docs_path",
    "get_bm25_path",
    "load_user_index",
    "load_user_documents",
    "load_user_bm25",
    "save_index",
    "add_chunks_batch",
    "add_vector",
    "search_vectors",
    "reset_vector_store",
    "rebuild_index_without_document",
]
