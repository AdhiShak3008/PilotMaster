from pydantic import BaseModel
from typing import Literal


class ChatRequest(BaseModel):

    question: str

    source: str | None = None

    session_id: int | None = None

    model_name: str | None = None

    retrieval_strategy: str | None = None

    enhancements: list[str] | None = None

    reranker: str | None = None

    mode: str = "production"
    document_ids: list[int] | None = None
    workspace_id: int | None = None
    chunker: str | None = None
    embedding_model: str | None = None
    synthesis_mode: bool = False
    archive: str | None = None
    archive_filters: dict | None = None