"""Persistent storage, authorization and evidence retrieval for chat attachments.

An attachment used to live in a dict in the worker process: it vanished on
restart, it was keyed by a client-supplied session id, and the whole of it was
pasted into the prompt. This module replaces that with three PostgreSQL tables
(`chat_attachments`, `attachment_chunks`, `attachment_rows`) and a retrieval
step, so an answer is built from the few chunks that bear on the question and
each one still knows where it came from.

Three boundaries are load-bearing:

1. **The officer comes from the JWT, never from the request body.** Every
   function here takes an `officer_id` the caller derived from
   `get_current_officer()`, and every statement filters on it *and* on the
   session. A `document_id` from the client is a lookup key, never a grant --
   one belonging to another officer resolves to "not found", exactly as a
   made-up id does.
2. **Private attachments are not in `knowledge_embeddings`.** That table holds
   the shared SIS policy corpus every officer may read. An officer's uploaded
   file lives in its own tables and is never returned by
   `pgvector_store.similarity_search()`.
3. **Retention is explicit.** Rows carry `expires_at` and a sweep removes what
   is past it, so a restart loses nothing that has not expired -- the failure
   mode the in-memory store had.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import delete, func, select, text as sql_text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.models import (AttachmentChunk, AttachmentRow, ChatAttachment,
                            ChatSession)
from backend.services import doc_extract
from backend.services.doc_extract import (ExtractedDocument, Segment,
                                          citation_label)
from backend.utils.logger import get_logger

logger = get_logger(__name__)


class AttachmentAccessError(Exception):
    """The officer may not touch this session or document."""


# ─────────────────────────────────────────────────────────────────────────────
# Evidence
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Evidence:
    """One retrieved chunk, with the citation rendered from its stored location."""
    document_id: str
    filename: str
    chunk_index: int
    content: str
    citation: str
    location: Dict[str, Any]
    score: float = 0.0
    lexical: float = 0.0
    vector: Optional[float] = None


# ─────────────────────────────────────────────────────────────────────────────
# Raw-file storage — server-generated names, outside any served directory
# ─────────────────────────────────────────────────────────────────────────────

def storage_dir() -> Path:
    d = Path(settings.UPLOAD_STORAGE_DIR)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:      # Windows / mounted filesystems
        pass
    return d


def _write_raw(raw: bytes, ext: str) -> Optional[str]:
    """Persist the original bytes under a name the client had no part in."""
    if not settings.UPLOAD_STORE_RAW_FILES:
        return None
    safe_ext = ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext or "") else ".bin"
    stored = f"{uuid.uuid4().hex}{safe_ext}"
    path = storage_dir() / stored
    with open(path, "wb") as fh:
        fh.write(raw)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return stored


def _remove_raw(stored_name: Optional[str]) -> None:
    if not stored_name:
        return
    # Defence in depth: the name is server-generated, and it is still resolved
    # inside the storage directory rather than joined blindly.
    candidate = (storage_dir() / os.path.basename(stored_name)).resolve()
    if candidate.parent != storage_dir().resolve():
        return
    try:
        candidate.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"attachment raw file not removed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Authorization
# ─────────────────────────────────────────────────────────────────────────────

def _as_uuid(value: Any) -> Optional[uuid.UUID]:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


async def verify_session(db: AsyncSession, session_id: Any,
                         officer_id: Any) -> ChatSession:
    """Confirm the chat session exists and belongs to this officer."""
    sid, oid = _as_uuid(session_id), _as_uuid(officer_id)
    if sid is None or oid is None:
        raise AttachmentAccessError("Invalid session or officer identifier.")
    row = (await db.execute(
        select(ChatSession).where(ChatSession.id == sid))).scalar_one_or_none()
    if row is None:
        raise AttachmentAccessError("Chat session not found.")
    if row.officer_id != oid:
        # Deliberately the same wording an unknown session gets: whether a
        # session exists is not something another officer gets to learn.
        raise AttachmentAccessError("Chat session not found.")
    return row


# ─────────────────────────────────────────────────────────────────────────────
# Chunking
# ─────────────────────────────────────────────────────────────────────────────

def _merge_location(a: Dict[str, Any], b: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Combine two adjacent locations of the same kind, or None if they can't be."""
    if a.get("kind") != b.get("kind"):
        return None
    kind = a.get("kind")
    if kind == "page":
        # Deliberately never merged. "order.pdf, pages 1-3" on a three-page
        # order is a citation that points at the whole document, which is the
        # same as not citing anything; a short page keeps its own chunk.
        return None
    if kind in ("paragraphs", "rows", "lines"):
        first = a.get("start")
        last = b.get("end") or b.get("start")
        if first is None or last is None or last < first:
            return None
        return {"kind": kind, "start": first, "end": last}
    return None            # tables are never merged: "table 2" must stay exact


_SENTENCE_END_RE = re.compile(r"[.!?।](?=\s)")


def _safe_cut(body: str, floor: int, end: int) -> int:
    """Where to end a chunk that would run to `end`: the latest paragraph break in [floor, end),
    else line break, else sentence end, else whitespace; `end` itself if the window holds none
    (one unbroken token longer than the window is cut, as before)."""
    p = body.rfind("\n\n", floor, end)
    if p >= 0:
        return p
    p = body.rfind("\n", floor, end)
    if p >= 0:
        return p
    last = -1
    for m in _SENTENCE_END_RE.finditer(body, floor, end):
        last = m.end()
    if last > 0:
        return last
    p = body.rfind(" ", floor, end)
    return p if p >= 0 else end


def build_chunks(filename: str, segments: Sequence[Segment],
                 chunk_chars: Optional[int] = None,
                 overlap: Optional[int] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """Turn located segments into (text, location) chunks.

    Adjacent segments of the same kind are merged while they fit, so a short
    page does not become its own chunk; a long one is split, every piece
    keeping that page's location. A citation is therefore always at least as
    precise as the text it labels.
    """
    size = chunk_chars or settings.UPLOAD_CHUNK_CHARS
    lap = overlap if overlap is not None else settings.UPLOAD_CHUNK_OVERLAP
    out: List[Tuple[str, Dict[str, Any]]] = []
    pending_text = ""
    pending_loc: Optional[Dict[str, Any]] = None

    def flush():
        nonlocal pending_text, pending_loc
        if pending_text.strip() and pending_loc is not None:
            out.append((pending_text.strip(), pending_loc))
        pending_text, pending_loc = "", None

    for seg in segments:
        body = (seg.text or "").strip()
        if not body:
            continue
        if len(body) > size:
            flush()
            start = 0
            while start < len(body):
                end = min(start + size, len(body))
                if end < len(body):
                    # Cut at a line end, else a space, in the last 40% of the window, so a word is
                    # never split between two chunks (the full-text display must show every word whole).
                    cut = _safe_cut(body, start + int(size * 0.6), end)
                    if cut > start:
                        end = cut
                piece = body[start:end]
                out.append((piece.strip(), dict(seg.location)))
                if end >= len(body):
                    break
                nxt = max(start + 1, end - lap)
                ws = min((i for i in (body.find(" ", nxt, end), body.find("\n", nxt, end)) if i >= 0),
                         default=-1)
                start = ws + 1 if ws >= 0 else nxt          # the overlap starts on a word boundary
            continue
        if pending_loc is None:
            pending_text, pending_loc = body, dict(seg.location)
            continue
        merged = _merge_location(pending_loc, seg.location)
        if merged is not None and len(pending_text) + len(body) + 1 <= size:
            pending_text = f"{pending_text}\n{body}"
            pending_loc = merged
        else:
            flush()
            pending_text, pending_loc = body, dict(seg.location)
    flush()
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Persisting an upload
# ─────────────────────────────────────────────────────────────────────────────

async def _embed_chunks(texts: Sequence[str]) -> List[Optional[List[float]]]:
    """Embed chunk texts, or return Nones. No longer called by `save_document` (P3.6.5: upload never waits for
    Ollama; see `index_document_background`). Kept for callers/tests that patch it."""
    if not settings.UPLOAD_EMBEDDINGS_ENABLED or not texts:
        return [None] * len(texts)
    try:
        from backend.services.embeddings import batch_embed
        vectors = await asyncio.to_thread(batch_embed, list(texts))
        if len(vectors) != len(texts):
            return [None] * len(texts)
        return list(vectors)
    except Exception as e:
        logger.warning(f"attachment embeddings unavailable, using lexical retrieval only: {e}")
        return [None] * len(texts)


async def _find_and_renew_active_match(db: AsyncSession, oid, sid, digest: str, now) -> Optional[ChatAttachment]:
    """The officer's own active upload of these exact bytes in this session,
    if one exists -- its expiry renewed. Shared by the ordinary pre-check in
    `save_document` and by the race-recovery path below it: both are "found
    a match, so reuse it" and must behave identically.
    """
    existing = (await db.execute(
        select(ChatAttachment).where(
            ChatAttachment.officer_id == oid, ChatAttachment.session_id == sid,
            ChatAttachment.content_hash == digest,
            ChatAttachment.is_active.is_(True), ChatAttachment.expires_at > now)
        .order_by(ChatAttachment.created_at.desc()).limit(1))).scalar_one_or_none()
    if existing is None:
        return None
    existing.expires_at = now + timedelta(minutes=settings.UPLOAD_RETENTION_MINUTES)
    await db.commit()
    await db.refresh(existing)
    return existing


async def save_document(
    db: AsyncSession,
    officer_id: Any,
    session_id: Any,
    filename: str,
    ext: str,
    mime_type: str,
    raw: bytes,
    extracted: ExtractedDocument,
) -> ChatAttachment:
    """Persist one uploaded file, its chunks and (for CSV) its rows.

    The caller has already verified the session belongs to the officer and that
    the bytes match the extension.
    """
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    if oid is None or sid is None:
        raise AttachmentAccessError("Invalid session or officer identifier.")

    now = datetime.now(timezone.utc)
    digest = hashlib.sha256(raw).hexdigest()
    # The same bytes uploaded again in the same chat are the same document: reuse
    # it (and renew its window) instead of creating a second copy the officer would
    # then be asked to choose between. Scoped to officer + session, never global.
    existing = await _find_and_renew_active_match(db, oid, sid, digest, now)
    if existing is not None:
        logger.info("chat attachment re-uploaded; reusing existing document")
        return existing

    stored_name = _write_raw(raw, ext)
    # From here on, any failure must take the just-written raw file down with
    # it -- a DB row that never committed must never leave an orphaned file
    # on disk with nothing in PostgreSQL pointing at it, or referencing it,
    # or ever cleaning it up (see `_sweep_orphan_raw_files`, which catches
    # whatever this still misses, e.g. a process killed mid-write).
    # Folded into the existing `status_detail` text column rather than a new
    # one: truncation is a fact worth persisting (the officer re-opening this
    # session later, or the attachment panel listing it, should see it was
    # trimmed), but it is a short note, not structured data that anything
    # queries on -- a new boolean column would be the second schema change
    # this pass, for something a sentence already covers.
    _detail = extracted.detail or ""
    if extracted.truncated:
        _trim_note = "This upload was trimmed to the character limit; the tail of the document was not read."
        _detail = f"{_detail} {_trim_note}".strip() if _detail else _trim_note
    try:
        doc = ChatAttachment(
            officer_id=oid,
            session_id=sid,
            filename=filename,
            stored_name=stored_name,
            file_ext=ext,
            mime_type=(mime_type or "")[:120],
            byte_size=len(raw),
            content_hash=hashlib.sha256(raw).hexdigest(),
            extraction_status=extracted.status,
            status_detail=_detail or None,
            char_count=extracted.char_count,
            page_count=extracted.page_count,
            csv_headers=extracted.csv_headers,
            csv_row_count=len(extracted.csv_rows) if extracted.csv_rows is not None else None,
            is_active=(extracted.status == doc_extract.STATUS_OK),
            expires_at=now + timedelta(minutes=settings.UPLOAD_RETENTION_MINUTES),
        )
        db.add(doc)
        await db.flush()      # assigns doc.id

        if extracted.status == doc_extract.STATUS_OK:
            chunks = build_chunks(filename, extracted.segments)
            # P3.6.5: vectors are NOT computed here. The upload returns as soon as the text is stored; the
            # NULL-vector chunks are the persistent pending work that background indexing (and the sweep) picks up.
            for i, (body, location) in enumerate(chunks):
                db.add(AttachmentChunk(
                    document_id=doc.id,
                    officer_id=oid,
                    session_id=sid,
                    chunk_index=i,
                    content=body,
                    content_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    char_count=len(body),
                    location=location,
                    citation=citation_label(filename, location) or filename,
                    embedding=None,
                ))
            doc.chunk_count = len(chunks)

            if extracted.csv_rows is not None:
                for n, row in enumerate(extracted.csv_rows, start=1):
                    db.add(AttachmentRow(document_id=doc.id, officer_id=oid,
                                         session_id=sid, row_number=n, data=row))

        await db.flush()
        retired = await _retire_surplus(db, oid, sid, keep_id=doc.id)
        await db.commit()
    except IntegrityError:
        # Two uploads of the identical bytes, same officer and session, raced
        # the read-then-write "is there already an active copy?" check above
        # and both reached here before either committed. `uq_attachment_active_dedupe`
        # (a partial unique index, active rows only -- see models.py and
        # backend/sample_db/migrate_attachment_unique_index.py) is what makes
        # this raise instead of silently committing a duplicate: exactly one
        # of the two INSERTs wins, and this is the LOSING side's recovery --
        # roll back, discard the raw file this side wrote (it lost the race,
        # so nothing may ever reference it), and return the WINNING side's
        # row instead, renewed, the same as an ordinary re-upload reuse.
        await db.rollback()
        _remove_raw(stored_name)
        winner = await _find_and_renew_active_match(db, oid, sid, digest, now)
        if winner is not None:
            logger.info("chat attachment upload raced a concurrent identical "
                        "upload; returning the winning side's document")
            return winner
        # The unique-violation row vanished between the rollback and this
        # re-query (e.g. it expired in that instant) -- genuinely
        # exceptional, not a case to paper over with an invented document.
        raise
    except Exception:
        await db.rollback()
        _remove_raw(stored_name)
        raise
    await db.refresh(doc)
    # Not a column -- a transient note for the upload endpoint to tell the
    # officer which file(s) just aged out of this session's memory. Silently
    # dropping the oldest file past the session cap read as the assistant
    # losing track of it for no reason the officer could see.
    doc.retired_filenames = retired
    # Content is never logged — only what the file is and how much of it there is.
    logger.info(
        "chat attachment stored",
        document_id=str(doc.id), ext=ext, bytes=len(raw),
        status=doc.extraction_status, chunks=doc.chunk_count,
        csv_rows=doc.csv_row_count,
    )
    return doc


async def _retire_surplus(db: AsyncSession, officer_id: uuid.UUID,
                          session_id: uuid.UUID, keep_id: uuid.UUID) -> List[str]:
    """Keep only the newest N attachments answerable in a session.

    Returns the filenames retired, so the caller can tell the officer their
    oldest file just stopped being answerable -- a file dropping out of
    `active_documents()` with no explanation reads as the assistant having
    forgotten it, not as "the session only holds 5 at a time".
    """
    limit = max(1, settings.UPLOAD_MAX_DOCS_PER_SESSION)
    rows = (await db.execute(
        select(ChatAttachment)
        .where(ChatAttachment.officer_id == officer_id,
               ChatAttachment.session_id == session_id,
               ChatAttachment.is_active.is_(True))
        .order_by(ChatAttachment.created_at.desc(), ChatAttachment.id)
    )).scalars().all()
    retired = []
    for extra in rows[limit:]:
        if extra.id != keep_id:
            extra.is_active = False
            retired.append(extra.filename)
    return retired


# ─────────────────────────────────────────────────────────────────────────────
# Reading back
# ─────────────────────────────────────────────────────────────────────────────

async def active_documents(db: AsyncSession, officer_id: Any,
                           session_id: Any) -> List[ChatAttachment]:
    """The attachments this officer may currently be answered from, newest first."""
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    if oid is None or sid is None:
        return []
    now = datetime.now(timezone.utc)
    rows = (await db.execute(
        select(ChatAttachment)
        .where(ChatAttachment.officer_id == oid,
               ChatAttachment.session_id == sid,
               ChatAttachment.is_active.is_(True),
               ChatAttachment.extraction_status == doc_extract.STATUS_OK,
               ChatAttachment.expires_at > now)
        .order_by(ChatAttachment.created_at.desc())
    )).scalars().all()
    return list(rows)


# How far back the attachment-management panel looks for a RETIRED/EXPIRED
# row still worth showing the officer (with a re-upload action) rather than
# letting it vanish from the list with no explanation. Independent of
# UPLOAD_RETENTION_MINUTES -- a file that expired 10 minutes ago is still
# worth showing as "expired"; one from last week is not worth cluttering
# the panel with.
RECENT_ATTACHMENT_WINDOW_HOURS = 24


async def recent_documents(db: AsyncSession, officer_id: Any,
                           session_id: Any) -> List[ChatAttachment]:
    """Every attachment from this session worth showing in the attachment
    panel: active, expired, retired (bumped past the session's file limit)
    or failed -- not just the currently-answerable ones `active_documents()`
    returns. Deleted rows are gone from the table entirely by design (a
    delete is final), so they are never in this list either.
    """
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    if oid is None or sid is None:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=RECENT_ATTACHMENT_WINDOW_HOURS)
    rows = (await db.execute(
        select(ChatAttachment)
        .where(ChatAttachment.officer_id == oid,
               ChatAttachment.session_id == sid,
               ChatAttachment.created_at >= cutoff)
        .order_by(ChatAttachment.created_at.desc())
    )).scalars().all()
    return list(rows)


async def get_document(db: AsyncSession, officer_id: Any, session_id: Any,
                       document_id: Any) -> Optional[ChatAttachment]:
    """Fetch one attachment, scoped to its owner and session. None if not theirs."""
    oid, sid, did = _as_uuid(officer_id), _as_uuid(session_id), _as_uuid(document_id)
    if oid is None or sid is None or did is None:
        return None
    return (await db.execute(
        select(ChatAttachment).where(ChatAttachment.id == did,
                                     ChatAttachment.officer_id == oid,
                                     ChatAttachment.session_id == sid)
    )).scalar_one_or_none()


async def csv_data(db: AsyncSession, doc: ChatAttachment
                   ) -> Tuple[List[str], List[Dict[str, str]]]:
    """Headers and rows of a stored CSV, in file order."""
    headers = list(doc.csv_headers or [])
    rows = (await db.execute(
        select(AttachmentRow.data)
        .where(AttachmentRow.document_id == doc.id)
        .order_by(AttachmentRow.row_number)
    )).scalars().all()
    return headers, [dict(r) for r in rows]


async def preview_text(db: AsyncSession, doc: ChatAttachment) -> str:
    """The document's stored chunks, in file order, joined back into one
    readable block -- the same text an answer would be grounded in, not a
    re-extraction. A chunk boundary (UPLOAD_CHUNK_CHARS) can fall mid-word,
    so this is "what the assistant can see", not a byte-exact copy of the
    original file."""
    chunks = (await db.execute(
        select(AttachmentChunk.content)
        .where(AttachmentChunk.document_id == doc.id)
        .order_by(AttachmentChunk.chunk_index)
    )).scalars().all()
    return "\n\n".join(chunks)


async def delete_document(db: AsyncSession, officer_id: Any, session_id: Any,
                          document_id: Any) -> bool:
    doc = await get_document(db, officer_id, session_id, document_id)
    if doc is None:
        return False
    stored = doc.stored_name
    await db.execute(delete(ChatAttachment).where(ChatAttachment.id == doc.id))
    await db.commit()
    _remove_raw(stored)
    logger.info("chat attachment deleted", document_id=str(document_id))
    return True


async def cleanup_expired(db: AsyncSession) -> int:
    """Drop attachments past their retention window. Safe to run at any time."""
    now = datetime.now(timezone.utc)
    stale = (await db.execute(
        select(ChatAttachment.id, ChatAttachment.stored_name)
        .where(ChatAttachment.expires_at <= now)
    )).all()
    if not stale:
        return 0
    ids = [row[0] for row in stale]
    await db.execute(delete(ChatAttachment).where(ChatAttachment.id.in_(ids)))
    await db.commit()
    for _, stored in stale:
        _remove_raw(stored)
    logger.info(f"chat attachments expired and removed: {len(ids)}")
    return len(ids)


# ── Vector indexing state (P3.6.4) ───────────────────────────────────────────
# Extraction and vector indexing are two separate facts. An upload's text chunks are committed with the upload;
# a chunk's vector is NULL when the embedding service was unavailable at that moment. The state is DERIVED
# from the rows (chunks with / without a vector), so it can never go stale or claim "indexed" while a vector
# is missing. Retrieval keeps working meanwhile: the evidence floor is lexical and needs no vector.
_MAX_RESUME_ATTEMPTS = 20          # per document, per process; the retention window (15 min) bounds it too
_resume_attempts: Dict[str, int] = {}


_indexing_now: set = set()          # documents being embedded in THIS process (the DB stays the source of truth)
_index_sem: Optional[asyncio.Semaphore] = None


def _sem() -> asyncio.Semaphore:
    global _index_sem
    if _index_sem is None:
        _index_sem = asyncio.Semaphore(max(1, settings.UPLOAD_INDEX_MAX_CONCURRENT_DOCS))
    return _index_sem


async def indexing_status(db: AsyncSession, doc_id: Any) -> Dict[str, Any]:
    """{"state"/"status": indexed | in_progress | pending | partial | failed | disabled | not_applicable, counts}.

    Derived from the rows (chunks with / without a vector); "in_progress" and "failed" add this process's view of
    a running job / an exhausted retry budget, and fall back to pending/partial after a restart (the sweep resumes)."""
    doc_id = _as_uuid(doc_id) or doc_id
    total, embedded = (await db.execute(
        select(func.count(AttachmentChunk.id), func.count(AttachmentChunk.embedding))
        .where(AttachmentChunk.document_id == doc_id))).one()
    pending = total - embedded
    key = str(doc_id)
    if total == 0:
        state = "not_applicable"
    elif pending == 0:
        state = "indexed"
    elif not settings.UPLOAD_EMBEDDINGS_ENABLED:
        state = "disabled"
    elif key in _indexing_now:
        state = "in_progress"
    elif _resume_attempts.get(key, 0) >= _MAX_RESUME_ATTEMPTS:
        state = "failed"
    else:
        state = "pending" if embedded == 0 else "partial"
    return {"state": state, "status": state, "chunks": int(total), "embedded": int(embedded), "pending": int(pending)}


async def resume_indexing(db: AsyncSession, doc_id: Any, *, max_attempts: int = 1,
                          batch_size: Optional[int] = None) -> Dict[str, Any]:
    """Embed the chunks of one attachment that still have no vector, and only those.

    Idempotent and duplicate-free by construction: it UPDATEs existing chunk rows (never inserts) and only
    where the vector is still NULL, so two concurrent resumes (even from two processes) or a repeat after success
    change nothing. In-process, a second caller for the same document returns at once (`skipped`). Each batch
    commits on its own, so partial progress survives a failure or a shutdown; a cancelled run leaves the rest NULL.
    Transient failures follow the bounded batch policy (`max_attempts`); a permanent failure stops retrying."""
    from backend.services import embeddings as emb
    doc_id = _as_uuid(doc_id) or doc_id
    key = str(doc_id)
    if key in _indexing_now:                       # check-and-claim with no await between them (one event loop)
        st = await indexing_status(db, doc_id)
        st.update({"resumed": 0, "error": None, "skipped": True})
        return st
    _indexing_now.add(key)
    resumed, error = 0, None
    try:
        doc = await db.get(ChatAttachment, doc_id)
        if doc is None or not doc.is_active or doc.expires_at <= datetime.now(timezone.utc):
            return {"state": "gone", "status": "gone", "chunks": 0, "embedded": 0, "pending": 0, "resumed": 0}
        bs = max(1, batch_size or settings.EMBED_BATCH_SIZE)
        while True:
            rows = (await db.execute(
                select(AttachmentChunk.id, AttachmentChunk.content)
                .where(AttachmentChunk.document_id == doc_id, AttachmentChunk.embedding.is_(None))
                .order_by(AttachmentChunk.chunk_index).limit(bs))).all()
            if not rows:
                break
            try:
                vectors = await emb.embed_batch_async([r[1] for r in rows], max_attempts=max_attempts)
            except emb.EmbeddingRetriesExhausted:
                error = "embedding service unavailable"
                _resume_attempts[key] = _resume_attempts.get(key, 0) + 1
                break
            except Exception as exc:
                error = f"permanent: {type(exc).__name__}"
                _resume_attempts[key] = _MAX_RESUME_ATTEMPTS      # retrying cannot help
                break
            for (cid, _), vec in zip(rows, vectors):
                await db.execute(update(AttachmentChunk)
                                 .where(AttachmentChunk.id == cid, AttachmentChunk.embedding.is_(None))
                                 .values(embedding=vec))
            await db.commit()
            resumed += len(rows)
    finally:
        _indexing_now.discard(key)
    status = await indexing_status(db, doc_id)
    status.update({"resumed": resumed, "error": error})
    if status["state"] == "indexed":
        _resume_attempts.pop(key, None)
        if resumed:
            logger.info("attachment_indexing_completed", document_id=key, chunks=resumed)
    return status


async def index_document_background(session_factory, doc_id: Any) -> None:
    """Background indexing of one just-uploaded document (scheduled by the upload endpoint after its response).

    Own DB session, bounded concurrency (`UPLOAD_INDEX_MAX_CONCURRENT_DOCS`), the bounded batch retry policy.
    Never raises: whatever it does not finish stays NULL-vectored and is picked up by the sweep."""
    if not settings.UPLOAD_EMBEDDINGS_ENABLED:
        return
    try:
        async with _sem():
            async with session_factory() as db:
                await resume_indexing(db, doc_id, max_attempts=settings.EMBED_BATCH_MAX_ATTEMPTS)
    except asyncio.CancelledError:
        logger.info("attachment_indexing_interrupted", document_id=str(doc_id))
        raise
    except Exception as exc:
        logger.warning("attachment_indexing_background_failed", document_id=str(doc_id), error=type(exc).__name__, exc_info=True)


async def resume_pending_indexing(session_factory, max_docs: int = 3) -> int:
    """One sweep: resume indexing for up to `max_docs` live attachments that have unindexed chunks. Skipped while
    the interactive fast-fail window is open (the service is known to be down); returns documents completed."""
    from backend.services import embeddings as emb
    if not settings.UPLOAD_EMBEDDINGS_ENABLED or emb.window_open():
        return 0
    async with session_factory() as db:
        ids = [r[0] for r in (await db.execute(
            select(AttachmentChunk.document_id).join(ChatAttachment, ChatAttachment.id == AttachmentChunk.document_id)
            .where(AttachmentChunk.embedding.is_(None), ChatAttachment.is_active.is_(True),
                   ChatAttachment.expires_at > datetime.now(timezone.utc))
            .distinct().limit(max_docs))).all()]
        done = 0
        for doc_id in ids:
            n = _resume_attempts.get(str(doc_id), 0)
            if n >= _MAX_RESUME_ATTEMPTS:
                continue
            if (await resume_indexing(db, doc_id)).get("state") == "indexed":
                done += 1
        return done


async def cleanup_forever(session_factory) -> None:
    """Sweep expired attachments on a timer, so retention holds without an upload."""
    import asyncio
    while True:
        await asyncio.sleep(settings.UPLOAD_SWEEP_INTERVAL_SECONDS)
        try:
            async with session_factory() as db:
                await cleanup_expired(db)
                await sweep_orphan_raw_files(db)
            await resume_pending_indexing(session_factory)
        except Exception as exc:
            logger.warning(f"attachment sweep failed: {exc}")


# A raw file old enough that no in-flight upload transaction could still be
# writing it, but young enough that it is worth telling apart from "has
# always been orphaned" in the log. Deliberately well past any realistic
# extraction time (UPLOAD_EXTRACTION_TIMEOUT_SECONDS is tens of seconds).
_ORPHAN_RAW_FILE_GRACE_SECONDS = 600


async def sweep_orphan_raw_files(db: AsyncSession) -> int:
    """Remove raw files on disk that no `ChatAttachment` row references.

    Closes the gap `save_document`'s own try/except cannot: a process killed
    between writing the raw file and committing the row (power loss, OOM
    kill, a worker restart mid-request) leaves a file with no DB row ever
    pointing at it, and nothing else would ever come back to remove it --
    unlike a row with no file, which an officer's own re-query would at
    least surface as a readable-but-missing attachment. Skips anything
    written in the last `_ORPHAN_RAW_FILE_GRACE_SECONDS`, so a file whose
    insert simply has not committed YET in a concurrent, still-running
    upload is never mistaken for an orphan and deleted out from under it.

    Safe to run from multiple API workers / processes at once: each file is
    independently checked against the DB and removed with the same
    `missing_ok=True` unlink `_remove_raw` already uses, so two workers
    racing on the same stale file is a harmless double-delete, not an error.
    """
    if not settings.UPLOAD_STORE_RAW_FILES:
        return 0
    d = storage_dir()
    try:
        on_disk = {p.name: p for p in d.iterdir() if p.is_file()}
    except OSError as e:
        logger.warning(f"orphan raw-file sweep could not list storage dir: {e}")
        return 0
    if not on_disk:
        return 0
    referenced = set((await db.execute(
        select(ChatAttachment.stored_name)
        .where(ChatAttachment.stored_name.in_(list(on_disk.keys())))
    )).scalars().all())
    now = time.time()
    removed = 0
    for name, path in on_disk.items():
        if name in referenced:
            continue
        try:
            if now - path.stat().st_mtime < _ORPHAN_RAW_FILE_GRACE_SECONDS:
                continue
        except OSError:
            continue
        _remove_raw(name)
        removed += 1
    if removed:
        logger.info(f"orphan raw attachment file(s) removed: {removed}")
    return removed


# ─────────────────────────────────────────────────────────────────────────────
# Retrieval
# ─────────────────────────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"[0-9A-Za-z஀-௿/_-]+", re.UNICODE)

_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "of", "in",
    "on", "at", "to", "for", "from", "by", "with", "and", "or", "it", "its",
    "this", "that", "these", "those", "what", "which", "who", "whom", "when",
    "where", "why", "how", "do", "does", "did", "can", "could", "should",
    "would", "my", "me", "i", "you", "your", "we", "us", "there", "here",
    "any", "all", "please", "tell", "show", "give", "about", "file", "doc",
    "document", "uploaded", "upload", "attached", "attachment", "pdf", "csv",
    "txt", "docx",
}

# The frame of a question about a person or a list, not its subject. "What projects has she
# worked on?" carried four content words (projects, has, she, worked) against a resume that
# says "PROJECTS": one of four is under the 0.4 floor, and the officer was told the document
# did not mention projects. These words say who/how, never what, so they are not evidence.
_FRAME_WORDS = {
    "she", "he", "her", "hers", "his", "him", "they", "them", "their", "theirs", "our",
    "has", "have", "had", "am", "will", "shall", "may", "might", "must", "also", "more",
    "one", "ones", "list", "listed", "mention", "mentioned", "mentions", "describe",
    "explain", "summarize", "summarise", "summary", "involved", "involving", "used",
}

_ENGLISH_WORD_RE = re.compile(r"^[a-z]+$")


def _word_forms(token: str) -> Set[str]:
    """The token and its stem: "projects"/"project", "worked"/"work", "technologies"/"technolog".

    `_present` matches an alternative as a word PREFIX, so a stem reaches every inflection of
    the word in the document ("technolog" finds "technology" and "technologies"). Only English
    words, and never a stem under four letters ("used" -> "us" would match "user", "usual").
    """
    forms = {token}
    if not _ENGLISH_WORD_RE.match(token):
        return forms
    for suffix in ("ies", "es", "s", "ed", "ing"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            forms.add(token[:-len(suffix)])
    return forms


# Tamil interrogatives and auxiliaries. An officer asking "எப்போது ஒப்புதல்
# அளிக்கப்பட்டது?" is asking one thing — "approved" — and the other two words
# are grammar. Counting them as unmatched content words dragged a perfectly
# answerable question below the evidence floor.
_TA_STOPWORDS = {
    "எப்போது", "எப்பொழுது", "என்ன", "யார்", "யாரு", "எங்கே", "எங்கு", "எது",
    "எத்தனை", "எவ்வளவு", "ஏன்", "எப்படி", "உள்ளது", "இருக்கு", "இருக்கிறது",
    "சொல்", "சொல்லுங்கள்", "கூறு", "தயவு", "செய்து", "பற்றி", "இதில்", "அதில்",
    "enna", "eppo", "eppadi", "yaaru", "yaar", "edhu", "evlo", "evvalavu",
    "irukku", "irukkum", "panna", "pannunga", "pannaanga", "solunga", "sollu",
    # Bare case markers. "order_A.txt இல் கட்டணம் எவ்வளவு?" left "இல்" ("in")
    # standing as a content word of its own, which no English order copy can
    # ever carry -- grammar counted against the evidence.
    "இல்", "இல", "ல்", "ஐ", "க்கு", "ஆல்", "ஓடு", "உடன்", "இன்", "அது", "இது",
    "la", "ku", "oda", "kku",
}
# Passive / participle tails: a Tamil token ending in one of these is a verb
# form, not the thing being asked about.
_TA_SUFFIX_STOP = ("ப்பட்டது", "ப்பட்ட", "க்கப்பட்டது", "கிறது", "ஆகியுள்ளது")

# Domain equivalences, so a question in one script can find evidence written in
# the other. Keys are matched as a prefix of the officer's word (Tamil
# agglutinates, so "ஒப்புதலுக்கு" must still reach "ஒப்புத"); values are the
# words the document may be using instead. Kept small and domain-specific —
# this is a lookup table for SIS vocabulary, not a translator.
_ALIASES: Dict[str, Tuple[str, ...]] = {
    "ஒப்புத": ("approved", "approve", "approval", "ஒப்புதல்"),
    "நிராகரி": ("rejected", "reject", "rejection", "நிராகரிப்பு"),
    "விண்ணப்பதாரர": ("applicant", "விண்ணப்பதாரர்"),
    "விண்ணப்ப": ("application", "விண்ணப்பம்"),
    "எண": ("number", "no", "எண்"),
    "தேதி": ("date", "dated", "தேதி"),
    "நாள": ("date", "day", "நாள்"),
    "சர்வே": ("survey", "சர்வே"),
    "நில அளவை": ("survey", "நில அளவை"),
    "கட்டண": ("fee", "amount", "கட்டணம்"),
    "தொகை": ("amount", "total", "தொகை"),
    "உரிமையாளர": ("owner", "உரிமையாளர்"),
    "வார்ட": ("ward", "வார்டு"),
    "நிலை": ("status", "நிலை"),
    "பட்டா": ("patta", "பட்டா"),
    "கள ஆய்வ": ("field visit", "inspection", "inspected", "கள ஆய்வு"),
    "ஆய்வ": ("inspection", "inspected", "ஆய்வு"),
    "பரப்ப": ("extent", "area", "பரப்பளவு"),
    "பெயர": ("name", "பெயர்"),
    "approve": ("approved", "approval", "ஒப்புதல்"),
    "reject": ("rejected", "rejection", "நிராகரிப்பு"),
    "fee": ("fee", "amount", "கட்டணம்"),
    "survey": ("survey", "சர்வே"),
    "applicant": ("applicant", "விண்ணப்பதாரர்"),
    "application": ("application", "விண்ணப்பம்"),
    "ward": ("ward", "வார்டு"),
    "status": ("status", "நிலை"),
    "owner": ("owner", "உரிமையாளர்"),
    "date": ("date", "தேதி"),
    # Not a cross-script pair like the rest of this table -- a plain English
    # hyphen-spelling variant. `_TOKEN_RE` keeps a hyphen as part of its
    # token (needed for codes like survey sub-numbers), so "subdivision" in
    # a question and "Sub-division" in a document tokenise to two different
    # strings and never matched at all (lexical score 0.0, even though the
    # document plainly says "Sub-division Number: 777/9") -- a real officer
    # question ("what subdivision number belongs to the first record?")
    # could not find evidence that is sitting right there.
    "subdivision": ("subdivision", "sub-division", "sub division"),
    "sub-division": ("subdivision", "sub-division", "sub division"),
}

_TAMIL_RE = re.compile(r"[஀-௿]")


def _tokens(text: str) -> List[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text or "")]


def _is_noise(token: str) -> bool:
    if token in _STOPWORDS or token in _FRAME_WORDS or token in _TA_STOPWORDS or len(token) < 2:
        return True
    if _TAMIL_RE.search(token) and token.endswith(_TA_SUFFIX_STOP):
        return True
    return False


def _term_groups(question: str) -> List[Tuple[str, ...]]:
    """The question's content words, each with the equivalents it may appear as."""
    groups: List[Tuple[str, ...]] = []
    seen: set = set()
    for t in _tokens(question):
        if _is_noise(t) or t in seen:
            continue
        seen.add(t)
        alts = _word_forms(t)
        for key, values in _ALIASES.items():
            if key in t or t.startswith(key):
                alts.update(values)
        groups.append(tuple(sorted(alts)))
    return groups


def _content_terms(question: str) -> List[str]:
    return [g[0] for g in _term_groups(question)]


def _present(alt: str, tokenised: str, raw: str) -> bool:
    if _TAMIL_RE.search(alt):
        # Tamil is matched as a substring, never with a word boundary: the
        # virama is not a word character, so \b finds boundaries mid-word.
        return alt in raw
    return re.search(rf"(?<![0-9a-z஀-௿]){re.escape(alt)}", tokenised) is not None


def strip_filenames(question: str, filenames: Sequence[str]) -> str:
    """Remove the given filenames (and their stems) from a question before it
    is scored against document content -- see the call site in
    `retrieve_evidence` for why."""
    out = question or ""
    for name in filenames:
        name = (name or "").strip()
        if not name:
            continue
        stem = name.rsplit(".", 1)[0]
        for token in {name, stem}:
            if len(token) >= 3:
                out = re.sub(re.escape(token), " ", out, flags=re.IGNORECASE)
    return out


# Words that name the SHAPE of a field rather than which field it is. They sit
# in almost every land record, so on their own they are not evidence that the
# thing asked about is present: "what is the aadhaar number in order_B.txt?"
# scored 0.5 -- over the 0.4 floor -- because "number" appears all over an
# order copy while "aadhaar" appears nowhere in it, and llama3.1:8b duly
# answered *"The Aadhaar number is 133280199887766"*, which is the CAN number
# relabelled. A question whose distinctive words are all absent has no
# evidence, whatever its generic words match.
_GENERIC_FIELD_TERMS = {
    "number", "numbers", "no", "nos", "name", "names", "date", "dates",
    "detail", "details", "value", "values", "code", "codes", "amount",
    "amounts", "id", "reference", "field", "record", "records", "entry",
    "information", "info", "data", "document", "documents", "file", "files",
    "எண்", "எண்கள்", "பெயர்", "தேதி", "விவரம்", "விவரங்கள்", "மதிப்பு",
    "குறியீடு", "தொகை", "ஆவணம்", "கோப்பு",
}


def _is_generic_field_term(term: str) -> bool:
    return term in _GENERIC_FIELD_TERMS


def lexical_score(question: str, content: str) -> float:
    """Share of the question's content words the chunk carries, plus a phrase bonus.

    Deterministic and dependency-free, which is why it — not the embedding — is
    the floor that decides whether evidence exists at all. An answer must not
    hinge on whether Ollama happened to be up. A word counts as carried if the
    chunk holds it or any of its `_ALIASES` equivalents, so an officer's Tamil
    question reaches an English order copy and the other way round.
    """
    groups = _term_groups(question)
    if not groups:
        return 0.0
    tokenised = " ".join(_tokens(content))
    raw = (content or "").lower()
    if not tokenised:
        return 0.0
    carried = [any(_present(a, tokenised, raw) for a in g) for g in groups]
    # The distinctive half of the question has to land somewhere. If every
    # term that says WHICH field was asked about is missing, the generic ones
    # ("number", "name", "date") cannot carry the chunk over the floor.
    # Genericness is a property of the GROUP, not of its alphabetically first
    # member: `_term_groups` sorts the alias set, so "கட்டணம்" arrives as
    # ('amount', 'fee', 'கட்டணம்') and judging it by "amount" alone would
    # classify a fee question as generic. A group is generic only if every
    # spelling of it is.
    specific = [i for i, g in enumerate(groups)
                if not all(_is_generic_field_term(a) for a in g)]
    if specific and not any(carried[i] for i in specific):
        return 0.0
    hits = sum(1 for c in carried if c)
    score = hits / len(groups)
    phrase = " ".join(g[0] for g in groups[:4])
    if phrase and phrase in tokenised:
        score = min(1.0, score + 0.15)
    return score


_QUERY_EMBED_CACHE: Dict[Tuple[str, str], List[float]] = {}
_QUERY_EMBED_CACHE_MAX = 32


async def _vector_distances(db: AsyncSession, question: str,
                            document_ids: Sequence[uuid.UUID]
                            ) -> Dict[Tuple[str, int], float]:
    """Cosine distance per chunk from pgvector, or {} when embeddings are unusable."""
    if not settings.UPLOAD_EMBEDDINGS_ENABLED or not document_ids or not (question or "").strip():
        return {}
    id_strs = [str(d) for d in document_ids]
    try:
        has_vecs = (await db.execute(sql_text("""
            SELECT 1 FROM attachment_chunks
            WHERE document_id = ANY(CAST(:ids AS uuid[]))
              AND embedding IS NOT NULL
            LIMIT 1
        """), {"ids": id_strs})).first()
        if not has_vecs:
            return {}
    except Exception as e:
        logger.warning(f"attachment vector precheck failed, lexical only: {e}")
        return {}

    cache_key = (question.strip(), settings.EMBEDDING_MODEL)
    vec = _QUERY_EMBED_CACHE.get(cache_key)
    if vec is None:
        try:
            from backend.services.embeddings import generate_embedding
            vec = await asyncio.to_thread(generate_embedding, question)
            if len(_QUERY_EMBED_CACHE) >= _QUERY_EMBED_CACHE_MAX:
                _QUERY_EMBED_CACHE.pop(next(iter(_QUERY_EMBED_CACHE)))
            _QUERY_EMBED_CACHE[cache_key] = vec
        except Exception as e:
            logger.info(f"attachment vector search skipped (no embedding): {e}")
            return {}
    try:
        rows = (await db.execute(sql_text("""
            SELECT document_id, chunk_index,
                   embedding <=> CAST(:vec AS vector) AS distance
            FROM attachment_chunks
            WHERE document_id = ANY(CAST(:ids AS uuid[]))
              AND embedding IS NOT NULL
        """), {"vec": "[" + ",".join(f"{v:.6f}" for v in vec) + "]",
               "ids": id_strs})).all()
    except Exception as e:
        logger.warning(f"attachment vector search failed, lexical only: {e}")
        return {}
    return {(str(r[0]), int(r[1])): float(r[2]) for r in rows}


async def document_chunks(
    db: AsyncSession,
    officer_id: Any,
    session_id: Any,
    document_ids: Sequence[Any],
    limit: Optional[int] = None,
) -> List[Evidence]:
    """Ordered chunks for active attachment(s), scoped identically to `retrieve_evidence`."""
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    dids = [d for d in (_as_uuid(x) for x in document_ids) if d is not None]
    if oid is None or sid is None or not dids:
        return []
    out: List[Evidence] = []
    for did in dids:
        stmt = (
            select(AttachmentChunk, ChatAttachment.filename)
            .join(ChatAttachment, ChatAttachment.id == AttachmentChunk.document_id)
            .where(AttachmentChunk.document_id == did,
                   AttachmentChunk.officer_id == oid,
                   AttachmentChunk.session_id == sid,
                   ChatAttachment.officer_id == oid,
                   ChatAttachment.session_id == sid,
                   ChatAttachment.is_active.is_(True))
            .order_by(AttachmentChunk.chunk_index)
        )
        if limit is not None:
            stmt = stmt.limit(max(1, limit))
        rows = (await db.execute(stmt)).all()
        for chunk, filename in rows:
            out.append(Evidence(
                document_id=str(chunk.document_id), filename=filename,
                chunk_index=chunk.chunk_index, content=chunk.content,
                citation=chunk.citation or filename,
                location=dict(chunk.location or {}), score=0.0))
    return out


async def leading_chunks(
    db: AsyncSession,
    officer_id: Any,
    session_id: Any,
    document_ids: Sequence[Any],
    per_document: int = 3,
) -> List[Evidence]:
    """The opening chunks of each document, for a request with no search terms.

    "Compare order.pdf and report.docx" names its sources but carries no words
    to retrieve on, so the lexical floor rejects everything and the officer gets
    a refusal to a perfectly reasonable question. These are still real stored
    chunks with real citations — the same evidence, selected by position instead
    of by score — so nothing about the grounding rules changes.
    """
    return await document_chunks(
        db, officer_id, session_id, document_ids, limit=max(1, per_document)
    )


async def chunks_covering_location(
    db: AsyncSession,
    officer_id: Any,
    session_id: Any,
    document_ids: Sequence[Any],
    kind: str,
    number: int,
) -> List[Evidence]:
    """The chunk(s) whose stored location actually covers this page / line /
    paragraph / table number, regardless of how few content words the
    question carries.

    "What is on line 5 of workflow_notes.txt?" and "does page 3 mention the
    fee?" ask about STRUCTURE, not content — there is nothing for the lexical
    or vector scorer in `retrieve_evidence` to match, so both were refused
    with "I could not find this in the uploaded document" even when the
    location plainly exists and was already stored with exactly the range
    needed to answer. `location["kind"]` already carries this shape
    (`doc_extract.py`): "page" (a single page number), "lines" / "paragraphs"
    (a start/end range), "table" (a table number, with its own row range).
    Returned with score=0.0, the same convention `leading_chunks` uses for
    evidence selected by position rather than by relevance score — a
    positional match is not less real evidence, so it is never held to the
    lexical floor.
    """
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    dids = [d for d in (_as_uuid(x) for x in document_ids) if d is not None]
    if oid is None or sid is None or not dids:
        return []
    rows = (await db.execute(
        select(AttachmentChunk, ChatAttachment.filename)
        .join(ChatAttachment, ChatAttachment.id == AttachmentChunk.document_id)
        .where(AttachmentChunk.document_id.in_(dids),
               AttachmentChunk.officer_id == oid,
               AttachmentChunk.session_id == sid,
               ChatAttachment.officer_id == oid,
               ChatAttachment.session_id == sid,
               ChatAttachment.is_active.is_(True))
        .order_by(AttachmentChunk.document_id, AttachmentChunk.chunk_index)
    )).all()
    out: List[Evidence] = []
    for chunk, filename in rows:
        loc = chunk.location or {}
        if loc.get("kind") != kind:
            continue
        if kind == "page":
            hit = loc.get("page") == number
        elif kind == "table":
            hit = loc.get("table") == number
        else:  # "lines" / "paragraphs" — a start..end range
            start, end = loc.get("start"), loc.get("end")
            hit = start is not None and start <= number <= (end if end is not None else start)
        if hit:
            out.append(Evidence(
                document_id=str(chunk.document_id), filename=filename,
                chunk_index=chunk.chunk_index, content=chunk.content,
                citation=chunk.citation or filename,
                location=dict(loc), score=0.0))
    return out


async def location_extent(
    db: AsyncSession,
    officer_id: Any,
    session_id: Any,
    document_ids: Sequence[Any],
    kind: str,
) -> Dict[str, int]:
    """The highest page / line / paragraph / table number actually stored for
    each of these documents, keyed by filename — so a request for a location
    that does not exist ("page 10" of a 3-page order) can be told the real
    extent instead of the generic "I could not find this" refusal, which
    reads as a failed search rather than as "there is no such page"."""
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    dids = [d for d in (_as_uuid(x) for x in document_ids) if d is not None]
    if oid is None or sid is None or not dids:
        return {}
    rows = (await db.execute(
        select(AttachmentChunk.location, ChatAttachment.filename)
        .join(ChatAttachment, ChatAttachment.id == AttachmentChunk.document_id)
        .where(AttachmentChunk.document_id.in_(dids),
               AttachmentChunk.officer_id == oid,
               AttachmentChunk.session_id == sid,
               ChatAttachment.is_active.is_(True))
    )).all()
    extents: Dict[str, int] = {}
    for loc, filename in rows:
        loc = loc or {}
        if loc.get("kind") != kind:
            continue
        value = loc.get("page") or loc.get("table") or loc.get("end") or loc.get("start")
        if value is None:
            continue
        extents[filename] = max(extents.get(filename, 0), value)
    return extents


async def retrieve_evidence(
    db: AsyncSession,
    officer_id: Any,
    session_id: Any,
    document_ids: Sequence[Any],
    question: str,
    top_k: Optional[int] = None,
    min_score: Optional[float] = None,
) -> List[Evidence]:
    """Return the chunks that bear on the question, from these documents only.

    `document_ids` is re-checked against the officer and session here, so a
    caller that resolved them loosely cannot widen the scope, and one document's
    chunks can never surface under another document's name.
    """
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    dids = [d for d in (_as_uuid(x) for x in document_ids) if d is not None]
    if oid is None or sid is None or not dids:
        return []
    k = top_k or settings.UPLOAD_RETRIEVAL_TOP_K
    floor = settings.UPLOAD_MIN_EVIDENCE_SCORE if min_score is None else min_score

    rows = (await db.execute(
        select(AttachmentChunk, ChatAttachment.filename)
        .join(ChatAttachment, ChatAttachment.id == AttachmentChunk.document_id)
        .where(AttachmentChunk.document_id.in_(dids),
               AttachmentChunk.officer_id == oid,
               AttachmentChunk.session_id == sid,
               ChatAttachment.officer_id == oid,
               ChatAttachment.session_id == sid,
               ChatAttachment.is_active.is_(True))
        .order_by(AttachmentChunk.document_id, AttachmentChunk.chunk_index)
    )).all()
    if not rows:
        return []

    # The officer is told to name the file ("In sale_deed.pdf, what is the
    # document number?") -- doing so used to cost the question a whole
    # lexical-score group, because the filename tokenises into a content word
    # (often one compound token, "sample_encumbrance_certificate") that will
    # never appear inside the document's own prose. "what is the issued by
    # mentioned in sample_encumbrance_certificate.pdf" scored 0.33 and was
    # refused as no-evidence purely because it named its own file. Strip the
    # filenames actually in play before scoring; `mentions_filename` already
    # used them for file SELECTION, so they carry no more information here.
    question_for_scoring = strip_filenames(question, {fn for _, fn in rows})

    distances = await _vector_distances(db, question_for_scoring, [r[0].document_id for r in rows])

    scored: List[Evidence] = []
    for chunk, filename in rows:
        lex = lexical_score(question_for_scoring, chunk.content)
        dist = distances.get((str(chunk.document_id), chunk.chunk_index))
        vec_score = (1.0 - dist) if dist is not None else None
        # Lexical decides whether there is evidence; the vector only reorders
        # among chunks that already carry the question's words, so a confident
        # embedding can never manufacture evidence out of an unrelated file.
        combined = lex if vec_score is None else (0.65 * lex + 0.35 * max(0.0, vec_score))
        scored.append(Evidence(
            document_id=str(chunk.document_id),
            filename=filename,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            citation=chunk.citation or filename,
            location=dict(chunk.location or {}),
            score=combined, lexical=lex, vector=vec_score,
        ))

    kept = [e for e in scored if e.lexical >= floor]
    kept.sort(key=lambda e: (-e.score, e.filename, e.chunk_index))
    return kept[:k]


_HEADING_RES = (
    re.compile(r"^\s*={2,}\s*(.+?)\s*={2,}\s*$"),
    re.compile(r"^\s*#{1,4}\s+(.+?)\s*$"),
    re.compile(r"^\s*(?:\d{1,2}[.)]|[A-Z][.)])\s+([A-Z][^.]{3,80})\s*$"),
    re.compile(r"^([A-Z][A-Z0-9 &/,'()\-]{6,80})\s*$"),
    re.compile(r"^\s*([A-Z][a-zA-Z0-9 &/,'()\-]{2,80}[a-zA-Z0-9)])\s*$"),
)


async def document_outline(db, officer_id, session_id, document_ids, max_headings: int = 60):
    """{document_id: [heading, ...]} in document order, read from the stored chunks
    (section banners such as "=== X ===", markdown headings, numbered or ALL-CAPS
    lines). Empty for a document with no recognisable headings."""
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    dids = [d for d in (_as_uuid(x) for x in document_ids) if d is not None]
    out = {}
    if oid is None or sid is None or not dids:
        return out
    for did in dids:
        rows = (await db.execute(
            select(AttachmentChunk.content)
            .where(AttachmentChunk.document_id == did,
                   AttachmentChunk.officer_id == oid,
                   AttachmentChunk.session_id == sid)
            .order_by(AttachmentChunk.chunk_index))).all()
        heads, seen = [], set()
        for (content,) in rows:
            for line in (content or "").splitlines():
                head = _heading(line)
                if head is None:
                    continue
                kind, h = head
                if kind == 4 and not _is_title_like(h):
                    continue
                if h.lower() not in seen:
                    seen.add(h.lower())
                    heads.append(h)
        out[str(did)] = heads[:max_headings]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Section retrieval: "list the projects" reads the whole Projects section
# ─────────────────────────────────────────────────────────────────────────────
# Chunks are cut by size, not by meaning. A resume's PROJECTS heading sat in one chunk and
# three of its five projects in the next, which carried no word of the question at all, so
# "list all the projects" was answered from two. When the question names a heading of the
# document, the text under that heading -- across chunk and page boundaries, up to the next
# heading of the same kind -- is the evidence. Nothing here is specific to resumes or projects:
# "education", "terms and conditions" or "boundary details" read their own sections the same way.

SECTION_MAX_CHARS = 3000        # one section's evidence; a longer section is cut, and the cut is marked
_SECTION_TITLE_MAX_WORDS = 6


def _heading(line: str) -> Optional[Tuple[int, str]]:
    """(kind, text) when the line is a heading; kind is the index into `_HEADING_RES`."""
    for kind, rx in enumerate(_HEADING_RES):
        m = rx.match(line)
        if m:
            text = re.sub(r"\s+", " ", m.group(1)).strip(" =#:-")
            return (kind, text) if text else None
    return None


def _is_title_like(text: str) -> bool:
    """A section title ("Work Experience"), not a sentence that happens to start with a capital.

    The loosest heading pattern (`_HEADING_RES[4]`) also matches "Senior Engineer, Acme, Chennai
    (2022 - present)"; a title is short and carries no digits, commas or brackets."""
    return (len(text.split()) <= 4 and not re.search(r"[\d,()]", text))


def strip_overlap_prefix(prev_text: str, text: str) -> str:
    """Remove any repeated leading chunk-overlap prefix carried over from `prev_text`."""
    cur = text or ""
    if not prev_text or not cur:
        return cur
    limit = min(len(prev_text), len(cur), settings.UPLOAD_CHUNK_OVERLAP + 50)
    for k in range(limit, 19, -1):
        if prev_text.endswith(cur[:k]):
            return cur[k:]
    return cur


def _document_lines(chunks: Sequence[Tuple[int, str, str]]) -> List[Tuple[str, int, str]]:
    """[(line, chunk_index, citation)] in document order, without the chunk overlap repeated.

    `build_chunks` repeats up to UPLOAD_CHUNK_OVERLAP characters at the start of the next
    piece of a long segment; read back naively, a section would list those lines twice."""
    out: List[Tuple[str, int, str]] = []
    prev = ""
    for idx, content, citation in chunks:
        text = strip_overlap_prefix(prev, content or "")
        for line in text.splitlines():
            if line.strip():
                out.append((line, idx, citation))
        prev = content or ""
    return out


def find_sections(question: str, chunks: Sequence[Tuple[int, str, str]],
                  max_sections: int = 2) -> List[Dict[str, Any]]:
    """The sections of one document whose heading carries a content word of the question.

    `chunks` is [(chunk_index, content, citation)] in order. Returns
    [{"heading", "text", "chunks", "citations", "cut"}]: the heading line and every line under
    it up to the next heading of the same kind (a numbered entry ends at the next numbered
    entry, an ALL-CAPS title at the next ALL-CAPS title), at most SECTION_MAX_CHARS."""
    groups = _term_groups(question)
    if not groups:
        return []
    lines = _document_lines(chunks)
    found: List[Dict[str, Any]] = []
    for i, (line, idx, cite) in enumerate(lines):
        head = _heading(line)
        if head is None:
            continue
        kind, title = head
        if len(title.split()) > _SECTION_TITLE_MAX_WORDS:
            continue
        if kind == 4 and not _is_title_like(title):
            continue
        tokenised = " ".join(_tokens(title))
        hits = [gi for gi, g in enumerate(groups)
                if any(_present(a, tokenised, title.lower()) for a in g)]
        if not hits:
            continue
        body = [line]
        used = [idx]
        cites = [cite]
        size, cut = len(line), False
        for nxt, nidx, ncite in lines[i + 1:]:
            nhead = _heading(nxt)
            if nhead is not None and nhead[0] == kind and (
                    nhead[0] != 4 or _is_title_like(nhead[1])):
                break
            if size + len(nxt) + 1 > SECTION_MAX_CHARS:
                cut = True
                break
            body.append(nxt)
            size += len(nxt) + 1
            if nidx not in used:
                used.append(nidx)
            if ncite not in cites:
                cites.append(ncite)
        if len(body) < 2:          # a heading with nothing under it is not evidence
            continue
        found.append({"heading": title, "text": "\n".join(body), "chunks": used,
                      "citations": cites, "cut": cut, "rank": hits[0]})
    # The section named by the question's first content word leads: "what projects has she
    # worked on" is about PROJECTS first and WORK EXPERIENCE second, whatever the page order.
    found.sort(key=lambda s: s["rank"])
    return found[:max_sections]


async def section_evidence(db: AsyncSession, officer_id: Any, session_id: Any,
                           document_ids: Sequence[Any], question: str,
                           max_sections: int = 2) -> List[Evidence]:
    """Evidence for the sections the question names, scoped like `retrieve_evidence`
    (officer, session, active document). The citation lists every chunk the section spans."""
    oid, sid = _as_uuid(officer_id), _as_uuid(session_id)
    dids = [d for d in (_as_uuid(x) for x in document_ids) if d is not None]
    if oid is None or sid is None or not dids:
        return []
    out: List[Evidence] = []
    for did in dids:
        rows = (await db.execute(
            select(AttachmentChunk, ChatAttachment.filename)
            .join(ChatAttachment, ChatAttachment.id == AttachmentChunk.document_id)
            .where(AttachmentChunk.document_id == did,
                   AttachmentChunk.officer_id == oid,
                   AttachmentChunk.session_id == sid,
                   ChatAttachment.officer_id == oid,
                   ChatAttachment.session_id == sid,
                   ChatAttachment.is_active.is_(True))
            .order_by(AttachmentChunk.chunk_index))).all()
        if not rows:
            continue
        filename = rows[0][1]
        q = strip_filenames(question, [filename])
        chunks = [(c.chunk_index, c.content, c.citation or filename) for c, _fn in rows]
        for sec in find_sections(q, chunks, max_sections=max_sections):
            out.append(Evidence(
                document_id=str(did), filename=filename, chunk_index=sec["chunks"][0],
                content=sec["text"] + ("\n[section continues; cut here]" if sec["cut"] else ""),
                citation="; ".join(sec["citations"]),
                location={"kind": "section", "heading": sec["heading"], "chunks": sec["chunks"]},
                score=1.0, lexical=1.0))
    return out
