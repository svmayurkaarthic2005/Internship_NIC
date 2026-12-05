"""P3.6.4 -- embedding consumer policies: interactive fast-fail vs batch bounded recovery, ingestion
idempotency / resume, and attachment vector indexing. A fake model stands in for Ollama (no network, no LLM)."""
import asyncio
import threading
import time
import uuid

import httpx
import pytest

from backend.config import settings
from backend.services import embeddings as emb
from backend.services import pgvector_store as pv

DIM = settings.EMBED_DIMENSIONS


class FakeModel:
    """embed_documents fails the first `fail_first` calls with `exc`, then answers; records every call."""
    def __init__(self, fail_first=0, exc=None, dim=DIM, bad_text=None):
        self.fail_first, self.exc, self.dim, self.bad_text = fail_first, exc or httpx.ConnectError("down"), dim, bad_text
        self.calls, self.texts = 0, []
        self.lock = threading.Lock()

    def embed_documents(self, texts):
        with self.lock:
            self.calls += 1
            n = self.calls
            self.texts.append(list(texts))
        if n <= self.fail_first:
            raise self.exc
        if self.bad_text is not None and self.bad_text in texts:
            raise ValueError("input rejected")
        return [[0.1] * self.dim for _ in texts]

    def embed_query(self, text):
        return self.embed_documents([text])[0]


@pytest.fixture
def model(monkeypatch):
    def install(**kw):
        m = FakeModel(**kw)
        monkeypatch.setattr(emb, "embeddings_model", m)
        return m
    return install


NO_SLEEP = lambda s: None


# ── interactive policy (P3.6.3 preserved) ────────────────────────────────────
def test_interactive_fast_fails_after_one_transport_failure(model):
    m = model(fail_first=99)
    with pytest.raises(httpx.ConnectError):
        emb.generate_embedding("x")
    t = time.monotonic()
    for _ in range(5):
        with pytest.raises(emb.EmbeddingUnavailable):
            emb.generate_embedding("x")
    assert time.monotonic() - t < 0.5 and m.calls == 1


def test_batch_failure_opens_window_for_online_callers_and_success_closes_it(model):
    model(fail_first=1)
    emb.embed_batch(["a"], max_attempts=2, sleep=NO_SLEEP)       # fail, then success
    assert not emb.window_open()
    model(fail_first=99)
    with pytest.raises(emb.EmbeddingRetriesExhausted):
        emb.embed_batch(["a"], max_attempts=2, sleep=NO_SLEEP)
    assert emb.window_open()
    with pytest.raises(emb.EmbeddingUnavailable):
        emb.generate_embedding("x")


# ── batch policy ─────────────────────────────────────────────────────────────
def test_backoff_is_exponential_capped_and_bounded():
    d = emb.backoff_delays(6, base=2, cap=10)
    assert d == [2, 4, 8, 10, 10] and len(emb.backoff_delays(1)) == 0


def test_batch_retries_then_recovers_and_ignores_the_online_window(model):
    m = model(fail_first=2)
    slept = []
    out = emb.embed_batch(["a", "b"], max_attempts=5, sleep=slept.append)
    assert len(out) == 2 and m.calls == 3 and slept == [2.0, 4.0]
    s = emb.stats()
    assert s["retries"] == 2 and s["batch_ok"] == 1 and not emb.window_open()


def test_batch_bounded_exhaustion(model):
    m = model(fail_first=99)
    slept = []
    with pytest.raises(emb.EmbeddingRetriesExhausted) as ei:
        emb.embed_batch(["a"], max_attempts=3, sleep=slept.append)
    assert m.calls == 3 and len(slept) == 2 and ei.value.attempts == 3
    assert emb.stats()["exhausted"] == 1


def test_permanent_errors_are_not_retried(model):
    m = model(dim=DIM - 1)
    with pytest.raises(emb.EmbeddingPermanentError):
        emb.embed_batch(["a"], max_attempts=5, sleep=NO_SLEEP)
    assert m.calls == 1                                   # dimension mismatch: no retry
    m2 = model(fail_first=9, exc=ValueError("bad input"))
    with pytest.raises(ValueError):
        emb.embed_batch(["a"], max_attempts=5, sleep=NO_SLEEP)
    assert m2.calls == 1


def test_is_transient_classification():
    class E(Exception):
        status_code = 503
    class B(Exception):
        status_code = 400
    assert emb.is_transient(httpx.ReadTimeout("t")) and emb.is_transient(E()) and emb.is_transient(ConnectionError())
    assert not emb.is_transient(B()) and not emb.is_transient(ValueError()) and not emb.is_transient(emb.EmbeddingPermanentError())


def test_non_finite_vector_is_permanent(model, monkeypatch):
    class NaNModel(FakeModel):
        def embed_documents(self, texts):
            return [[float("nan")] * DIM for _ in texts]
    monkeypatch.setattr(emb, "embeddings_model", NaNModel())
    with pytest.raises(emb.EmbeddingPermanentError):
        emb.embed_batch_once(["a"])


def test_batch_concurrency_is_bounded(model, monkeypatch):
    class Slow(FakeModel):
        active = peak = 0
        def embed_documents(self, texts):
            with self.lock:
                Slow.active += 1; Slow.peak = max(Slow.peak, Slow.active)
            time.sleep(0.05)
            with self.lock:
                Slow.active -= 1
            return [[0.1] * DIM for _ in texts]
    monkeypatch.setattr(emb, "embeddings_model", Slow())
    ts = [threading.Thread(target=emb.embed_batch_once, args=(["a"],)) for _ in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert Slow.peak <= settings.EMBED_BATCH_MAX_CONCURRENCY


async def test_async_backoff_does_not_block_the_event_loop(model, monkeypatch):
    model(fail_first=1)
    monkeypatch.setattr(settings, "EMBED_BATCH_BASE_DELAY_SECONDS", 0.3)
    ticks = []

    async def ticker():
        for _ in range(8):
            ticks.append(time.monotonic()); await asyncio.sleep(0.05)
    t0 = time.monotonic()
    res, _ = await asyncio.gather(emb.embed_batch_async(["a"], max_attempts=2), ticker())
    assert len(res) == 1 and time.monotonic() - t0 >= 0.3
    assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.2        # loop kept ticking during the backoff


def test_online_caller_stays_fast_while_batch_is_backing_off(model, monkeypatch):
    model(fail_first=99)
    done = threading.Event()
    def job():
        try:
            emb.embed_batch(["a"], max_attempts=3, sleep=lambda s: time.sleep(0.2))
        except emb.EmbeddingRetriesExhausted:
            pass
        done.set()
    th = threading.Thread(target=job); th.start()
    time.sleep(0.1)
    t = time.monotonic()
    with pytest.raises(emb.EmbeddingUnavailable):
        emb.generate_embedding("q")
    assert time.monotonic() - t < 0.1                    # never waits behind the batch's backoff
    th.join(); assert done.is_set()


# ── ingestion integrity (real DB, synthetic chunk ids) ────────────────────────
PFX = "p364-test-"


def _docs(n, tag=""):
    return [{"id": f"{PFX}{tag}{i}", "content": f"synthetic chunk {tag}{i}",
             "metadata": {"source": "p364", "category": "test", "language": "en"}} for i in range(n)]


@pytest.fixture
def clean_kb():
    def wipe():
        c = pv._get_sync_conn()
        with c.cursor() as cur:
            cur.execute("DELETE FROM knowledge_embeddings WHERE chunk_id LIKE %s", (PFX + "%",))
        c.commit(); c.close()
    wipe(); yield wipe; wipe()


def _count():
    c = pv._get_sync_conn()
    with c.cursor() as cur:
        cur.execute("SELECT count(*), count(DISTINCT chunk_id) FROM knowledge_embeddings WHERE chunk_id LIKE %s", (PFX + "%",))
        r = cur.fetchone()
    c.close(); return r


def test_ingest_is_idempotent_no_duplicates(model, clean_kb):
    m = model()
    r1 = pv.add_documents(_docs(5), batch_size=2, sleep=NO_SLEEP)
    assert r1.complete and r1.written == 5 and _count() == (5, 5)
    calls = m.calls
    r2 = pv.add_documents(_docs(5), batch_size=2, sleep=NO_SLEEP)
    assert r2.complete and r2.written == 0 and r2.unchanged == 5 and m.calls == calls
    assert _count() == (5, 5)


def test_outage_halfway_preserves_work_and_resume_finishes_only_the_rest(model, clean_kb, monkeypatch):
    # batch 1 succeeds, then the service stays down until the retry budget is exhausted
    class Halfway(FakeModel):
        def embed_documents(self, texts):
            with self.lock:
                self.calls += 1
                n = self.calls
            if n > 1:
                raise httpx.ConnectError("down")
            return [[0.1] * DIM for _ in texts]
    monkeypatch.setattr(emb, "embeddings_model", Halfway())
    r = pv.add_documents(_docs(6), batch_size=2, sleep=NO_SLEEP)
    assert not r.complete and r.state != "complete" and r.written == 2 and len(r.pending) == 4
    assert "unavailable" in r.stopped_reason and _count() == (2, 2)          # successful work kept, nothing false
    m = model()                                                              # service is back: resume
    r2 = pv.add_documents(_docs(6), batch_size=2, sleep=NO_SLEEP)
    assert r2.complete and r2.written == 4 and r2.unchanged == 2 and _count() == (6, 6)
    assert sum(len(t) for t in m.texts) == 4                                 # only the missing chunks embedded


def test_service_down_before_start_writes_nothing_and_is_incomplete(model, clean_kb):
    model(fail_first=999)
    r = pv.add_documents(_docs(3), sleep=NO_SLEEP)
    assert not r.complete and len(r.pending) == 3 and _count() == (0, 0) and r.retries == settings.EMBED_BATCH_MAX_ATTEMPTS - 1


def test_recovery_during_backoff_completes(model, clean_kb):
    model(fail_first=2)
    r = pv.add_documents(_docs(3), sleep=NO_SLEEP)
    assert r.complete and r.retries == 2 and _count() == (3, 3)


def test_invalid_chunks_are_reported_not_silently_dropped(model, clean_kb):
    model()
    docs = _docs(2) + [{"id": PFX + "empty", "content": "  "}, {"content": "no id"}]
    r = pv.add_documents(docs, sleep=NO_SLEEP)
    assert r.written == 2 and len(r.skipped_invalid) == 2 and not r.complete


def test_one_rejected_item_is_isolated_and_others_written(model, clean_kb):
    model(bad_text="synthetic chunk 1")
    r = pv.add_documents(_docs(3), batch_size=3, sleep=NO_SLEEP)
    assert r.written == 2 and [c for c, _ in r.failed] == [PFX + "1"] and not r.complete
    assert _count() == (2, 2)


def test_dimension_mismatch_writes_nothing_and_does_not_retry(model, clean_kb):
    m = model(dim=DIM - 5)
    r = pv.add_documents(_docs(2), sleep=NO_SLEEP)
    assert not r.complete and r.written == 0 and _count() == (0, 0) and r.retries == 0


def test_db_write_failure_is_reported_and_rolled_back(model, clean_kb, monkeypatch):
    model()
    monkeypatch.setattr(pv, "_UPSERT_SQL", pv._UPSERT_SQL.replace("knowledge_embeddings", "no_such_table"))
    r = pv.add_documents(_docs(2), sleep=NO_SLEEP)
    assert not r.complete and r.written == 0 and "database write failed" in r.stopped_reason
    monkeypatch.undo()
    model()
    assert pv.add_documents(_docs(2), sleep=NO_SLEEP).complete and _count() == (2, 2)


def test_changed_content_is_reembedded_in_place(model, clean_kb):
    model()
    pv.add_documents(_docs(2), sleep=NO_SLEEP)
    d = _docs(2); d[0]["content"] = "edited"
    r = pv.add_documents(d, sleep=NO_SLEEP)
    assert r.written == 1 and r.unchanged == 1 and _count() == (2, 2)


def test_concurrent_ingest_jobs_never_duplicate(model, clean_kb):
    model()
    ts = [threading.Thread(target=pv.add_documents, args=(_docs(6),), kwargs={"sleep": NO_SLEEP, "force": True}) for _ in range(3)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert _count() == (6, 6)


# ── attachment indexing ──────────────────────────────────────────────────────
from tests.unit import test_p361_display_hardening as H            # noqa: E402  (shared upload helpers)


@pytest.fixture
def embeddings_on(monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", True)


def _doc(n_words=900):
    return H._tmp_txt(("\n\n".join(f"Paragraph {i}: " + "alpha beta gamma delta " * 40 for i in range(max(2, n_words // 160)))).encode())


@pytest.mark.asyncio
async def test_extraction_survives_embedding_outage_and_status_is_truthful(db_session, test_officer, embeddings_on, model):
    from backend.services import attachment_store as st
    model(fail_first=999)
    sid, doc = await H.upload(db_session, test_officer, _doc())
    s = await st.indexing_status(db_session, doc.id)
    assert doc.chunk_count > 0 and s["state"] == "pending" and s["embedded"] == 0 and s["pending"] == doc.chunk_count
    # the stored text is fully readable without any vector
    ev = (await db_session.execute(st.select(st.AttachmentChunk.content).where(st.AttachmentChunk.document_id == doc.id))).all()
    assert len(ev) == doc.chunk_count and all(r[0].strip() for r in ev)


@pytest.mark.asyncio
async def test_resume_indexing_completes_without_duplicating_chunks(db_session, test_officer, embeddings_on, model):
    from backend.services import attachment_store as st
    model(fail_first=999)
    sid, doc = await H.upload(db_session, test_officer, _doc())
    n = doc.chunk_count
    ids_before = {r[0] for r in (await db_session.execute(st.select(st.AttachmentChunk.id).where(st.AttachmentChunk.document_id == doc.id))).all()}
    # still down: a bounded attempt reports an error and changes nothing
    r = await st.resume_indexing(db_session, doc.id, max_attempts=1)
    assert r["state"] == "pending" and r["error"] and r["resumed"] == 0
    # service back
    m = model(); emb.reset_gate()
    r = await st.resume_indexing(db_session, doc.id)
    assert r["state"] == "indexed" and r["resumed"] == n and r["pending"] == 0
    ids_after = {r[0] for r in (await db_session.execute(st.select(st.AttachmentChunk.id).where(st.AttachmentChunk.document_id == doc.id))).all()}
    assert ids_before == ids_after                                    # same rows: UPDATE only, no duplicates
    calls = m.calls
    again = await st.resume_indexing(db_session, doc.id)              # idempotent
    assert again["resumed"] == 0 and again["state"] == "indexed" and m.calls == calls


@pytest.mark.asyncio
async def test_partial_resume_reports_partial_then_finishes(db_session, test_officer, embeddings_on, model, monkeypatch):
    from backend.services import attachment_store as st
    model(fail_first=999)
    sid, doc = await H.upload(db_session, test_officer, _doc(3000))
    assert doc.chunk_count >= 3
    monkeypatch.setattr(settings, "EMBED_BATCH_SIZE", 1)
    class OneThenDown(FakeModel):
        def embed_documents(self, texts):
            with self.lock:
                self.calls += 1
                n = self.calls
            if n > 1:
                raise httpx.ConnectError("down")
            return [[0.1] * DIM for _ in texts]
    monkeypatch.setattr(emb, "embeddings_model", OneThenDown()); emb.reset_gate()
    r = await st.resume_indexing(db_session, doc.id, max_attempts=1)
    assert r["state"] == "partial" and r["embedded"] == 1 and r["pending"] == doc.chunk_count - 1
    model(); emb.reset_gate()
    r = await st.resume_indexing(db_session, doc.id)
    assert r["state"] == "indexed"


@pytest.mark.asyncio
async def test_sweep_resumes_pending_and_skips_while_window_open(db_session, test_officer, embeddings_on, model):
    from backend.database import AsyncSessionLocal
    from backend.services import attachment_store as st
    model(fail_first=999)
    sid, doc = await H.upload(db_session, test_officer, _doc())
    assert not emb.window_open()                     # P3.6.5: the upload itself no longer touches the service
    with pytest.raises(emb.EmbeddingRetriesExhausted):
        emb.embed_batch(["probe"], max_attempts=1)   # a batch failure is what opens the window for everyone
    assert emb.window_open()
    assert await st.resume_pending_indexing(AsyncSessionLocal) == 0            # service known down: do nothing
    model(); emb.reset_gate()
    assert await st.resume_pending_indexing(AsyncSessionLocal, max_docs=200) >= 1
    assert (await st.indexing_status(db_session, doc.id))["state"] == "indexed"


@pytest.mark.asyncio
async def test_embeddings_disabled_reports_disabled_not_indexed(db_session, test_officer, monkeypatch):
    from backend.services import attachment_store as st
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)
    sid, doc = await H.upload(db_session, test_officer, _doc())
    assert (await st.indexing_status(db_session, doc.id))["state"] == "disabled"
