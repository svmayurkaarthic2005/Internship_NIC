"""P3.6.5 -- the upload returns after extraction + storage; vector indexing is a separate, persistent,
resumable background step. A fake embedding model stands in for Ollama (no network, no LLM)."""
import asyncio
import io
import uuid
import threading
import time

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from starlette.datastructures import Headers, UploadFile

from backend.config import settings
import backend.database as _bdb
from tests.conftest import TestSessionLocal as AsyncSessionLocal
from backend.routers import chat as chat_router
from backend.services import attachment_store as st
from backend.services import embeddings as emb
from tests.unit import test_p361_display_hardening as H

DIM = settings.EMBED_DIMENSIONS


class FakeModel:
    def __init__(self, fail=False, exc=None, delay=0.0, dim=DIM):
        self.fail, self.exc, self.delay, self.dim = fail, exc or httpx.ConnectError("down"), delay, dim
        self.calls, self.texts, self.lock = 0, [], threading.Lock()

    def embed_documents(self, texts):
        with self.lock:
            self.calls += 1
            self.texts.append(list(texts))
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise self.exc
        return [[0.1] * self.dim for _ in texts]

    def embed_query(self, t):
        return self.embed_documents([t])[0]


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", True)
    monkeypatch.setattr(settings, "EMBED_BATCH_BASE_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(settings, "EMBED_BATCH_MAX_ATTEMPTS", 2)

    def install(**kw):
        m = FakeModel(**kw)
        monkeypatch.setattr(emb, "embeddings_model", m)
        emb.reset_gate()
        return m
    return install


@pytest.fixture(autouse=True)
def _clean_indexing_state(monkeypatch):
    monkeypatch.setattr(_bdb, "AsyncSessionLocal", AsyncSessionLocal)      # background jobs use the test pool
    st._resume_attempts.clear(); st._indexing_now.clear()
    yield
    st._resume_attempts.clear(); st._indexing_now.clear()


def _doc(words=900):
    sep = chr(10) * 2
    body = sep.join(f"Paragraph {n}: " + "alpha beta gamma delta " * 40 for n in range(max(2, words // 160)))
    return H._tmp_txt(f"DOCMARK-{uuid.uuid4().hex}{sep}{body}".encode())


async def _upload(db, officer, path, session_id=None):
    """Call the real upload endpoint function; returns (data, background_tasks)."""
    from backend.services.chatbot.orchestrator import create_chat_session
    sid = session_id or str((await create_chat_session(db, str(officer.officer_id))).id)
    bt = BackgroundTasks()
    uf = UploadFile(file=io.BytesIO(path.read_bytes()), filename=path.name,
                    headers=Headers({"content-type": "text/plain"}))
    res = await chat_router.upload_chat_file(background_tasks=bt, file=uf, session_id=sid, db=db,
                                             current_officer=officer)
    return sid, {**res.data, "_msg": res.message}, bt


async def _vectors(db, doc_id):
    return (await db.execute(st.select(st.func.count(st.AttachmentChunk.id), st.func.count(st.AttachmentChunk.embedding),
                                       st.func.count(st.func.distinct(st.AttachmentChunk.chunk_index)))
                             .where(st.AttachmentChunk.document_id == doc_id))).one()


# ── upload without Ollama ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_upload_never_waits_for_embeddings(db_session, test_officer, model):
    m = model(delay=5.0)                                     # a slow / hung embedding service
    t = time.monotonic()
    sid, data, bt = await _upload(db_session, test_officer, _doc())
    assert time.monotonic() - t < 3.0 and m.calls == 0       # the response did not touch the service at all
    assert data["extraction"]["status"] == "completed" and data["extraction_status"] == "ok"
    assert data["indexing"]["state"] == "pending" and data["indexing"]["embedded"] == 0
    assert len(bt.tasks) == 1                                # background indexing scheduled
    assert "indexing continues in the background" in data["_msg"]
    ev = (await db_session.execute(st.select(st.AttachmentChunk.content)
                                   .where(st.AttachmentChunk.document_id == data["document_id"]))).all()
    assert len(ev) == data["chunks"] > 0 and all(r[0].strip() for r in ev)


@pytest.mark.asyncio
async def test_upload_with_embeddings_disabled_schedules_nothing(db_session, test_officer, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)
    _, data, bt = await _upload(db_session, test_officer, _doc())
    assert data["indexing"]["state"] == "disabled" and len(bt.tasks) == 0


# ── background indexing ──────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_background_indexing_succeeds_without_duplicates(db_session, test_officer, model):
    m = model()
    _, data, bt = await _upload(db_session, test_officer, _doc())
    await bt()
    total, emb_n, distinct = await _vectors(db_session, data["document_id"])
    assert total == emb_n == distinct == data["chunks"]
    assert (await st.indexing_status(db_session, data["document_id"]))["state"] == "indexed"
    calls = m.calls
    await st.index_document_background(AsyncSessionLocal, data["document_id"])      # repeat: nothing to do
    assert m.calls == calls


@pytest.mark.asyncio
async def test_embedding_failure_leaves_pending_then_retry_recovers(db_session, test_officer, model):
    m = model(fail=True)
    _, data, bt = await _upload(db_session, test_officer, _doc())
    await bt()
    s = await st.indexing_status(db_session, data["document_id"])
    assert s["state"] == "pending" and s["embedded"] == 0 and m.calls == settings.EMBED_BATCH_MAX_ATTEMPTS  # bounded
    model(); await st.index_document_background(AsyncSessionLocal, data["document_id"])
    assert (await st.indexing_status(db_session, data["document_id"]))["state"] == "indexed"


@pytest.mark.asyncio
async def test_permanent_error_stops_retrying_and_reports_failed(db_session, test_officer, model):
    m = model(dim=DIM - 3)
    _, data, bt = await _upload(db_session, test_officer, _doc())
    await bt()
    assert m.calls == 1                                       # not retried
    s = await st.indexing_status(db_session, data["document_id"])
    assert s["state"] == "failed" and s["embedded"] == 0
    # the text is still there and nothing re-attempts it
    mine = (await db_session.execute(st.select(st.AttachmentChunk.content).where(
        st.AttachmentChunk.document_id == data["document_id"]))).scalars().all()
    mine = [c for c in mine if "DOCMARK" in c]
    before = sum(1 for t in m.texts if set(t) & set(mine))
    await st.resume_pending_indexing(AsyncSessionLocal, max_docs=500)     # other leftovers in the dev DB may run
    assert sum(1 for t in m.texts if set(t) & set(mine)) == before == 1


@pytest.mark.asyncio
async def test_concurrent_background_jobs_do_not_duplicate_work(db_session, test_officer, model):
    m = model(delay=0.2)
    _, data, _ = await _upload(db_session, test_officer, _doc())
    await asyncio.gather(*[st.index_document_background(AsyncSessionLocal, data["document_id"]) for _ in range(4)])
    embedded_texts = sum(len(t) for t in m.texts)
    assert embedded_texts == data["chunks"]                  # every chunk embedded exactly once
    total, emb_n, distinct = await _vectors(db_session, data["document_id"])
    assert total == emb_n == distinct == data["chunks"]


@pytest.mark.asyncio
async def test_in_progress_is_visible_while_embedding_runs(db_session, test_officer, model):
    model(delay=0.5)
    _, data, _ = await _upload(db_session, test_officer, _doc())
    task = asyncio.create_task(st.index_document_background(AsyncSessionLocal, data["document_id"]))
    await asyncio.sleep(0.2)
    assert (await st.indexing_status(db_session, data["document_id"]))["state"] == "in_progress"
    await task
    assert (await st.indexing_status(db_session, data["document_id"]))["state"] == "indexed"


@pytest.mark.asyncio
async def test_interruption_keeps_work_resumable_and_never_marks_indexed(db_session, test_officer, model, monkeypatch):
    monkeypatch.setattr(settings, "EMBED_BATCH_SIZE", 1)
    m = model(delay=0.3)
    _, data, _ = await _upload(db_session, test_officer, _doc(3000))
    assert data["chunks"] >= 3
    task = asyncio.create_task(st.index_document_background(AsyncSessionLocal, data["document_id"]))
    await asyncio.sleep(0.45)                                 # mid-run (shutdown / cancellation)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.5)                                  # let the abandoned worker thread finish
    s = await st.indexing_status(db_session, data["document_id"])
    assert s["state"] in ("pending", "partial") and 0 < s["pending"] and "id" not in str(st._indexing_now)
    assert not st._indexing_now                               # in-process marker released
    model()                                                   # "restart": the sweep resumes from the NULL rows
    await st.resume_pending_indexing(AsyncSessionLocal, max_docs=200)
    assert (await st.indexing_status(db_session, data["document_id"]))["state"] == "indexed"
    total, emb_n, distinct = await _vectors(db_session, data["document_id"])
    assert total == emb_n == distinct == data["chunks"]


# ── status endpoint ──────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_status_endpoint_lifecycle_deleted_expired_and_isolation(db_session, test_officer, secondary_officer, model):
    m = model()
    sid, data, bt = await _upload(db_session, test_officer, _doc())
    doc_id = data["document_id"]

    async def get(officer, session=sid):
        return await chat_router.attachment_indexing_status(session, doc_id, db=db_session, current_officer=officer)
    r = await get(test_officer)
    assert r.data["indexing"]["state"] == "pending" and r.data["extraction"]["status"] == "completed"
    assert m.calls == 0                                       # polling never embeds
    await get(test_officer); assert m.calls == 0
    with pytest.raises(HTTPException) as ei:                  # another officer: indistinguishable from "missing"
        await get(secondary_officer)
    assert ei.value.status_code == 404
    await bt()
    assert (await get(test_officer)).data["indexing"]["state"] == "indexed"
    # partial: one vector cleared
    await db_session.execute(st.update(st.AttachmentChunk).where(st.AttachmentChunk.document_id == doc_id,
                             st.AttachmentChunk.chunk_index == 0).values(embedding=None))
    await db_session.commit()
    assert (await get(test_officer)).data["indexing"]["state"] in ("partial", "pending")
    # expired
    doc = await db_session.get(st.ChatAttachment, doc_id)
    doc.expires_at = st.datetime.now(st.timezone.utc) - st.timedelta(minutes=1)
    await db_session.commit()
    with pytest.raises(HTTPException) as ei:
        await get(test_officer)
    assert ei.value.status_code == 404
    # deleted
    doc.expires_at = st.datetime.now(st.timezone.utc) + st.timedelta(minutes=5); await db_session.commit()
    await st.delete_document(db_session, test_officer.officer_id, sid, doc.id)
    with pytest.raises(HTTPException):
        await get(test_officer)


@pytest.mark.asyncio
async def test_expired_document_is_not_indexed(db_session, test_officer, model):
    m = model()
    _, data, _ = await _upload(db_session, test_officer, _doc())
    doc = await db_session.get(st.ChatAttachment, data["document_id"])
    doc.expires_at = st.datetime.now(st.timezone.utc) - st.timedelta(seconds=1); await db_session.commit()
    await st.index_document_background(AsyncSessionLocal, data["document_id"])
    assert m.calls == 0


# ── document QA while pending / after indexing ───────────────────────────────
@pytest.mark.asyncio
async def test_full_display_continue_repeat_work_with_zero_vectors(db_session, test_officer, model, no_llm=None, monkeypatch=None):
    from unittest.mock import AsyncMock, MagicMock
    from backend.services import rag
    m = model(fail=True)
    boom = MagicMock(); boom.astream = AsyncMock(side_effect=AssertionError("LLM used"))
    boom.ainvoke = AsyncMock(side_effect=AssertionError("LLM used"))
    old = rag.llm; rag.llm = boom
    try:
        sid, data, _ = await _upload(db_session, test_officer, _doc(2500))
        res = await H.display_all(db_session, test_officer, sid)
        assert res and "indexing" not in res[0].get("response", "")[:0]
        assert (await st.indexing_status(db_session, data["document_id"]))["embedded"] == 0
        from backend.services.chatbot.orchestrator import process_chat
        rep = await process_chat("Repeat the last part.", sid, test_officer, db_session, chat_history=[])
        assert rep["response"].strip()
    finally:
        rag.llm = old


@pytest.mark.asyncio
async def test_targeted_retrieval_lexical_while_pending_and_after_indexing(db_session, test_officer, model):
    model(fail=True)
    raw = ("Introduction\n\nThe quarterly zebracrossing audit found 7 defects in ward 102.\n\n"
           + "filler text about other things " * 80)
    p = H._tmp_txt(raw.encode())
    sid, data, bt = await _upload(db_session, test_officer, p)
    ev = await st.retrieve_evidence(db_session, test_officer.officer_id, sid, [data["document_id"]],
                                    "how many defects did the zebracrossing audit find")
    assert ev and "zebracrossing" in ev[0].content                         # lexical fallback, zero vectors
    model(); await st.index_document_background(AsyncSessionLocal, data["document_id"])
    ev2 = await st.retrieve_evidence(db_session, test_officer.officer_id, sid, [data["document_id"]],
                                     "how many defects did the zebracrossing audit find")
    assert ev2 and "zebracrossing" in ev2[0].content


# ── concurrent uploads ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_concurrent_uploads_are_independent_and_bounded(db_session, test_officer, model, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_INDEX_MAX_CONCURRENT_DOCS", 1)
    st._index_sem = None
    m = model(delay=0.1)
    docs = []
    for k in range(3):
        sid, data, _ = await _upload(db_session, test_officer,
                                     H._tmp_txt((f"UNIQUE_MARK_{k} " + "lorem ipsum dolor " * 300).encode()))
        docs.append((sid, data))
    await asyncio.gather(*[st.index_document_background(AsyncSessionLocal, d["document_id"]) for _, d in docs])
    for k, (sid, d) in enumerate(docs):
        total, emb_n, distinct = await _vectors(db_session, d["document_id"])
        assert total == emb_n == distinct == d["chunks"]
        txt = (await db_session.execute(st.select(st.AttachmentChunk.content)
               .where(st.AttachmentChunk.document_id == d["document_id"]))).scalars().all()
        assert all(f"UNIQUE_MARK_{j}" not in c for c in txt for j in range(3) if j != k)
    st._index_sem = None


def test_frontend_indexing_poll_logic():
    import shutil, subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    r = subprocess.run([node, str(Path(__file__).parents[1] / "frontend" / "test_indexing_poll.js")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "PASS" in r.stdout, r.stdout + r.stderr


def test_upload_code_path_does_not_embed():
    """Structural guard: save_document must not call the embedding service (P3.6.5)."""
    import inspect
    src = inspect.getsource(st.save_document)
    assert "_embed_chunks" not in src and "embed" not in src.replace("embedding=None", "")
