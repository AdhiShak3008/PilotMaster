import queue
import threading
from typing import Any, Callable

import requests

from pilotcore.config import TRACEPILOT_URL

MAX_QUEUE_SIZE = 10_000
DEFAULT_TIMEOUT_SEC = 0.5

_TELEMETRY_QUEUE: queue.Queue = queue.Queue(maxsize=MAX_QUEUE_SIZE)
_WORKER_LOCK = threading.Lock()
_WORKER_THREAD: threading.Thread | None = None
_SESSION: requests.Session | None = None

_stats = {
    "queued": 0,
    "sent": 0,
    "dropped": 0,
    "failed": 0,
}


def _get_session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
    return _SESSION


def _worker_loop() -> None:
    while True:
        item = _TELEMETRY_QUEUE.get()
        try:
            kind = item[0]
            if kind == "http":
                _, url, payload, timeout = item
                try:
                    resp = _get_session().post(url, json=payload, timeout=timeout)
                    if resp.status_code < 400:
                        _stats["sent"] += 1
                    else:
                        _stats["failed"] += 1
                except Exception:
                    _stats["failed"] += 1
            elif kind == "fn":
                _, fn, args, kwargs = item
                try:
                    fn(*args, **kwargs)
                    _stats["sent"] += 1
                except Exception:
                    _stats["failed"] += 1
        finally:
            _TELEMETRY_QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER_THREAD
    if _WORKER_THREAD is not None and _WORKER_THREAD.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER_THREAD is None or not _WORKER_THREAD.is_alive():
            _WORKER_THREAD = threading.Thread(
                target=_worker_loop,
                name="pilotcore-telemetry",
                daemon=True,
            )
            _WORKER_THREAD.start()


def enqueue_http_post(
    url: str,
    json_payload: dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> bool:
    """Enqueue a fire-and-forget HTTP POST with drop-on-full backpressure."""
    _ensure_worker()
    try:
        _TELEMETRY_QUEUE.put_nowait(("http", url, json_payload, timeout))
        _stats["queued"] += 1
        return True
    except queue.Full:
        _stats["dropped"] += 1
        return False


def enqueue_task(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
    """Enqueue a non-blocking background telemetry callable with drop-on-full backpressure."""
    _ensure_worker()
    try:
        _TELEMETRY_QUEUE.put_nowait(("fn", fn, args, kwargs))
        _stats["queued"] += 1
        return True
    except queue.Full:
        _stats["dropped"] += 1
        return False


def emit_event(event_type: str, payload: dict) -> bool:
    """Non-blocking event emission to TracePilot."""
    return enqueue_http_post(
        f"{TRACEPILOT_URL}/tracepilot/events",
        {"event_type": event_type, "payload": payload},
        timeout=DEFAULT_TIMEOUT_SEC,
    )


def telemetry_stats() -> dict[str, int]:
    """Return current telemetry queue and delivery counters."""
    return {
        **_stats,
        "pending": _TELEMETRY_QUEUE.qsize(),
    }
