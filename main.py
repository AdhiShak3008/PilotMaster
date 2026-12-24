import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from DocPilot.backend.app.main import app as docpilot_app
from TracePilot.backend.app.main import app as tracepilot_app
from GaugePilot.backend.app.main import app as gaugepilot_app
from DocPilot.backend.app.api.models import router as models_router


def _warmup_models_background() -> None:
    """Warm up default embedding model in a daemon thread after server bind."""
    try:
        from pilotcore.retrieval.embeddings import get_embedding_model

        get_embedding_model()
    except Exception as exc:
        print(f"[Warmup] Background embedding warmup skipped: {exc}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.getenv("WARMUP_EMBEDDINGS", "true").lower() in ("1", "true", "yes"):
        threading.Thread(target=_warmup_models_background, daemon=True).start()
    yield


app = FastAPI(title="PilotMaster", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(models_router, prefix="/models", tags=["models"])

app.mount("/docpilot", docpilot_app)
app.mount("/tracepilot", tracepilot_app)
app.mount("/gaugepilot", gaugepilot_app)


@app.get("/")
def root():
    return {
        "platform": "PilotMaster",
        "services": {
            "docpilot": "/docpilot",
            "tracepilot": "/tracepilot",
        },
    }


@app.get("/health")
def health():
    versions = {}
    for pkg in ("torch", "transformers", "huggingface_hub", "sentence_transformers", "pyarrow", "numpy"):
        try:
            mod = __import__(pkg)
            versions[pkg] = getattr(mod, "__version__", "unknown")
        except Exception as exc:
            versions[pkg] = f"err:{exc}"
    return {"status": "ok", "versions": versions}
