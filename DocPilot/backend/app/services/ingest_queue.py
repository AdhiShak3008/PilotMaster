import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from typing import Any, Optional

from DocPilot.backend.app.db.database import SessionLocal
from DocPilot.backend.app.models.document import Document
from DocPilot.backend.app.services.ingestion import process_document
from pilotcore.config import REDIS_URL, VECTOR_BACKEND

INGEST_QUEUE_KEY = "pilotmaster:ingest_jobs"
_LOCAL_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="docpilot-ingest")
_redis_client = None


def _get_redis_client(redis_url: str):
    global _redis_client
    if _redis_client is None:
        import redis

        _redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    return _redis_client


def execute_ingest_job(
    file_path: str,
    user_id: int,
    document_id: int,
    mime_type: Optional[str] = None,
    chunker: Optional[str] = None,
    embedding_model: Optional[str] = None,
) -> int:
    """Idempotent document ingestion job (deterministic uuid5 chunk IDs prevent duplicates)."""
    db = SessionLocal()
    try:
        chunks = process_document(
            file_path,
            user_id,
            document_id,
            mime_type=mime_type,
            chunking_strategy=chunker,
            embedding_model=embedding_model,
        )
        doc = db.query(Document).filter(Document.id == document_id).first()
        if doc and chunks:
            if (VECTOR_BACKEND or "faiss").strip().lower() != "qdrant":
                doc.chunks_json = json.dumps(chunks)
            else:
                doc.chunks_json = None
            doc.chunk_count = len(chunks)
            doc.status = "processed"
            db.commit()
        return len(chunks or [])
    except Exception as exc:
        print(f"[IngestWorker] Failed for document {document_id}: {exc}")
        raise
    finally:
        db.close()


async def process_ingest_job(
    ctx: dict[str, Any],
    file_path: str,
    user_id: int,
    document_id: int,
    mime_type: Optional[str] = None,
    chunker: Optional[str] = None,
    embedding_model: Optional[str] = None,
) -> int:
    """ARQ-compatible async entrypoint wrapping execute_ingest_job."""
    return await asyncio.to_thread(
        execute_ingest_job,
        file_path,
        user_id,
        document_id,
        mime_type,
        chunker,
        embedding_model,
    )


def enqueue_ingest_job(
    file_path: str,
    user_id: int,
    document_id: int,
    mime_type: Optional[str] = None,
    chunker: Optional[str] = None,
    embedding_model: Optional[str] = None,
    redis_url: Optional[str] = None,
) -> str:
    """
    Enqueue a document ingestion job onto durable Redis (ARQ/list) when REDIS_URL is set,
    or fall back to the local single-worker ThreadPoolExecutor.
    """
    target_redis = redis_url if redis_url is not None else REDIS_URL
    if target_redis:
        job_payload = {
            "file_path": file_path,
            "user_id": user_id,
            "document_id": document_id,
            "mime_type": mime_type,
            "chunker": chunker,
            "embedding_model": embedding_model,
        }
        try:
            from arq.connections import RedisSettings, create_pool

            async def _push():
                pool = await create_pool(RedisSettings.from_dsn(target_redis))
                try:
                    await pool.enqueue_job("process_ingest_job", **job_payload)
                finally:
                    await pool.aclose()

            asyncio.run(_push())
            return "redis_arq"
        except ImportError:
            client = _get_redis_client(target_redis)
            client.lpush(INGEST_QUEUE_KEY, json.dumps(job_payload))
            return "redis_queue"

    _LOCAL_EXECUTOR.submit(
        execute_ingest_job,
        file_path,
        user_id,
        document_id,
        mime_type,
        chunker,
        embedding_model,
    )
    return "local_threadpool"


def run_worker_forever(redis_url: Optional[str] = None) -> None:
    """Run durable ingestion worker (uses ARQ if installed, else reliable Redis BLPOP loop)."""
    target_redis = redis_url or REDIS_URL
    if not target_redis:
        raise RuntimeError("REDIS_URL must be set to run the distributed ingestion worker.")

    try:
        from arq.connections import RedisSettings
        from arq.worker import Worker

        worker = Worker(
            functions=[process_ingest_job],
            redis_settings=RedisSettings.from_dsn(target_redis),
        )
        worker.run()
    except ImportError:
        client = _get_redis_client(target_redis)
        print(f"[IngestWorker] Listening on Redis queue '{INGEST_QUEUE_KEY}'...")
        while True:
            item = client.brpop(INGEST_QUEUE_KEY, timeout=5)
            if not item:
                continue
            _, raw = item
            try:
                job = json.loads(raw)
                execute_ingest_job(**job)
            except Exception as exc:
                print(f"[IngestWorker] Job error: {exc}")
                time.sleep(0.5)


if __name__ == "__main__":
    run_worker_forever()

