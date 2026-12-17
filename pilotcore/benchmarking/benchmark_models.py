from dataclasses import dataclass


@dataclass
class BenchmarkResult:
    config_name: str

    faithfulness: float = 0.0
    semantic_grounding: float = 0.0
    semantic_query_coverage: float = 0.0
    retrieval_quality_score: float = 0.0

    latency: float = 0.0

    grounded_rate: float = 0.0
    abstain_rate: float = 0.0

    # Scale & Quantization IR Metrics (Phase 2)
    recall_at_10: float = 0.0
    ndcg_at_10: float = 0.0
    ram_mb: float = 0.0
    disk_mb: float = 0.0
    quantization: str = "none"
    oversampling: float = 1.0
    rescore: bool = False
    cross_encoder_rerank: bool = False
