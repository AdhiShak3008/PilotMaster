import math
import os

os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
os.environ.setdefault("USE_TF", "0")

# Lightweight cross-encoder reranker
# -----------------------------------
# This model evaluates:
#   (query, chunk_text)
#
# jointly and predicts how relevant
# the chunk is for answering the query.
#
# Unlike embeddings:
# - query + chunk are processed together
# - much stronger ranking quality
# - slower than vector similarity
#
# This reranker operates AFTER:
# - FAISS retrieval
# - BM25 retrieval
# - RRF fusion
#
# Final score semantics:
# higher = better relevance


RERANKER_MODELS = {
    "pilotgate": "shak3008/PilotGate-NLI",
    "minilm": "cross-encoder/ms-marco-MiniLM-L-6-v2",
    "tinybert": "cross-encoder/ms-marco-TinyBERT-L-2-v2",
    "bge-large": "BAAI/bge-reranker-large",
    "bge-m3": "BAAI/bge-reranker-v2-m3",
}


class _PilotGateReranker:
    """Wrapper for 3-class NLI + Ranking ModernBERT checkpoint (shak3008/PilotGate-NLI)."""

    def __init__(self, model_name: str = "shak3008/PilotGate-NLI"):
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.tokenizer = AutoTokenizer.from_pretrained(model_name)
        self.model = AutoModelForSequenceClassification.from_pretrained(model_name).to(self.device)
        self.model.eval()

    def predict(self, pairs: list[tuple[str, str]]) -> list[float]:
        import torch

        if not pairs:
            return []
        queries = [p[0] for p in pairs]
        docs = [p[1] for p in pairs]
        with torch.no_grad():
            enc = self.tokenizer(
                queries,
                docs,
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            ).to(self.device)
            logits = self.model(**enc).logits
            scores = (logits[:, 2] - logits[:, 0]).cpu().tolist()
        return [float(s) for s in scores]

    def predict_nli(self, pairs: list[tuple[str, str]]) -> list[dict]:
        import torch

        if not pairs:
            return []
        premises = [p[0] for p in pairs]
        hypotheses = [p[1] for p in pairs]
        with torch.no_grad():
            enc = self.tokenizer(
                premises,
                hypotheses,
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            ).to(self.device)
            probs = self.model(**enc).logits.softmax(dim=-1).cpu().tolist()
        labels = ("contradicted", "unsupported", "entailed")
        out = []
        for p in probs:
            best_idx = max(range(3), key=lambda i: p[i])
            out.append(
                {
                    "label": labels[best_idx],
                    "contradicted": float(p[0]),
                    "unsupported": float(p[1]),
                    "entailed": float(p[2]),
                }
            )
        return out

_loaded_rerankers = {}


def softmax(scores, temperature=1.0):
    exp_scores = [math.exp(s / temperature) for s in scores]
    total = sum(exp_scores)
    return [s / total for s in exp_scores]


def rerank_chunks(
    query,
    candidate_chunks,
    top_k=7,
    model_key="minilm",
):

    if not candidate_chunks:
        return []

    pairs = []

    for chunk in candidate_chunks:
        pairs.append((query, chunk.chunk.text))

    reranker = get_reranker(model_key)

    scores = reranker.predict(pairs)

    confidences = softmax(scores)

    reranked = []

    for rank, (chunk, score, confidence) in enumerate(
        zip(candidate_chunks, scores, confidences), start=1
    ):

        chunk.score = float(score)
        chunk.reranker_score = float(score)
        chunk.reranker_confidence = float(confidence)
        chunk.reranker_rank = rank

        reranked.append(chunk)

    # final sort by reranker logits (higher = better)
    reranked.sort(key=lambda chunk: chunk.score, reverse=True)

    # compute reranker margin (top - second) on raw logits for certainty
    raw_scores = [
        getattr(c, "reranker_score", None)
        for c in reranked
        if getattr(c, "reranker_score", None) is not None
    ]
    if len(raw_scores) >= 2:
        sorted_raw = sorted(raw_scores, reverse=True)
        margin = float(sorted_raw[0] - sorted_raw[1])
    else:
        margin = 0.0

    for final_rank, chunk in enumerate(reranked, start=1):

        chunk.final_rank = final_rank
        # attach margin so downstream can inspect retrieval certainty
        chunk.reranker_margin = margin

    return reranked[:top_k]


def get_reranker(model_key: str):

    model_name = RERANKER_MODELS.get(
        model_key,
        RERANKER_MODELS["minilm"],
    )

    if model_key not in _loaded_rerankers:
        if model_key == "pilotgate":
            print(f"Loading PilotGate-NLI reranker: {model_name}")
            _loaded_rerankers[model_key] = _PilotGateReranker(model_name)
        else:
            from sentence_transformers import CrossEncoder

            print(f"Loading reranker: {model_name}")
            _loaded_rerankers[model_key] = CrossEncoder(model_name)

    return _loaded_rerankers[model_key]
