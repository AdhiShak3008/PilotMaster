from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from DocPilot.backend.app.core.dependencies import get_current_user
from pilotcore.retrieval.backends.qdrant_backend import (
    QdrantBackend,
    UAP_ARCHIVE_INDEX_CONFIG,
)
from pilotcore.runtime.experiment_config import ExperimentConfig
from pilotcore.runtime.pipeline import run_pipeline

router = APIRouter()


class InvestigativeQueryRequest(BaseModel):
    question: str
    archive: Literal["uap"] = "uap"
    source_corpus: Optional[Literal["declassified_gov", "nuforc_mufon"]] = None
    agency: Optional[Literal["dept_of_war", "fbi"]] = None
    state: Optional[str] = None
    year_min: Optional[int] = None
    year_max: Optional[int] = None
    top_k: int = Field(default=10, ge=1, le=50)
    model_name: Optional[str] = None
    reranker: str = "minilm"


def run_investigative_query(
    request: InvestigativeQueryRequest,
    user_id: int | str | None = None,
    backend: Optional[QdrantBackend] = None,
) -> dict:
    """Execute pre-filtered hybrid RRF + CrossEncoder reranked detective QnA."""
    archive_filters: dict = {}
    if request.source_corpus:
        archive_filters["source_corpus"] = request.source_corpus
    if request.agency:
        archive_filters["agency"] = request.agency
    if request.state:
        archive_filters["state"] = request.state.strip().upper()
    if request.year_min is not None:
        archive_filters["year_min"] = request.year_min
    if request.year_max is not None:
        archive_filters["year_max"] = request.year_max

    use_reranker = request.reranker.lower() != "none"
    cfg = ExperimentConfig(
        mode="production",
        model_name=request.model_name,
        retrieval_method="hybrid",
        reranker=use_reranker,
        reranker_model=request.reranker if use_reranker else "minilm",
        embedding_model="all-mpnet-base-v2",
        experiment_name="uap_investigative_archive",
    )

    active_backend = backend or QdrantBackend(index_config=UAP_ARCHIVE_INDEX_CONFIG)
    trace = run_pipeline(
        query=request.question,
        user_id=user_id,
        model_name=request.model_name,
        experiment_config=cfg,
        archive=request.archive,
        archive_filters=archive_filters or None,
        top_k=request.top_k,
        backend=active_backend,
    )

    chunks = (
        getattr(trace.retrieval_result, "retrieved_chunks", [])
        if trace.retrieval_result
        else []
    ) or []

    citations = []
    for item in chunks:
        c = getattr(item, "chunk", item)
        meta = getattr(c, "metadata", {}) or {}
        citations.append(
            {
                "document_id": getattr(c, "document_id", None),
                "source_corpus": meta.get("source_corpus"),
                "agency": meta.get("agency"),
                "filename": meta.get("filename") or getattr(c, "source", None),
                "page": meta.get("page") or getattr(c, "page_number", None),
                "state": meta.get("state"),
                "year": meta.get("year"),
                "score": getattr(item, "score", 0.0),
            }
        )

    return {
        "answer": getattr(trace, "final_response", "No response generated."),
        "citations": citations,
        "filters_applied": archive_filters,
        "trace_id": getattr(trace, "trace_id", None),
        "latency_ms": getattr(trace, "latency_ms", None),
    }


@router.post("/ask")
def ask_investigative_archive(
    request: InvestigativeQueryRequest,
    current_user=Depends(get_current_user),
):
    try:
        return run_investigative_query(request=request, user_id=current_user.id)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Investigative archive query failed: {str(exc)}",
        ) from exc

