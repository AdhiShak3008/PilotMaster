import json

from TracePilot.backend.app.db.database import get_connection
from TracePilot.backend.app.models.trace import Trace, RetrievedChunk


def save_trace(trace: Trace):

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
    INSERT INTO traces (
        trace_id, query,rewritten_query, retrieved_chunks, prompt, response, latency,
        timestamp, model_name, retrieval_score_avg, response_length,
        chunk_count, parent_trace_id, retrieval_quality, grounded,
        top_retrieval_score, spans, failure_types, prompt_mode, evaluation,
        user_id, source, evaluator_version, prompt_version, retriever_version, mode, pipeline_config
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """,
        (
            trace.trace_id,
            trace.query,
            trace.rewritten_query,
            json.dumps([chunk.dict() for chunk in trace.retrieved_chunks]),
            trace.prompt,
            trace.response,
            trace.latency,
            str(trace.timestamp),
            trace.model_name,
            trace.retrieval_score_avg,
            trace.response_length,
            trace.chunk_count,
            trace.parent_trace_id,
            trace.retrieval_quality,
            trace.grounded,
            trace.top_retrieval_score,
            json.dumps(trace.spans),
            json.dumps(trace.failure_types),
            trace.prompt_mode,
            json.dumps(trace.evaluation),
            trace.user_id,
            trace.source,
            trace.evaluator_version,
            trace.prompt_version,
            trace.retriever_version,
            trace.mode,
            json.dumps({
                **(trace.pipeline_config or {}),
                "transformation_state": trace.transformation_state or (trace.pipeline_config or {}).get("transformation_state"),
                "generated_queries": trace.generated_queries or (trace.pipeline_config or {}).get("generated_queries", []),
            }),
        ),
    )

    conn.commit()
    conn.close()


def _row_to_trace(row) -> Trace:
    p_config = json.loads(row["pipeline_config"] or "{}")
    return Trace(
        trace_id=row["trace_id"],
        query=row["query"],
        rewritten_query=row["rewritten_query"],
        generated_queries=p_config.get("generated_queries", []),
        transformation_state=p_config.get("transformation_state"),
        retrieved_chunks=[
            RetrievedChunk(**chunk) for chunk in json.loads(row["retrieved_chunks"])
        ],
        prompt=row["prompt"],
        response=row["response"],
        latency=row["latency"],
        timestamp=row["timestamp"],
        model_name=row["model_name"],
        retrieval_score_avg=row["retrieval_score_avg"],
        response_length=row["response_length"],
        chunk_count=row["chunk_count"],
        parent_trace_id=row["parent_trace_id"],
        retrieval_quality=row["retrieval_quality"],
        grounded=row["grounded"],
        top_retrieval_score=row["top_retrieval_score"],
        spans=json.loads(row["spans"] or "[]"),
        failure_types=json.loads(row["failure_types"] or "[]"),
        prompt_mode=row["prompt_mode"] or "strict",
        evaluation=json.loads(row["evaluation"] or "{}"),
        user_id=row["user_id"],
        source=row["source"],
        evaluator_version=row["evaluator_version"] or "1.0",
        prompt_version=row["prompt_version"] or "1.0",
        retriever_version=row["retriever_version"] or "vector_v1",
        mode=row["mode"] or "production",
        pipeline_config=p_config,
    )



def get_traces(
    retrieval_quality=None,
    mode=None,
):

    conn = get_connection()
    cursor = conn.cursor()

    if retrieval_quality and mode and mode != "all":
        if mode == "production":
            cursor.execute(
                """
                SELECT *
                FROM traces
                WHERE retrieval_quality = %s
                AND (mode = %s OR mode IS NULL OR mode = '')
                ORDER BY timestamp DESC
                """,
                (
                    retrieval_quality,
                    mode,
                ),
            )
        else:
            cursor.execute(
                """
                SELECT *
                FROM traces
                WHERE retrieval_quality = %s
                AND mode = %s
                ORDER BY timestamp DESC
                """,
                (
                    retrieval_quality,
                    mode,
                ),
            )

    elif mode and mode != "all":
        if mode == "production":
            cursor.execute(
                """
                SELECT *
                FROM traces
                WHERE mode = %s OR mode IS NULL OR mode = ''
                ORDER BY timestamp DESC
                """,
                (mode,),
            )
        else:
            cursor.execute(
                """
                SELECT *
                FROM traces
                WHERE mode = %s
                ORDER BY timestamp DESC
                """,
                (mode,),
            )

    elif retrieval_quality:

        cursor.execute(
            """
            SELECT *
            FROM traces
            WHERE retrieval_quality = %s
            ORDER BY timestamp DESC
            """,
            (retrieval_quality,),
        )

    else:

        cursor.execute("SELECT * FROM traces ORDER BY timestamp DESC")

    rows = cursor.fetchall()
    conn.close()

    return [_row_to_trace(row) for row in rows]


def get_trace_by_id(trace_id: str):

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM traces WHERE trace_id = %s", (trace_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return {"error": "Trace not found"}

    return _row_to_trace(row)


def delete_all_traces(mode: str):

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        DELETE FROM traces
        WHERE mode = %s
        """,
        (mode,),
    )

    conn.commit()
    conn.close()


def get_trace(trace_id: str) -> dict | None:

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM traces WHERE trace_id = %s", (trace_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    return {
        "trace_id": row["trace_id"],
        "query": row["query"],
        "rewritten_query": row["rewritten_query"],
        "retrieved_chunks": json.loads(row["retrieved_chunks"]),
        "prompt": row["prompt"],
        "response": row["response"],
        "latency": row["latency"],
        "timestamp": row["timestamp"],
        "model_name": row["model_name"],
        "retrieval_score_avg": row["retrieval_score_avg"],
        "response_length": row["response_length"],
        "chunk_count": row["chunk_count"],
        "parent_trace_id": row["parent_trace_id"],
        "retrieval_quality": row["retrieval_quality"],
        "grounded": row["grounded"],
        "top_retrieval_score": row["top_retrieval_score"],
        "spans": json.loads(row["spans"] or "[]"),
        "failure_types": json.loads(row["failure_types"] or "[]"),
        "user_id": row["user_id"],
        "source": row["source"],
        "evaluator_version": row["evaluator_version"] or "1.0",
        "prompt_version": row["prompt_version"] or "1.0",
        "retriever_version": row["retriever_version"] or "vector_v1",
        "mode": row["mode"] or "production",
        "pipeline_config": json.loads(row["pipeline_config"] or "{}"),
    }


def compute_latency_percentiles(latencies: list[float]) -> dict:
    """Compute min, P50, P95, P99, max, and mean (in ms) from a list of latencies."""
    clean = sorted(float(x) for x in latencies if x is not None)
    n = len(clean)
    if n == 0:
        return {
            "count": 0,
            "min_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
            "mean_ms": 0.0,
        }

    def _pct(p: float) -> float:
        if n == 1:
            return clean[0]
        k = (n - 1) * (p / 100.0)
        f = int(k)
        c = min(f + 1, n - 1)
        return clean[f] + (clean[c] - clean[f]) * (k - f)

    return {
        "count": n,
        "min_ms": round(clean[0], 3),
        "p50_ms": round(_pct(50.0), 3),
        "p95_ms": round(_pct(95.0), 3),
        "p99_ms": round(_pct(99.0), 3),
        "max_ms": round(clean[-1], 3),
        "mean_ms": round(sum(clean) / n, 3),
    }


def get_latency_analytics(
    mode: str | None = None,
    source: str | None = None,
) -> dict:
    """Query trace latencies from PostgreSQL and return P50/P95/P99 tail-latency stats."""
    conn = get_connection()
    cursor = conn.cursor()

    clauses = ["latency IS NOT NULL"]
    params: list = []
    if mode and mode != "all":
        clauses.append("mode = %s")
        params.append(mode)
    if source:
        clauses.append("source = %s")
        params.append(source)

    where_sql = " AND ".join(clauses)
    cursor.execute(f"SELECT latency FROM traces WHERE {where_sql}", tuple(params))
    rows = cursor.fetchall()
    conn.close()

    latencies = [float(r["latency"]) for r in rows if r["latency"] is not None]
    stats = compute_latency_percentiles(latencies)
    stats["mode"] = mode or "all"
    stats["source"] = source
    return stats
