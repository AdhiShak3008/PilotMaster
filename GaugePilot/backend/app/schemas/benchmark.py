from pydantic import BaseModel


class BenchmarkRequest(BaseModel):
    questions: list[str]
    model: str | None = None
    retrieval_method: str
    reranker: str
    enhancements: list[str] = []
    document_ids: list[int] | None = None
    chunker: str | None = None
    embedding_model: str | None = None


class QuantizationBenchmarkRequest(BaseModel):
    preset: str = "cohere-wikipedia"
    max_vectors: int = 100_000
    dimension: int = 768
    shard_number: int = 4
    batch_size: int = 512
    sample_queries_count: int = 100
    drop_after_eval: bool = True

