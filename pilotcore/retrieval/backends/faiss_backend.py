import os
import pickle
import re
import time
from typing import Any, Optional

import faiss
import numpy as np

from pilotcore.config import VECTOR_STORE_DIR
from pilotcore.retrieval.backends.base import VectorStoreBackend
from pilotcore.retrieval.bm25 import build_bm25, load_bm25, save_bm25
from pilotcore.retrieval.embeddings import get_embeddings_batch
from pilotcore.schemas.chunk import Chunk
from pilotcore.schemas.retrieval import RetrievalResult, RetrievedChunk
from pilotcore.tracing.telemetry import emit_event

DEFAULT_DIMENSION = 768


def _get_model_slug(model_name: str | None) -> str:
    if not model_name:
        return "default"
    return re.sub(r"[^a-zA-Z0-9_-]", "_", model_name.split("/")[-1].lower())


def get_user_vector_dir(user_id: int | str) -> str:
    user_dir = os.path.join(VECTOR_STORE_DIR, f"user_{user_id}")
    os.makedirs(user_dir, exist_ok=True)
    return user_dir


def get_index_path(user_id: int | str, model_name: str | None = None) -> str:
    slug = _get_model_slug(model_name)
    if slug in ("default", "all_mpnet_base_v2"):
        return os.path.join(get_user_vector_dir(user_id), "faiss.index")
    return os.path.join(get_user_vector_dir(user_id), f"faiss_{slug}.index")


def get_docs_path(user_id: int | str) -> str:
    return os.path.join(get_user_vector_dir(user_id), "documents.pkl")


def get_bm25_path(user_id: int | str) -> str:
    return os.path.join(get_user_vector_dir(user_id), "bm25.pkl")


def load_user_index(
    user_id: int | str,
    dimension: int = DEFAULT_DIMENSION,
    model_name: str | None = None,
):
    index_path = get_index_path(user_id, model_name)
    if os.path.exists(index_path):
        try:
            index = faiss.read_index(index_path)
            if index.d == dimension:
                return index
        except Exception:
            pass
    return faiss.IndexFlatIP(dimension)


def load_user_documents(user_id: int | str) -> list[dict[str, Any]]:
    docs_path = get_docs_path(user_id)
    if os.path.exists(docs_path):
        try:
            with open(docs_path, "rb") as f:
                docs = pickle.load(f)
                if docs:
                    return docs
        except Exception:
            pass

    # Self-Healing Restoration: If container restarted and disk was wiped, restore chunks from database.
    if user_id:
        try:
            import json
            from DocPilot.backend.app.db.database import SessionLocal
            from DocPilot.backend.app.models.document import Document

            db = SessionLocal()
            user_docs = db.query(Document).filter(Document.owner_id == user_id).all()
            restored_chunks = []
            for doc in user_docs:
                chunks_raw = getattr(doc, "chunks_json", None)
                if chunks_raw:
                    try:
                        parsed = json.loads(chunks_raw)
                        if isinstance(parsed, list):
                            restored_chunks.extend(parsed)
                    except Exception:
                        pass
            db.close()

            if restored_chunks:
                try:
                    with open(docs_path, "wb") as f:
                        pickle.dump(restored_chunks, f)
                    print(
                        f"[Self-Healing] Restored {len(restored_chunks)} document chunks from database for user {user_id}"
                    )
                except Exception:
                    pass
                return restored_chunks
        except Exception as e:
            print(f"[Self-Healing] Database restoration error: {e}")

    return []


def load_user_bm25(user_id: int | str):
    bm25 = load_bm25(get_bm25_path(user_id))
    if bm25 is None:
        docs = load_user_documents(user_id)
        if docs:
            try:
                bm25 = build_bm25(docs)
                if bm25 is not None:
                    save_bm25(bm25, get_bm25_path(user_id))
            except Exception as e:
                print(f"Auto-build BM25 error: {e}")
    return bm25


def save_index(
    user_id: int | str,
    index,
    documents: list[dict[str, Any]],
    model_name: str | None = None,
) -> None:
    faiss.write_index(index, get_index_path(user_id, model_name))
    with open(get_docs_path(user_id), "wb") as f:
        pickle.dump(documents, f)

    # Invalidate stale BM25 cache instead of rebuilding O(N^2) on every document;
    # load_user_bm25() rebuilds it lazily once when lexical/hybrid search runs.
    bm25_path = get_bm25_path(user_id)
    if os.path.exists(bm25_path):
        try:
            os.remove(bm25_path)
        except Exception:
            pass


class FaissBackend(VectorStoreBackend):
    """Local per-user FAISS IndexFlatIP + pickle document store backend."""

    def upsert_chunks(
        self,
        user_id: int | str,
        chunks: list[dict[str, Any]],
        embeddings: list[list[float]],
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> int:
        if not chunks or not embeddings:
            return 0

        dimension = len(embeddings[0])
        index = load_user_index(user_id, dimension=dimension, model_name=embedding_model)
        documents = load_user_documents(user_id)

        vectors = np.array(embeddings, dtype="float32")
        faiss.normalize_L2(vectors)
        index.add(vectors)

        for chunk in chunks:
            documents.append(
                {
                    "document_id": chunk["document_id"],
                    "text": chunk["text"],
                    "source": chunk.get("source") or chunk.get("source_file"),
                    "page": chunk.get("page"),
                    "chunk_id": chunk.get("chunk_id"),
                    "metadata": chunk.get("metadata") or {},
                }
            )

        save_index(user_id, index, documents, model_name=embedding_model)
        return len(chunks)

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
        trace_id = trace_id or "default_trace"
        start_time = time.perf_counter()
        dimension = (
            len(query_embedding)
            if hasattr(query_embedding, "__len__")
            else DEFAULT_DIMENSION
        )
        index = load_user_index(user_id, dimension=dimension, model_name=embedding_model)
        documents = load_user_documents(user_id)

        if len(documents) > 0 and index.ntotal == 0:
            try:
                texts = [doc.get("text", "") for doc in documents if doc.get("text")]
                if texts:
                    embeddings = get_embeddings_batch(texts, embedding_model)
                    if embeddings:
                        idx_dim = len(embeddings[0])
                        index = faiss.IndexFlatIP(idx_dim)
                        vectors = np.array(embeddings, dtype="float32")
                        faiss.normalize_L2(vectors)
                        index.add(vectors)
                        faiss.write_index(index, get_index_path(user_id, embedding_model))
                        print(
                            f"[On-Demand Index] Built FAISS index with {index.ntotal} vectors for model {embedding_model}"
                        )
            except Exception as e:
                print(f"[On-Demand Index] Error building index: {e}")

        if index.ntotal == 0 or len(documents) == 0:
            return RetrievalResult(
                trace_id=trace_id,
                query="embedding_query",
                retrieved_chunks=[],
                latency_ms=0,
                retriever_version="vector_v1",
            )

        vector = np.array([query_embedding], dtype="float32")
        faiss.normalize_L2(vector)

        search_k = min(index.ntotal, max(100, top_k * 5))
        similarities, indices = index.search(vector, search_k)

        retrieved_chunks = []
        doc_id_set = {str(d) for d in document_ids} if document_ids else None
        acl_set = set(acl_groups) if acl_groups else None

        for rank, (similarity, idx) in enumerate(
            zip(similarities[0], indices[0]),
            start=1,
        ):
            if idx < 0 or idx >= len(documents):
                continue

            doc = documents[idx]
            doc_id = str(doc.get("document_id", ""))

            if doc_id_set and doc_id not in doc_id_set:
                continue

            if (
                source
                and not doc_id_set
                and not source.endswith("documents")
                and source != "All Documents"
                and source != doc.get("source")
            ):
                continue

            if acl_set:
                doc_acls = set((doc.get("metadata") or {}).get("acl_groups", []))
                if not acl_set.intersection(doc_acls):
                    continue

            retrieved_chunks.append(
                RetrievedChunk(
                    chunk=Chunk(
                        chunk_id=str(doc.get("chunk_id", f"{doc_id}_{idx}")),
                        document_id=doc_id,
                        user_id=str(user_id),
                        text=doc.get("text", ""),
                        source=doc.get("source"),
                        page_number=doc.get("page"),
                        metadata=doc.get("metadata", {}),
                    ),
                    score=float(similarity),
                    dense_score=float(similarity),
                    dense_rank=rank,
                    retrieval_sources=["dense"],
                )
            )

            if len(retrieved_chunks) >= top_k:
                break

        latency_ms = (time.perf_counter() - start_time) * 1000

        emit_event(
            "vector_retrieval.completed",
            {
                "trace_id": trace_id,
                "latency_ms": latency_ms,
                "retrieved_chunks": len(retrieved_chunks),
                "user_id": user_id,
                "backend": "faiss",
            },
        )

        return RetrievalResult(
            trace_id=trace_id,
            query="embedding_query",
            retrieved_chunks=retrieved_chunks,
            latency_ms=latency_ms,
            retriever_version="vector_v1",
        )

    def delete_by_document(
        self,
        user_id: int | str,
        document_id: int | str,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> None:
        documents = load_user_documents(user_id)
        filtered_documents = [
            doc for doc in documents if str(doc.get("document_id")) != str(document_id)
        ]

        if not filtered_documents:
            self.reset(user_id)
            return

        texts = [doc["text"] for doc in filtered_documents]
        embeddings = get_embeddings_batch(texts, embedding_model)
        dimension = len(embeddings[0]) if embeddings else DEFAULT_DIMENSION

        new_index = faiss.IndexFlatIP(dimension)
        if embeddings:
            vectors = np.array(embeddings, dtype="float32")
            faiss.normalize_L2(vectors)
            new_index.add(vectors)

        save_index(
            user_id,
            new_index,
            filtered_documents,
            model_name=embedding_model,
        )
        print(f"Rebuilt vector index for user {user_id} without document {document_id}")

    def reset(
        self,
        user_id: int | str,
        collection_name: Optional[str] = None,
    ) -> None:
        user_dir = get_user_vector_dir(user_id)
        if os.path.exists(user_dir):
            for f in os.listdir(user_dir):
                try:
                    os.remove(os.path.join(user_dir, f))
                except Exception:
                    pass
        print(f"Vector store reset for user {user_id}")

    def collection_stats(
        self,
        user_id: int | str,
        embedding_model: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> dict[str, Any]:
        index_path = get_index_path(user_id, embedding_model)
        ntotal = 0
        dim = DEFAULT_DIMENSION
        if os.path.exists(index_path):
            try:
                index = faiss.read_index(index_path)
                ntotal = index.ntotal
                dim = index.d
            except Exception:
                pass
        docs = load_user_documents(user_id)
        return {
            "backend": "faiss",
            "ntotal": ntotal,
            "documents_count": len(docs),
            "dimension": dim,
        }

