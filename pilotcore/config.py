import os
from dotenv import load_dotenv
from pathlib import Path

# Load from PilotMaster root .env
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

# =========================
# Core LLM Configuration
# =========================

GROQ_API_KEY = os.getenv("GROQ_API_KEY")

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_FAST_MODEL = os.getenv("GROQ_FAST_MODEL", "openai/gpt-oss-20b")


# =========================
# Database
# =========================

DATABASE_URL = os.getenv("DATABASE_URL")

# =========================
# Authentication
# =========================

SECRET_KEY = os.getenv("SECRET_KEY")

ALGORITHM = os.getenv("ALGORITHM", "HS256")

ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "480"))

# =========================
# Production Service URLs
# =========================

BASE_PROD_URL = "https://shak3008-pilotmaster-backend.hf.space"

TRACEPILOT_URL = os.getenv("TRACEPILOT_URL", BASE_PROD_URL)

DOCPILOT_URL = os.getenv("DOCPILOT_URL", BASE_PROD_URL)

# =========================
# Storage
# =========================

VECTOR_STORE_DIR = os.getenv("VECTOR_STORE_DIR", "vector_store")
VECTOR_BACKEND = os.getenv("VECTOR_BACKEND", "faiss").strip().lower()

# Qdrant Configuration
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
QDRANT_GRPC_PORT = int(os.getenv("QDRANT_GRPC_PORT", "6334"))
QDRANT_PREFER_GRPC = os.getenv("QDRANT_PREFER_GRPC", "true").lower() in ("1", "true", "yes")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY") or None
QDRANT_COLLECTION_PREFIX = os.getenv("QDRANT_COLLECTION_PREFIX", "pilotmaster")
QDRANT_SHARD_NUMBER = int(os.getenv("QDRANT_SHARD_NUMBER", "4"))
QDRANT_REPLICATION_FACTOR = int(os.getenv("QDRANT_REPLICATION_FACTOR", "1"))
QDRANT_MEMMAP_THRESHOLD_KB = int(os.getenv("QDRANT_MEMMAP_THRESHOLD_KB", "20000"))
QDRANT_QUANTIZATION = os.getenv("QDRANT_QUANTIZATION", "none").strip().lower()

# Distributed Ingestion Queue
REDIS_URL = os.getenv("REDIS_URL") or None

# =========================
# Execution Version Identity
# =========================

EVALUATOR_VERSION = "1.0"

PROMPT_VERSION = "1.0"

RETRIEVER_VERSION = "hybrid_rrf_v1"
