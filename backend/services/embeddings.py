"""
Embedding generation service using Ollama nomic-embed-text
"""
import threading
import time
from typing import List

import httpx
from langchain_ollama import OllamaEmbeddings
from backend.config import settings
from backend.utils.logger import get_logger

logger = get_logger(__name__)


# Initialize Ollama embeddings on CPU (num_gpu=0) so the ~389 MB embedding
# model never competes for Vulkan/GPU VRAM with the 8B LLM or triggers OOM
# evictions and 30s LLM reloads between attachment upload/retrieval and chat.
embeddings_model = OllamaEmbeddings(
    model=settings.EMBEDDING_MODEL,
    base_url=settings.OLLAMA_BASE_URL,
    num_gpu=0,
    # Called from worker threads that can't be cancelled, so the client needs its own timeout.
    client_kwargs={"timeout": settings.EMBED_TIMEOUT_SECONDS},
)


class EmbeddingUnavailable(RuntimeError):
    """Raised instantly while the embedding service is in its fast-fail window."""


# ── Fast-fail window (P3.6.3) ────────────────────────────────────────────────
# With Ollama's embed endpoint down or cold, every request-time caller (RAG retrieval embeds the query
# twice, the semantic router, attachment search) used to burn the client's full 15 s timeout, serially, on
# EVERY request -- a deterministic workflow-history turn took 46 s. After a transport failure or timeout
# calls now fail immediately for EMBED_COOLDOWN_SECONDS (their existing lexical / abstain fallbacks run at
# once); the first call after the window is the only probe, the rest keep failing fast until it reports.
_gate_lock = threading.Lock()
_down_until = 0.0
_tripped = False
_TRANSPORT_ERRORS = (httpx.TransportError, TimeoutError, ConnectionError, OSError)


def _gate() -> None:
    global _down_until
    with _gate_lock:
        now = time.monotonic()
        if now < _down_until:
            raise EmbeddingUnavailable("embedding service unavailable (fast-fail window)")
        if _tripped:       # half-open: this caller probes, everyone else waits out the probe window
            _down_until = now + settings.EMBED_TIMEOUT_SECONDS + 1.0


def _record(exc: BaseException = None) -> None:
    global _down_until, _tripped
    with _gate_lock:
        if exc is None:
            if _tripped:
                logger.info("embedding_service_recovered")
            _tripped, _down_until = False, 0.0
        elif isinstance(exc, _TRANSPORT_ERRORS):
            if not _tripped:
                logger.warning("embedding_service_fast_fail_started", seconds=settings.EMBED_COOLDOWN_SECONDS)
            _tripped, _down_until = True, time.monotonic() + settings.EMBED_COOLDOWN_SECONDS


def reset_gate() -> None:
    _record(None)


def window_open() -> bool:
    """True while interactive callers are being failed fast (cheap, no network)."""
    with _gate_lock:
        return time.monotonic() < _down_until


# ── Batch policy (P3.6.4) ────────────────────────────────────────────────────
# Interactive callers (`generate_embedding`, `batch_embed`) FAIL FAST through the window above. Batch work --
# knowledge-base ingestion, attachment indexing -- has no user waiting and must not lose records to a
# transient outage, so it recovers instead: bounded exponential backoff, a permanent/transient split, and a
# bounded number of concurrent calls. It does not go through `_gate()` (it IS the scheduled probe), but it
# feeds the same `_record()` state, so a batch failure makes online callers fast-fail at once and a batch
# success closes the window for them. Its sleeping never holds the semaphore or any lock the online path uses.
class EmbeddingPermanentError(ValueError):
    """Bad input or an incompatible vector: retrying cannot help."""


class EmbeddingRetriesExhausted(RuntimeError):
    """The bounded retry policy gave up on a transient outage."""

    def __init__(self, attempts: int, last: BaseException):
        super().__init__(f"embedding service still unavailable after {attempts} attempt(s): {type(last).__name__}")
        self.attempts, self.last = attempts, last


_batch_sem = threading.BoundedSemaphore(max(1, settings.EMBED_BATCH_MAX_CONCURRENCY))
_stats_lock = threading.Lock()
_stats = {"batch_calls": 0, "batch_ok": 0, "transient_failures": 0, "permanent_failures": 0,
          "retries": 0, "exhausted": 0, "backoff_seconds": 0.0}


def stats() -> dict:
    """Counters for telemetry (no text, no vectors)."""
    with _stats_lock:
        return dict(_stats)


def reset_stats() -> None:
    with _stats_lock:
        for k in _stats:
            _stats[k] = 0.0 if k == "backoff_seconds" else 0


def _bump(key: str, n=1) -> None:
    with _stats_lock:
        _stats[key] += n


def is_transient(exc: BaseException) -> bool:
    """Worth retrying: the service was unreachable/slow or reported a server-side fault."""
    if isinstance(exc, EmbeddingPermanentError):
        return False
    if isinstance(exc, (EmbeddingUnavailable,) + _TRANSPORT_ERRORS):
        return True
    code = getattr(exc, "status_code", None)
    return isinstance(code, int) and (code >= 500 or code in (408, 429))


def backoff_delays(max_attempts: int = None, base: float = None, cap: float = None) -> List[float]:
    """Delays between attempts: base, 2*base, 4*base ... capped. `max_attempts` attempts => attempts-1 delays."""
    n = settings.EMBED_BATCH_MAX_ATTEMPTS if max_attempts is None else max_attempts
    b = settings.EMBED_BATCH_BASE_DELAY_SECONDS if base is None else base
    c = settings.EMBED_BATCH_MAX_DELAY_SECONDS if cap is None else cap
    return [min(c, b * (2 ** i)) for i in range(max(0, n - 1))]


def _validate(vectors, n: int) -> List[List[float]]:
    """A malformed answer is a permanent error: it must never be written as a vector."""
    if not isinstance(vectors, (list, tuple)) or len(vectors) != n:
        raise EmbeddingPermanentError(f"embedding count mismatch: expected {n}")
    for v in vectors:
        if not isinstance(v, (list, tuple)) or len(v) != settings.EMBED_DIMENSIONS:
            raise EmbeddingPermanentError(
                f"embedding dimension mismatch: expected {settings.EMBED_DIMENSIONS}, got "
                f"{len(v) if isinstance(v, (list, tuple)) else type(v).__name__}")
        if any(x != x or x in (float("inf"), float("-inf")) for x in v):
            raise EmbeddingPermanentError("embedding contains non-finite values")
    return [list(v) for v in vectors]


def embed_batch_once(texts: List[str]) -> List[List[float]]:
    """ONE batch attempt under the batch policy (no interactive gate, bounded concurrency, validated).

    Raises the underlying transport error (transient) or `EmbeddingPermanentError` / the service's 4xx error
    (permanent). Success closes the interactive window."""
    _bump("batch_calls")
    with _batch_sem:
        try:
            raw = embeddings_model.embed_documents(list(texts))
        except Exception as exc:
            _record(exc)
            _bump("transient_failures" if is_transient(exc) else "permanent_failures")
            raise
    try:
        vectors = _validate(raw, len(texts))
    except EmbeddingPermanentError:
        _bump("permanent_failures")
        raise
    _record()
    _bump("batch_ok")
    return vectors


def _after_failure(exc: Exception, i: int, attempts: int, delays: List[float]) -> float:
    """Decide what a failed attempt means: re-raise a permanent error, raise `EmbeddingRetriesExhausted` on the
    last attempt, otherwise count it and return how long to back off."""
    if not is_transient(exc):
        raise exc
    if i == attempts - 1:
        _bump("exhausted")
        logger.error("embedding_batch_retries_exhausted", attempts=attempts, error=type(exc).__name__)
        raise EmbeddingRetriesExhausted(attempts, exc) from exc
    _bump("retries")
    _bump("backoff_seconds", delays[i])
    logger.warning("embedding_batch_retry", attempt=i + 1, of=attempts, wait_seconds=delays[i],
                   error=type(exc).__name__)
    return delays[i]


def embed_batch(texts: List[str], *, max_attempts: int = None, sleep=time.sleep) -> List[List[float]]:
    """Embed with bounded exponential backoff. Transient errors are retried up to `max_attempts` times
    (default EMBED_BATCH_MAX_ATTEMPTS) and then raise `EmbeddingRetriesExhausted`; permanent errors raise at once."""
    delays = backoff_delays(max_attempts)
    attempts = len(delays) + 1
    for i in range(attempts):
        try:
            return embed_batch_once(texts)
        except Exception as exc:
            sleep(_after_failure(exc, i, attempts, delays))
    raise AssertionError("unreachable")


async def embed_batch_async(texts: List[str], *, max_attempts: int = None) -> List[List[float]]:
    """`embed_batch` for async callers: each attempt runs in a worker thread, the backoff is `asyncio.sleep`
    (cancellable, holds no thread, no lock and no semaphore)."""
    import asyncio
    delays = backoff_delays(max_attempts)
    attempts = len(delays) + 1
    for i in range(attempts):
        try:
            return await asyncio.to_thread(embed_batch_once, texts)
        except Exception as exc:
            await asyncio.sleep(_after_failure(exc, i, attempts, delays))
    raise AssertionError("unreachable")


def generate_embedding(text: str) -> List[float]:
    """
    Generate embedding for a single text string
    
    Args:
        text: Input text to embed
        
    Returns:
        List of float values representing the embedding vector
    """
    _gate()
    try:
        embedding = embeddings_model.embed_query(text)
        _record()
        logger.info(f"Generated embedding for text of length {len(text)}")
        return embedding
    except Exception as e:
        _record(e)
        logger.error(f"Error generating embedding: {e}")
        raise


def batch_embed(texts: List[str]) -> List[List[float]]:
    """
    Generate embeddings for multiple texts in batch
    
    Args:
        texts: List of text strings to embed
        
    Returns:
        List of embedding vectors
    """
    _gate()
    try:
        embeddings = embeddings_model.embed_documents(texts)
        _record()
        logger.info(f"Generated {len(embeddings)} embeddings in batch")
        return embeddings
    except Exception as e:
        _record(e)
        logger.error(f"Error in batch embedding: {e}")
        raise
