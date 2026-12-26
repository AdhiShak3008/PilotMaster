import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from pilotcore.config import GROQ_FAST_MODEL, GROQ_MODEL
from pilotcore.generation.generator import client as groq_client
from pilotcore.models.registry import SUPPORTED_MODELS
from pilotcore.retrieval.runtime import retrieve
from pilotcore.tracing.trace_context import generate_trace_id
from pilotcore.tracing.trace_manager import create_trace


def chunk_batches_by_budget(chunks: list, max_chars_per_batch: int = 4500) -> list[list]:
    """Group retrieved chunks into token-safe batches under `max_chars_per_batch`."""
    batches: list[list] = []
    current: list = []
    current_chars = 0

    for item in chunks:
        chunk_obj = getattr(item, "chunk", item)
        text = getattr(chunk_obj, "text", "") or ""
        text_len = len(text)

        if current and current_chars + text_len > max_chars_per_batch:
            batches.append(current)
            current = []
            current_chars = 0

        current.append(item)
        current_chars += text_len

    if current:
        batches.append(current)
    return batches


def _default_llm_call(system_prompt: str, user_prompt: str, model_id: str) -> str:
    models_to_try = [model_id]
    if GROQ_MODEL not in models_to_try:
        models_to_try.append(GROQ_MODEL)

    for m_id in models_to_try:
        try:
            completion = groq_client.chat.completions.create(
                model=m_id,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=4096,
            )
            content = (completion.choices[0].message.content or "").strip()
            if content:
                return content
        except Exception as exc:
            print(f"[CorpusSynthesis] LLM call failed on {m_id}: {exc}")
    return ""


def _format_batch_context(batch: list) -> str:
    lines = []
    for item in batch:
        chunk_obj = getattr(item, "chunk", item)
        meta = getattr(chunk_obj, "metadata", {}) or {}
        src = (
            getattr(chunk_obj, "source", None)
            or meta.get("document_name")
            or meta.get("source_file")
            or "Document"
        )
        page = getattr(chunk_obj, "page_number", None) or meta.get("page") or 1
        text = (getattr(chunk_obj, "text", "") or "").strip()
        lines.append(f"[{src} (p.{page})]\n{text}")
    return "\n\n---\n\n".join(lines)


def run_corpus_synthesis(
    query: str,
    user_id=None,
    source: Optional[str] = None,
    document_ids: Optional[list] = None,
    model_name: Optional[str] = None,
    experiment_config=None,
    top_k: int = 40,
    max_chars_per_batch: int = 4500,
    llm_fn: Optional[Callable[[str, str, str], str]] = None,
    retrieve_fn: Optional[Callable] = None,
    archive: Optional[str] = None,
    archive_filters: Optional[dict] = None,
    chat_history: Optional[list] = None,
) -> dict:
    """
    Map-Reduce Corpus Synthesis:
    1. Retrieves up to `top_k` diverse chunks across the corpus.
    2. Maps each token-budgeted batch to extracted facts/numbers + citations.
    3. Reduces all batch extractions into a single structured final answer.
    """
    t0 = time.perf_counter()
    trace_id = generate_trace_id()
    trace = create_trace(trace_id=trace_id, user_query=query)

    strategy = getattr(experiment_config, "retrieval_method", "vector") or "vector"
    ret_fn = retrieve_fn or retrieve

    retrieval_query = query
    if chat_history:
        q_lower = query.lower()
        is_followup = any(
            kw in q_lower
            for kw in ("same question", "above", "previous", "that", "those", "it ", "them", "rephrase", "paragraph")
        )
        if is_followup:
            prior_users = [m.get("content", "") for m in chat_history if m.get("role") == "user" and m.get("content")]
            if prior_users:
                retrieval_query = f"{prior_users[-1]} ({query})"

    from pilotcore.retrieval.backends import QdrantBackend, get_vector_backend
    from pilotcore.retrieval.backends.qdrant_backend import UAP_ARCHIVE_COLLECTION

    acl_groups_filter = (archive_filters or {}).get("acl_groups")
    effective_user_id = user_id
    if archive == "uap":
        effective_user_id = None
    elif archive_filters and archive_filters.get("workspace_id"):
        active_backend = get_vector_backend()
        if isinstance(active_backend, QdrantBackend):
            effective_user_id = None
        else:
            from pilotcore.retrieval.backends.faiss_backend import load_user_documents

            ws_key = f"ws_{archive_filters['workspace_id']}"
            effective_user_id = ws_key if load_user_documents(ws_key) else user_id
    ret_kwargs = dict(
        strategy=strategy,
        query=retrieval_query,
        user_id=effective_user_id,
        source=source,
        document_ids=document_ids,
        trace_id=trace_id,
        trace=trace,
        top_k=top_k,
        experiment_config=experiment_config,
    )
    if retrieve_fn is None:
        ret_kwargs.update(
            acl_groups=acl_groups_filter,
            collection_name=UAP_ARCHIVE_COLLECTION if archive == "uap" else None,
            extra_filters=archive_filters,
        )
    retrieval_result = ret_fn(**ret_kwargs)

    chunks = getattr(retrieval_result, "retrieved_chunks", []) or []
    if not chunks:
        return {
            "answer": "No relevant context found across the selected corpus.",
            "sources": [],
            "trace_id": trace_id,
            "batches_processed": 0,
            "chunks_analyzed": 0,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    batches = chunk_batches_by_budget(chunks, max_chars_per_batch=max_chars_per_batch)
    call_llm = llm_fn or _default_llm_call

    reduce_model = model_name if model_name in SUPPORTED_MODELS else GROQ_MODEL
    map_model = reduce_model

    map_system = (
        "You are a precise analytical extractor. Extract all facts, figures, dates, "
        "and claims relevant to the user's request from the provided excerpts. "
        "Always preserve exact numbers and cite [source (p.X)]. Do not invent data."
    )

    def _map_one(idx_and_batch: tuple[int, list]) -> str:
        idx, batch = idx_and_batch
        ctx = _format_batch_context(batch)
        user_msg = (
            f"User Request: {query}\n\n"
            f"Excerpts (Batch {idx + 1}/{len(batches)}):\n{ctx}\n\n"
            "Extract all relevant facts, numbers, and citations:"
        )
        try:
            note = (call_llm(map_system, user_msg, map_model) or "").strip()
            if note:
                return note
        except Exception as exc:
            print(f"[CorpusSynthesis] Map batch {idx + 1} fallback to raw excerpt: {exc}")
        return ctx[:1500]

    # Bounded parallelism to stay under Groq RPM/TPM limits
    with ThreadPoolExecutor(max_workers=min(3, len(batches))) as pool:
        map_notes = list(pool.map(_map_one, enumerate(batches)))

    reduce_system = (
        "You are an executive synthesis assistant. Combine the batch extractions below "
        "into a clear, structured, citation-backed final answer. If aggregating numbers, "
        "show the breakdown clearly. Only state facts present in the extractions."
    )
    combined_notes = "\n\n".join(
        f"### Batch {i + 1} Notes\n{note}" for i, note in enumerate(map_notes) if note.strip()
    )
    reduce_user = (
        f"User Request: {query}\n"
        + (f"Original Topic Context: {retrieval_query}\n" if retrieval_query != query else "")
        + f"\nExtracted Notes Across {len(chunks)} Chunks ({len(batches)} Batches):\n"
        f"{combined_notes}\n\n"
        "Synthesize the final structured answer (complete all sentences and sections cleanly):"
    )
    final_answer = call_llm(reduce_system, reduce_user, reduce_model) or combined_notes[:2000]
    latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    if retrieve_fn is None and (experiment_config is None or getattr(experiment_config, "emit_trace", True)):
        try:
            from pilotcore.evaluation.evaluator import run_evaluation
            from pilotcore.runtime.pipeline import _emit_trace

            trace.retrieval_result = retrieval_result
            trace.final_response = final_answer
            scores = [getattr(c, "score", 0.0) for c in chunks]
            evaluation = run_evaluation(
                query=query,
                response=final_answer,
                chunks=chunks,
                scores=scores,
            )
            _emit_trace(
                trace=trace,
                latency_ms=latency_ms,
                evaluation=evaluation,
                user_id=user_id,
                source=source,
                model_name=reduce_model,
                experiment_config=experiment_config,
            )
        except Exception as exc:
            print(f"[CorpusSynthesis] Trace emission skipped: {exc}")

    sources = []
    seen = set()
    for item in chunks:
        chunk_obj = getattr(item, "chunk", item)
        meta = getattr(chunk_obj, "metadata", {}) or {}
        src = (
            getattr(chunk_obj, "source", None)
            or meta.get("document_name")
            or meta.get("source_file")
            or "Document"
        )
        page = getattr(chunk_obj, "page_number", None) or meta.get("page")
        key = (src, page)
        if key not in seen:
            seen.add(key)
            sources.append({"source": src, "page": page})

    return {
        "answer": final_answer,
        "sources": sources,
        "trace_id": trace_id,
        "batches_processed": len(batches),
        "chunks_analyzed": len(chunks),
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }

