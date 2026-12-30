import os
import logging
import threading

# Prevent transformers from probing/importing TensorFlow/Keras on PyTorch-only hosts
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

logger = logging.getLogger(__name__)

EMBEDDING_MODELS = {
    "all-mpnet-base-v2": "sentence-transformers/all-mpnet-base-v2",
    "sentence-transformers/all-mpnet-base-v2": "sentence-transformers/all-mpnet-base-v2",
    "all-MiniLM-L6-v2": "sentence-transformers/all-MiniLM-L6-v2",
    "sentence-transformers/all-MiniLM-L6-v2": "sentence-transformers/all-MiniLM-L6-v2",
    "all-MiniLM-L12-v2": "sentence-transformers/all-MiniLM-L12-v2",
    "sentence-transformers/all-MiniLM-L12-v2": "sentence-transformers/all-MiniLM-L12-v2",
    "bge-large-en-v1.5": "BAAI/bge-large-en-v1.5",
    "BAAI/bge-large-en-v1.5": "BAAI/bge-large-en-v1.5",
    "gte-large": "thenlper/gte-large",
    "thenlper/gte-large": "thenlper/gte-large",
    "text-embedding-3-small": "sentence-transformers/all-MiniLM-L6-v2",
    "text-embedding-3-large": "sentence-transformers/all-mpnet-base-v2",
    "pilotembed-bq": "shak3008/PilotEmbed-BQ",
    "shak3008/pilotembed-bq": "shak3008/PilotEmbed-BQ",
}

DEFAULT_MODEL_KEY = "all-mpnet-base-v2"
DEFAULT_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "64"))
_loaded_models = {}
_loaded_tokenizers = {}
_MODEL_LOCK = threading.Lock()


def _resolve_device() -> str:
    explicit = os.getenv("EMBEDDING_DEVICE")
    if explicit:
        return explicit
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def resolve_model_name(model_key: str | None) -> str:
    if not model_key:
        return EMBEDDING_MODELS[DEFAULT_MODEL_KEY]
    return EMBEDDING_MODELS.get(model_key, EMBEDDING_MODELS.get(model_key.lower(), model_key))


def get_embedding_model(model_name: str | None = None):
    resolved = resolve_model_name(model_name)
    if resolved not in _loaded_models:
        with _MODEL_LOCK:
            if resolved not in _loaded_models:
                try:
                    import torch  # noqa: F401
                    from transformers import PreTrainedModel  # noqa: F401
                except Exception as exc:
                    import transformers
                    import huggingface_hub
                    detail = f"transformers={transformers.__version__}, hub={huggingface_hub.__version__}, torch={getattr(transformers.utils, 'is_torch_available', lambda: '?')()}"
                    try:
                        from transformers import modeling_utils  # noqa: F401
                    except Exception as inner:
                        raise ImportError(f"PreTrainedModel import failed ({detail}): {inner}") from exc
                    raise ImportError(f"PreTrainedModel missing ({detail}): {exc}") from exc

                from sentence_transformers import SentenceTransformer

                device = _resolve_device()
                logger.info("Loading embedding model: %s on %s", resolved, device)
                _loaded_models[resolved] = SentenceTransformer(resolved, device=device)
    return _loaded_models[resolved]


def get_embedding_tokenizer(model_name: str | None = None):
    resolved = resolve_model_name(model_name)
    if resolved not in _loaded_tokenizers:
        from transformers import AutoTokenizer

        try:
            _loaded_tokenizers[resolved] = AutoTokenizer.from_pretrained(resolved)
        except Exception:
            _loaded_tokenizers[resolved] = AutoTokenizer.from_pretrained(EMBEDDING_MODELS[DEFAULT_MODEL_KEY])
    return _loaded_tokenizers[resolved]


def get_embedding(text: str, model_name: str | None = None):
    model = get_embedding_model(model_name)
    return model.encode(
        text,
        normalize_embeddings=True,
    ).tolist()


def get_embeddings_batch(texts: list[str], model_name: str | None = None) -> list[list[float]]:
    if not texts:
        return []
    model = get_embedding_model(model_name)
    embeddings = model.encode(
        texts,
        normalize_embeddings=True,
        batch_size=DEFAULT_BATCH_SIZE,
        show_progress_bar=False,
    )
    return embeddings.tolist()

