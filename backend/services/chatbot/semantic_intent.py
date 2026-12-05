"""Semantic detection of conversational messages (greeting / farewell / thanks /
small talk) by embedding similarity, for phrasings the keyword rules never saw.

It only ever answers "is this a conversational message, and which kind". It does
not route SIS questions: those stay with the deterministic parser, which asks this
module only about short messages that carry no SIS vocabulary and no digits. Any
failure (embedding model down, no prototypes) returns None and the caller carries
on with the ordinary pipeline.
"""
import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

import numpy as np

from backend.config import settings
from backend.utils.logger import get_logger

logger = get_logger(__name__)

# nomic-embed-text is trained with task prefixes; "classification:" clusters short
# utterances by what they are rather than by their topic words.
_PREFIX = "classification: "

_PROTOTYPES: Dict[str, List[str]] = {
    "greeting": [
        "hello", "hi", "hey there", "hi there", "hey buddy", "good morning",
        "good afternoon", "good evening", "greetings", "hello assistant",
        "vanakkam", "vanakkam sir", "வணக்கம்", "காலை வணக்கம்", "மாலை வணக்கம்",
        "hi da", "hello sir", "namaste", "yo", "hey what's up",
    ],
    "smalltalk": [
        "how are you", "how are you doing today", "how's it going",
        "what's up", "who are you", "are you there", "nalla irukeengala",
        "eppadi irukeenga", "எப்படி இருக்கிறீர்கள்", "நீங்கள் யார்",
        "are you a robot", "can you hear me",
    ],
    "thanks": [
        "thanks", "thank you", "thank you so much", "thanks a lot",
        "many thanks", "appreciate it", "nandri", "romba nandri", "நன்றி",
        "that helps, thanks", "great, thank you", "perfect thanks",
    ],
    "farewell": [
        "bye", "goodbye", "see you later", "see you tomorrow", "good night",
        "take care", "talk to you later", "poitu varen", "போய் வருகிறேன்",
        "i am leaving now", "that is all for now", "signing off",
    ],
}

# What a short SIS message looks like -- so a terse work request is not mistaken
# for chit-chat merely because it is short.
_NEGATIVE: List[str] = [
    "show my pending applications", "how many applications do I have",
    "status of my application", "what is ISD", "field visit schedule",
    "which application is oldest", "who is the applicant", "show overdue files",
    "list my wards", "what is the fee", "what is the survey number",
    "pending list kaattu", "enna status", "எனது விண்ணப்பங்கள்",
    "is there litigation", "show details", "how many field visits",
    "what does this mean", "explain the workflow", "clear my queue",
    "how long does it take", "is it approved", "when will it be done",
    "who approved it", "what is the deadline",
    "after that", "before that", "then what", "and after that", "what next",
    "go on", "continue", "the next one", "and before that", "only those",
    "sort them", "newest first", "date column", "remove that column",
]

_THRESHOLD = 0.75   # minimum cosine to the best conversational prototype
_MARGIN = 0.08      # must beat the best SIS anchor by this much
_MAX_WORDS = 9

_matrix: Optional[np.ndarray] = None
_labels: List[str] = []

# ── Resilience state (P3.6.3) ────────────────────────────────────────────────
# The router is OPTIONAL. Everything below exists so that a cold, slow or dead
# embedding service costs a request at most `SEMANTIC_INIT_WAIT_SECONDS`, after
# which the router abstains and the deterministic pipeline answers.
#   * one shared build task (never one per request, never rebuilt once ready);
#   * a small DEDICATED thread pool, so router work cannot drain the default
#     executor that attachment extraction and the rest of the app share;
#   * a cooldown after a failed build / repeated score failures, so a dead
#     Ollama is not hit by every incoming message.
# A request timeout cannot kill a worker thread; each thread is bounded by the
# embedding client's own HTTP timeout (EMBED_TIMEOUT_SECONDS), and the pool by
# SEMANTIC_MAX_WORKERS.
_EXEC = ThreadPoolExecutor(max_workers=max(1, settings.SEMANTIC_MAX_WORKERS), thread_name_prefix="semantic-router")
_init_task: Optional["asyncio.Task"] = None
_init_loop: Optional[asyncio.AbstractEventLoop] = None
_cooldown_until = 0.0        # time.monotonic() deadline; 0 = not cooling down
_score_failures = 0          # consecutive score failures
_had_failure = False         # a failure has happened since the last success (drives the recovery count)
_SCORE_FAILURES_BEFORE_COOLDOWN = 3
_STAT_KEYS = ("cache_hit", "cache_miss", "init_ok", "init_timeout", "init_error", "init_cancelled",
              "concurrent_init_attempts", "score_ok", "score_timeout", "score_error", "abstain",
              "cooldown_skips", "recovered", "cancelled")
_stats: Dict[str, float] = {k: 0 for k in _STAT_KEYS}
_stats["last_init_ms"] = None
_stats["last_score_ms"] = None


def reset_state() -> None:
    """Back to a cold, healthy router (tests and a manual operator reset)."""
    global _matrix, _labels, _init_task, _init_loop, _cooldown_until, _score_failures, _had_failure
    _matrix, _labels = None, []
    _init_task = _init_loop = None
    _cooldown_until, _score_failures, _had_failure = 0.0, 0, False
    for k in _STAT_KEYS:
        _stats[k] = 0
    _stats["last_init_ms"] = _stats["last_score_ms"] = None


def state() -> str:
    """ready | initializing | cooldown | cold -- the router's current state."""
    if _matrix is not None:
        return "ready"
    if _init_task is not None and not _init_task.done():
        return "initializing"
    if time.monotonic() < _cooldown_until:
        return "cooldown"
    return "cold"


def snapshot() -> Dict[str, object]:
    """Counters and state for telemetry. Contains no message text."""
    return {"state": state(), **_stats}


def _normalise(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.where(n == 0, 1, n)


def _embed(texts: List[str]) -> np.ndarray:
    from backend.services.embeddings import batch_embed
    return _normalise(np.array(batch_embed([_PREFIX + t for t in texts]), dtype=np.float32))


def _build() -> None:
    global _matrix, _labels
    texts: List[str] = []
    labels: List[str] = []
    for kind, phrases in _PROTOTYPES.items():
        texts += phrases
        labels += [kind] * len(phrases)
    texts += _NEGATIVE
    labels += ["sis"] * len(_NEGATIVE)
    m = _embed(texts)
    # An empty or ragged answer from the embedding service must never become the cache.
    if m.ndim != 2 or m.shape[0] != len(texts) or m.shape[1] == 0 or not np.isfinite(m).all():
        raise ValueError(f"malformed prototype embeddings: shape {getattr(m, 'shape', None)}")
    # Built entirely in locals; the cache is only assigned once it is complete and valid, so a
    # failed, timed-out or late-finishing build can never leave it half-written.
    _labels = labels
    _matrix = m


def score(message: str) -> Tuple[Optional[str], float, float]:
    """(best conversational kind, its cosine, best SIS-anchor cosine). Blocking."""
    matrix, labels = _matrix, _labels
    if matrix is None:   # never build here: the one build path is the shared init task
        raise RuntimeError("semantic router not initialised")
    q = _embed([message])[0]
    if q.shape != matrix.shape[1:] or not np.isfinite(q).all():
        raise ValueError("malformed message embedding")
    sims = matrix @ q
    best_kind, best = None, -1.0
    sis = -1.0
    for lab, s in zip(labels, sims):
        if lab == "sis":
            sis = max(sis, float(s))
        elif s > best:
            best_kind, best = lab, float(s)
    return best_kind, best, sis


def looks_short_and_plain(message: str, has_domain_term: bool) -> bool:
    """Cheap gate: only short, digit-free, SIS-vocabulary-free messages are asked."""
    text = (message or "").strip()
    # Tamil-script text embeds as near-identical vectors (every message scores
    # ~1.0 against every anchor), so it is left to the keyword rules.
    if not text or has_domain_term or re.search(r"\d|[஀-௿]", text):
        return False
    return len(text.split()) <= _MAX_WORDS


def _abstain(reason: str) -> None:
    _stats["abstain"] += 1
    logger.info("semantic_router_abstain", reason=reason, router_state=state())


def _enter_cooldown(reason: str) -> None:
    global _cooldown_until, _had_failure
    _cooldown_until = time.monotonic() + settings.SEMANTIC_COOLDOWN_SECONDS
    _had_failure = True
    logger.warning("semantic_router_cooldown", reason=reason, seconds=settings.SEMANTIC_COOLDOWN_SECONDS)


def _mark_success() -> None:
    """A good build or score: clear failure/cooldown state, count a recovery once."""
    global _cooldown_until, _score_failures, _had_failure
    if _had_failure:
        _stats["recovered"] += 1
        logger.info("semantic_router_recovered")
    _cooldown_until, _score_failures, _had_failure = 0.0, 0, False


async def _run_init() -> None:
    """The ONE shared prototype build. Never raises except for cancellation (shutdown)."""
    loop = asyncio.get_running_loop()
    t0 = time.perf_counter()
    logger.info("semantic_router_init_start")
    try:
        await asyncio.wait_for(loop.run_in_executor(_EXEC, _build), settings.SEMANTIC_INIT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        # On 3.11 asyncio.TimeoutError IS the builtin TimeoutError, so the embedding client's own
        # timeout lands here too: only a wait that used up our budget counts as one.
        if time.perf_counter() - t0 >= settings.SEMANTIC_INIT_TIMEOUT_SECONDS * 0.95:
            _stats["init_timeout"] += 1
            _enter_cooldown("init_timeout")
        else:
            _stats["init_error"] += 1
            _enter_cooldown("init_error:embedding_timeout")
    except asyncio.CancelledError:
        _stats["init_cancelled"] += 1
        raise
    except Exception as exc:
        _stats["init_error"] += 1
        _enter_cooldown(f"init_error:{type(exc).__name__}")
    else:
        _stats["init_ok"] += 1
        _mark_success()
    finally:
        _stats["last_init_ms"] = round((time.perf_counter() - t0) * 1000)
        logger.info("semantic_router_init_end", ms=_stats["last_init_ms"], router_state=state())


def _ensure_init() -> "asyncio.Task":
    global _init_task, _init_loop
    loop = asyncio.get_running_loop()
    if _init_task is not None and not _init_task.done() and _init_loop is loop:
        _stats["concurrent_init_attempts"] += 1     # joined the build already running
        return _init_task
    _init_task, _init_loop = loop.create_task(_run_init(), name="semantic-router-init"), loop
    return _init_task


def warm_up() -> "asyncio.Task":
    """Start the shared build without waiting for it (application start-up)."""
    return _ensure_init()


async def shutdown() -> None:
    """Application shutdown: stop the build task and release the worker threads."""
    task = _init_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except BaseException:
            pass
    _EXEC.shutdown(wait=False, cancel_futures=True)


async def _score_bounded(message: str) -> Optional[Tuple[Optional[str], float, float]]:
    """(kind, best, sis) or None = abstain. Total time is bounded by the budgets, never by Ollama."""
    global _score_failures
    loop = asyncio.get_running_loop()
    try:
        if _matrix is None:
            _stats["cache_miss"] += 1
            if time.monotonic() < _cooldown_until:
                _stats["cooldown_skips"] += 1
                _abstain("cooldown")
                return None
            try:
                # shield: this request giving up (budget, client cancel) must not cancel the shared build
                await asyncio.wait_for(asyncio.shield(_ensure_init()), settings.SEMANTIC_INIT_WAIT_SECONDS)
            except asyncio.TimeoutError:
                _abstain("initializing")
                return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:     # e.g. the task could not even be created
                _abstain(f"init_unavailable:{type(exc).__name__}")
                return None
            if _matrix is None:
                _abstain("init_failed")
                return None
        else:
            _stats["cache_hit"] += 1
        t0 = time.perf_counter()
        try:
            out = await asyncio.wait_for(loop.run_in_executor(_EXEC, score, message),
                                         settings.SEMANTIC_SCORE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            _score_failures += 1
            if time.perf_counter() - t0 >= settings.SEMANTIC_SCORE_TIMEOUT_SECONDS * 0.95:
                _stats["score_timeout"] += 1
                reason = "score_timeout"
            else:                                  # the embedding client's own timeout
                _stats["score_error"] += 1
                reason = "score_error:embedding_timeout"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _stats["score_error"] += 1
            _score_failures += 1
            reason = f"score_error:{type(exc).__name__}"
        else:
            _stats["score_ok"] += 1
            _stats["last_score_ms"] = round((time.perf_counter() - t0) * 1000)
            _mark_success()
            return out
        if _score_failures >= _SCORE_FAILURES_BEFORE_COOLDOWN:
            _score_failures = 0
            _enter_cooldown(reason)
        _abstain(reason)
        return None
    except asyncio.CancelledError:
        _stats["cancelled"] += 1
        raise


async def classify(message: str, has_domain_term: bool = False) -> Optional[str]:
    """The conversational kind ("greeting" | "smalltalk" | "thanks" | "farewell")
    of a message, or None when it is not conversational or cannot be decided."""
    if not looks_short_and_plain(message, has_domain_term):
        return None
    scored = await _score_bounded(message)
    if scored is None:          # cold, cooling down, timed out or failed: abstain, never guess
        return None
    kind, best, sis = scored
    fires = bool(kind and best >= _THRESHOLD and best - sis >= _MARGIN)
    shadow = settings.SEMANTIC_INTENT_MODE == "shadow"
    if fires:
        logger.info(
            f"semantic intent{' [shadow, not applied]' if shadow else ''}: "
            f"{kind} (cos {best:.2f}, sis {sis:.2f})")
    if shadow:
        # Logged above for offline evaluation; never overrides routing in shadow mode.
        return None
    return kind if fires else None
