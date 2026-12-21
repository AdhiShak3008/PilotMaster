import os
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://localhost/tracepilot")

_pool: ConnectionPool | None = None


class _PooledConnection:
    """Proxy around a psycopg pooled connection whose .close() returns it to the pool."""

    def __init__(self, pool: ConnectionPool, conn):
        self._pool = pool
        self._conn = conn
        self._returned = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        if not self._returned:
            self._returned = True
            self._pool.putconn(self._conn)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self.close()


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            conninfo=DATABASE_URL,
            min_size=2,
            max_size=20,
            kwargs={"row_factory": dict_row},
            open=True,
        )
    return _pool


def get_connection():
    pool = get_pool()
    return _PooledConnection(pool, pool.getconn())


def init_db():

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS traces (
        trace_id TEXT PRIMARY KEY,
        query TEXT,
        rewritten_query TEXT,
        retrieved_chunks TEXT,
        prompt TEXT,
        response TEXT,
        latency REAL,
        timestamp TEXT,
        model_name TEXT,
        retrieval_score_avg REAL,
        response_length INTEGER,
        chunk_count INTEGER,
        parent_trace_id TEXT,
        retrieval_quality TEXT,
        grounded BOOLEAN,
        top_retrieval_score REAL,
        spans TEXT,
        failure_types TEXT,
        prompt_mode TEXT DEFAULT 'strict',
        evaluation TEXT,
        user_id TEXT,
        source TEXT,
        evaluator_version TEXT DEFAULT '1.0',
        prompt_version TEXT DEFAULT '1.0',
        retriever_version TEXT DEFAULT 'hybrid_v1'
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS ingestion_traces (
        id SERIAL PRIMARY KEY,
        document_id TEXT,
        user_id TEXT,
        filename TEXT,
        chunk_count INTEGER,
        char_count INTEGER,
        latency_ms REAL,
        status TEXT,
        timestamp TEXT
    )
    """)

    conn.commit()
    conn.close()
