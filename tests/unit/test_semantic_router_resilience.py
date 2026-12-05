"""P3.6.3 — the semantic router is OPTIONAL: cold, slow, dead or cancelled, it abstains and the
deterministic pipeline answers. Controlled failure injection through `si._embed` (the one place the
embedding service is reached); the live-Ollama checks are in the report, not here.
"""
from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from backend.config import settings
from backend.services.chatbot import semantic_intent as si

PROTOS = {"greeting": ["hello"], "thanks": ["thanks"], "farewell": ["bye"]}
VEC = {"hello": [1, 0, 0], "hi": [0.98, 0.1, 0], "thanks": [0, 1, 0], "bye": [0, 0, 1], "pending applications": [0.3, 0.3, 0.9]}


def _unit(v):
    v = np.array(v, dtype=np.float32)
    return v / np.linalg.norm(v)


class Embedder:
    """Fake `_embed` with a call log, optional latency and injectable failure."""

    def __init__(self, delay=0.0, fail=None, bad=None):
        self.delay, self.fail, self.bad = delay, fail, bad
        self.calls, self.builds, self.lock = 0, 0, threading.Lock()

    def __call__(self, texts):
        with self.lock:
            self.calls += 1
            if len(texts) > 1:
                self.builds += 1
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise self.fail
        if self.bad == "empty":
            return np.zeros((len(texts), 0), dtype=np.float32)
        if self.bad == "ragged":
            return np.zeros((len(texts) - 1, 3), dtype=np.float32)
        if self.bad == "nan":
            return np.full((len(texts), 3), np.nan, dtype=np.float32)
        return np.array([_unit(VEC.get(t.split("classification: ", 1)[-1], [.05, .05, .05])) for t in texts], dtype=np.float32)


@pytest.fixture(autouse=True)
def router(monkeypatch):
    si.reset_state()
    monkeypatch.setattr(si, "_PROTOTYPES", PROTOS)
    monkeypatch.setattr(si, "_NEGATIVE", ["pending applications"])
    monkeypatch.setattr(si, "_EXEC", ThreadPoolExecutor(max_workers=2, thread_name_prefix="semantic-router"))
    monkeypatch.setattr(settings, "SEMANTIC_INTENT_MODE", "active")
    monkeypatch.setattr(settings, "SEMANTIC_INIT_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(settings, "SEMANTIC_INIT_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(settings, "SEMANTIC_SCORE_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(settings, "SEMANTIC_COOLDOWN_SECONDS", 0.4)
    yield
    si.reset_state()


def use(monkeypatch, **kw):
    e = Embedder(**kw)
    monkeypatch.setattr(si, "_embed", e)
    return e


# ── Cold start ──────────────────────────────────────────────────────────────

async def test_first_request_builds_the_cache_once_and_classifies(monkeypatch):
    e = use(monkeypatch)
    assert si.state() == "cold"
    assert await si.classify("hello") == "greeting"
    assert si.state() == "ready" and e.builds == 1
    s = si.snapshot()
    assert s["init_ok"] == 1 and s["cache_miss"] == 1 and s["last_init_ms"] is not None
    assert await si.classify("bye") == "farewell"
    assert e.builds == 1 and si.snapshot()["cache_hit"] == 1      # warm: never rebuilt


async def test_simultaneous_first_requests_share_one_build(monkeypatch):
    e = use(monkeypatch, delay=0.3)
    out = await asyncio.gather(*[si.classify(m) for m in ["hello", "thanks", "bye", "hello", "thanks", "bye"]])
    assert out == ["greeting", "thanks", "farewell", "greeting", "thanks", "farewell"]
    assert e.builds == 1
    assert si.snapshot()["concurrent_init_attempts"] >= 5


async def test_cold_build_slower_than_the_request_budget_abstains_fast_then_recovers_warm(monkeypatch):
    monkeypatch.setattr(settings, "SEMANTIC_INIT_WAIT_SECONDS", 0.2)
    e = use(monkeypatch, delay=0.8)
    t = time.monotonic()
    assert await si.classify("hello") is None                       # abstains, does not wait for Ollama
    assert time.monotonic() - t < 0.7
    assert si.state() == "initializing" and si.snapshot()["abstain"] == 1
    await asyncio.sleep(1.8)                                        # the shared build finishes in the background
    assert si.state() == "ready"
    assert await si.classify("hello") == "greeting"
    assert e.builds == 1


async def test_worker_capacity_stays_bounded_under_a_burst(monkeypatch):
    use(monkeypatch, delay=0.2)
    await asyncio.gather(*[si.classify("hello") for _ in range(30)])
    assert len(si._EXEC._threads) <= 2          # this test's pool (idle threads of earlier tests' pools are not ours)


# ── Failure injection ───────────────────────────────────────────────────────

@pytest.mark.parametrize("kw", [
    {"fail": ConnectionError("Ollama down")}, {"fail": TimeoutError("embed timed out")}, {"fail": RuntimeError("boom")},
    {"bad": "empty"}, {"bad": "ragged"}, {"bad": "nan"},
])
async def test_embedding_failures_abstain_and_never_cache_garbage(monkeypatch, kw):
    use(monkeypatch, **kw)
    assert await si.classify("hello") is None
    assert si._matrix is None and si.state() == "cooldown"
    s = si.snapshot()
    assert s["init_error"] == 1 and s["abstain"] == 1


async def test_prototype_construction_exception_abstains(monkeypatch):
    use(monkeypatch)
    monkeypatch.setattr(si, "_NEGATIVE", None)                      # `texts += None` -> TypeError inside _build
    assert await si.classify("hello") is None and si.state() == "cooldown"


async def test_failure_to_start_the_shared_build_abstains_instead_of_raising(monkeypatch):
    use(monkeypatch)
    monkeypatch.setattr(si, "_ensure_init", lambda: (_ for _ in ()).throw(RuntimeError("cannot schedule")))
    assert await si.classify("hello") is None
    assert si._init_task is None                                     # no lock/task left behind


async def test_build_timeout_enters_cooldown_and_does_not_retry_per_message(monkeypatch):
    monkeypatch.setattr(settings, "SEMANTIC_INIT_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(settings, "SEMANTIC_INIT_WAIT_SECONDS", 1.0)
    e = use(monkeypatch, delay=0.6)
    assert await si.classify("hello") is None
    assert si.snapshot()["init_timeout"] == 1
    calls = e.calls
    for _ in range(5):
        assert await si.classify("hello") is None
    assert e.calls == calls                                          # cooldown: Ollama not hit by every message
    assert si.snapshot()["cooldown_skips"] >= 5


async def test_embedding_failure_does_not_hold_anything_a_later_request_needs(monkeypatch):
    use(monkeypatch, fail=ConnectionError("down"))
    assert await si.classify("hello") is None
    await asyncio.sleep(0.5)                                         # cooldown over
    use(monkeypatch)                                                 # Ollama is back
    assert await si.classify("hello") == "greeting"
    s = si.snapshot()
    assert s["recovered"] == 1 and si.state() == "ready"


async def test_score_timeouts_abstain_then_cool_down_then_recover(monkeypatch):
    e = use(monkeypatch)
    assert await si.classify("hello") == "greeting"                  # warm
    monkeypatch.setattr(settings, "SEMANTIC_SCORE_TIMEOUT_SECONDS", 0.1)
    e.delay = 0.4
    for _ in range(3):
        assert await si.classify("hello") is None
    s = si.snapshot()
    assert s["score_timeout"] == 3 and s["abstain"] == 3
    assert si._cooldown_until > time.monotonic()                     # three in a row -> cooldown flag set
    assert si._matrix is not None                                    # cache untouched
    e.delay = 0
    monkeypatch.setattr(settings, "SEMANTIC_SCORE_TIMEOUT_SECONDS", 1.0)
    assert await si.classify("bye") == "farewell"                    # warm cache keeps serving; success clears the flag
    assert si.snapshot()["recovered"] == 1


async def test_a_wrong_conversational_label_is_never_invented_on_failure(monkeypatch):
    use(monkeypatch, fail=ConnectionError("down"))
    for m in ["hello", "thanks", "bye", "how are you"]:
        assert await si.classify(m) is None


# ── Cancellation and shutdown ───────────────────────────────────────────────

async def test_cancel_during_initialization_leaves_the_shared_build_running_and_the_next_request_fine(monkeypatch):
    e = use(monkeypatch, delay=0.5)
    t = asyncio.create_task(si.classify("hello"))
    await asyncio.sleep(0.15)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert si.snapshot()["cancelled"] == 1
    assert await si.classify("hello") == "greeting"                  # joins/uses the build the cancelled request began
    assert e.builds == 1 and si._matrix is not None


async def test_cancel_during_score_does_not_corrupt_the_cache(monkeypatch):
    e = use(monkeypatch)
    assert await si.classify("hello") == "greeting"
    before, labels = si._matrix.copy(), list(si._labels)
    e.delay = 0.4
    t = asyncio.create_task(si.classify("hello"))
    await asyncio.sleep(0.1)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    e.delay = 0
    assert np.array_equal(si._matrix, before) and si._labels == labels
    assert await si.classify("bye") == "farewell"


async def test_cancel_during_classification_math_window_is_safe(monkeypatch):
    use(monkeypatch)
    for _ in range(20):                                              # cancel at many points in the call
        t = asyncio.create_task(si.classify("hello"))
        await asyncio.sleep(0)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    assert await si.classify("hello") == "greeting"


async def test_shutdown_with_an_outstanding_build_does_not_hang_or_leak_the_task(monkeypatch):
    use(monkeypatch, delay=0.8)
    asyncio.create_task(si.classify("hello"))
    await asyncio.sleep(0.15)
    task = si._init_task
    assert task is not None and not task.done()
    await asyncio.wait_for(si.shutdown(), 2.0)
    assert task.done()
    await asyncio.sleep(1.0)        # let the abandoned worker thread finish before the next test resets state


async def test_warm_up_does_not_block_and_a_first_request_joins_it(monkeypatch):
    e = use(monkeypatch, delay=0.3)
    t = time.monotonic()
    si.warm_up()
    assert time.monotonic() - t < 0.1 and si.state() == "initializing"
    assert await si.classify("hello") == "greeting"
    assert e.builds == 1


# ── Non-regression: the router never changes deterministic routing ───────────

SIS = ["show my pending applications", "status of 2026/0154/28/001280", "compare ISD and NISD",
       "how many field visits do I have", "workflow history of 2026/0154/28/001280", "which applications are overdue"]


@pytest.mark.parametrize("msg", SIS)
def test_deterministic_parse_is_identical_with_the_router_ready_down_or_cooling(monkeypatch, msg):
    from backend.services.rag import parse_intent
    base = parse_intent(msg)
    assert base != "greeting"
    monkeypatch.setattr(si, "_embed", Embedder(fail=ConnectionError("down")))
    asyncio.run(si.classify("hello"))
    assert si.state() == "cooldown"
    assert parse_intent(msg) == base                  # a dead router changes nothing about SIS routing


@pytest.mark.parametrize("msg,intent", [("hello", "greeting"), ("thanks", "greeting"), ("bye", "greeting"), ("good morning", "greeting")])
def test_keyword_conversational_rules_do_not_need_the_router(monkeypatch, msg, intent):
    from backend.services.rag import parse_intent
    monkeypatch.setattr(si, "_embed", Embedder(fail=ConnectionError("down")))
    asyncio.run(si.classify(msg))
    got = parse_intent(msg)
    assert (got[0] if isinstance(got, tuple) else got) == intent


async def test_sis_vocabulary_and_long_messages_never_reach_the_embedder(monkeypatch):
    e = use(monkeypatch)
    for m, dom in [("show my pending applications", True), ("hello " * 30, False), ("status of 2026/0154/28/001280", False)]:
        assert await si.classify(m, dom) is None
    assert e.calls == 0 and si.state() == "cold"


def test_continuation_and_repeat_commands_bypass_the_router():
    from backend.services.chatbot import attachment_qa as aq
    from backend.services.chatbot.orchestrator import _CONTINUATION_COMMAND_RE
    for m in ["Continue.", "continue", "go on", "show the rest"]:
        assert _CONTINUATION_COMMAND_RE.match(m)
    for m in ["Repeat the last part.", "show the previous part again", "resend the same part"]:
        assert aq._REPEAT_PART_RE.match(m)
    src = open("backend/services/chatbot/orchestrator.py", encoding="utf8").read()
    assert src.count("and not _CONTINUATION_COMMAND_RE.match") == 2 and src.count("attachment_qa._REPEAT_PART_RE.match") >= 2


async def test_document_continue_and_repeat_work_with_a_dead_router_and_never_touch_it(
        db_session, test_officer, monkeypatch):
    from tests.unit.test_p361_display_hardening import MEMO, upload
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)
    seen = []

    async def spy(*a, **k):
        seen.append(a)
        return None

    monkeypatch.setattr(si, "classify", spy)
    sid, _ = await upload(db_session, test_officer, MEMO)
    first = await process_chat("Show all document contents.", sid, test_officer, db_session, chat_history=[])
    assert "Extracted contents of" in first["response"]
    r1 = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    r2 = await process_chat("Repeat the last part.", sid, test_officer, db_session, chat_history=[])
    assert "already been displayed" in r1["response"]
    assert r2["response"]
    assert seen == []                                               # neither command consulted the router


# ── The shared embedding fast-fail window (what stopped a dead Ollama costing 15 s per call, per request) ──

class _Model:
    def __init__(self, exc=None):
        self.exc, self.calls = exc, 0

    def embed_query(self, t):
        self.calls += 1
        if self.exc:
            raise self.exc
        return [0.1, 0.2, 0.3]

    def embed_documents(self, ts):
        self.calls += 1
        if self.exc:
            raise self.exc
        return [[0.1, 0.2, 0.3] for _ in ts]


@pytest.fixture
def emb(monkeypatch):
    from backend.services import embeddings as e
    monkeypatch.setattr(settings, "EMBED_COOLDOWN_SECONDS", 0.4)
    monkeypatch.setattr(settings, "EMBED_TIMEOUT_SECONDS", 0.2)
    return e


def test_a_timeout_trips_the_window_and_later_calls_fail_instantly_without_reaching_ollama(emb, monkeypatch):
    import httpx
    m = _Model(httpx.ReadTimeout("timed out"))
    monkeypatch.setattr(emb, "embeddings_model", m)
    with pytest.raises(httpx.ReadTimeout):
        emb.generate_embedding("x")
    t = time.monotonic()
    for fn, arg in [(emb.generate_embedding, "x"), (emb.batch_embed, ["x"]), (emb.generate_embedding, "y")]:
        with pytest.raises(emb.EmbeddingUnavailable):
            fn(arg)
    assert m.calls == 1 and time.monotonic() - t < 0.1


def test_non_transport_errors_do_not_trip_the_window(emb, monkeypatch):
    m = _Model(ValueError("bad input"))
    monkeypatch.setattr(emb, "embeddings_model", m)
    for _ in range(3):
        with pytest.raises(ValueError):
            emb.generate_embedding("x")
    assert m.calls == 3


def test_one_probe_after_the_window_and_success_closes_it(emb, monkeypatch):
    import httpx
    m = _Model(httpx.ConnectError("refused"))
    monkeypatch.setattr(emb, "embeddings_model", m)
    with pytest.raises(httpx.ConnectError):
        emb.batch_embed(["x"])
    time.sleep(0.5)                                    # window over
    m.exc = None                                       # Ollama is back
    assert emb.batch_embed(["x"]) == [[0.1, 0.2, 0.3]]
    assert emb.generate_embedding("x") and m.calls == 3   # closed: normal calls pass


def test_only_the_probe_reaches_ollama_while_it_is_still_down(emb, monkeypatch):
    import httpx
    m = _Model(httpx.ConnectError("refused"))
    monkeypatch.setattr(emb, "embeddings_model", m)
    with pytest.raises(httpx.ConnectError):
        emb.generate_embedding("x")
    time.sleep(0.5)
    with pytest.raises(httpx.ConnectError):            # the probe: reaches the model, fails, re-trips
        emb.generate_embedding("x")
    with pytest.raises(emb.EmbeddingUnavailable):
        emb.generate_embedding("x")
    assert m.calls == 2


async def test_router_and_embedding_window_together_recover(emb, monkeypatch):
    import httpx
    m = _Model(httpx.ReadTimeout("timed out"))
    monkeypatch.setattr(emb, "embeddings_model", m)
    # route the router's `_embed` through the real batch_embed so both layers are exercised
    monkeypatch.setattr(si, "_embed", lambda texts: si._normalise(np.array(emb.batch_embed(["classification: " + t for t in texts]), dtype=np.float32)))
    assert await si.classify("hello") is None and si.state() == "cooldown"
    m.exc = None
    await asyncio.sleep(0.6)
    await si.classify("hello")            # constant vectors: the label is meaningless here, only liveness is checked
    assert si._matrix is not None and si.snapshot()["recovered"] == 1
