from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from DocPilot.backend.app.main import app as docpilot_app
from TracePilot.backend.app.main import app as tracepilot_app
from GaugePilot.backend.app.main import app as gaugepilot_app
from DocPilot.backend.app.api.models import router as models_router

app = FastAPI(title="PilotMaster")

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
    return {"status": "ok"}
