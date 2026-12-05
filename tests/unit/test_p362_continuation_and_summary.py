"""P3.6.2 — continuation terminal state, interrupted-stream recovery, extractive summary quality.

Synthetic documents only. Full-content display makes no model call (the `no_llm` fixture fails the test if one is made).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from backend.models import ChatAttachment
from backend.services import attachment_store as st
from backend.services import doc_extract
from backend.services.chatbot import attachment_qa as aq
from tests.unit.test_p361_display_hardening import (  # noqa: F401  (fixtures + helpers)
    DOSSIER, FIX, MEMO, display_all, no_embeddings, no_llm, upload, words_delivered,
)

DONE_EN = "All parts of this document have already been displayed."
GONE = ("no longer available", "இனி கிடைக்கவில்லை")
TAMIL = FIX / "p36_e_tamil_notes.txt"
TWO_PAGE = FIX / "p36_a_two_page.pdf"
TEN_PAGE = FIX / "p36_b_ten_page.pdf"


@pytest.fixture
def small_parts(monkeypatch):
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)


async def chat(db, officer, sid, q):
    from backend.services.chatbot.orchestrator import process_chat
    return await process_chat(q, sid, officer, db, chat_history=[])


async def cursor(db, sid):
    return (await aq._get_last_assistant_attachment_context(db, sid) or {}).get("pagination") or {}


# ── Defect A: continuation after completion ─────────────────────────────────

@pytest.mark.asyncio
async def test_continue_after_one_part_document_is_terminal_and_repeatable(db_session, test_officer, no_embeddings, no_llm):
    sid, _ = await upload(db_session, test_officer, MEMO)
    first = await chat(db_session, test_officer, sid, "Show all document contents.")
    assert "Extracted contents of" in first["response"]
    for _ in range(3):
        r = await chat(db_session, test_officer, sid, "Continue.")
        assert DONE_EN in r["response"] and 'Show all content' in r["response"]
        assert "could not find" not in r["response"]


@pytest.mark.asyncio
async def test_continue_after_final_part_of_multipart_is_terminal_and_repeatable(db_session, test_officer, no_embeddings,
                                                                                  no_llm, small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    res = await display_all(db_session, test_officer, sid)
    assert len(res) > 2 and not res[-1]["coverage"]["pagination"]["has_more"]
    for _ in range(3):
        r = await chat(db_session, test_officer, sid, "Continue.")
        assert DONE_EN in r["response"] and "### Page" not in r["response"]


@pytest.mark.asyncio
async def test_completed_state_is_in_the_cursor_not_in_prose(db_session, test_officer, no_embeddings, no_llm):
    sid, _ = await upload(db_session, test_officer, MEMO)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    await chat(db_session, test_officer, sid, "Continue.")
    pg = await cursor(db_session, sid)
    assert pg.get("state") == "completed" and pg.get("has_more") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["removed", "expired"])
async def test_continue_after_completion_with_a_gone_attachment_is_unavailable_not_completed(
        db_session, test_officer, no_embeddings, no_llm, how):
    sid, a = await upload(db_session, test_officer, MEMO)
    _, b = await upload(db_session, test_officer, TWO_PAGE, session_id=sid)
    await chat(db_session, test_officer, sid, f"Show all pages of {MEMO.name}")
    vals = {"is_active": False} if how == "removed" else {"expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
    await db_session.execute(update(ChatAttachment).where(ChatAttachment.id == a.id).values(**vals))
    await db_session.commit()
    for _ in range(3):
        r = await chat(db_session, test_officer, sid, "Continue.")
        assert any(g in r["response"] for g in GONE), r["response"][:160]
        assert DONE_EN not in r["response"]
        assert "ALPHA" not in r["response"] and "Synthetic review" not in r["response"]   # never the other file


@pytest.mark.asyncio
async def test_fresh_full_request_resets_to_part_one(db_session, test_officer, no_embeddings, no_llm, small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await display_all(db_session, test_officer, sid)
    assert DONE_EN in (await chat(db_session, test_officer, sid, "Continue."))["response"]
    again = await chat(db_session, test_officer, sid, "Show all document contents.")
    assert "Part 1 of " in again["response"] and again["coverage"]["pagination"]["has_more"]
    nxt = await chat(db_session, test_officer, sid, "Continue.")
    assert "Part 2 of " in nxt["response"]


@pytest.mark.asyncio
async def test_fresh_full_request_after_one_part_completion_shows_whole_document_again(db_session, test_officer,
                                                                                        no_embeddings, no_llm):
    sid, _ = await upload(db_session, test_officer, MEMO)
    first = await chat(db_session, test_officer, sid, "Show all document contents.")
    await chat(db_session, test_officer, sid, "Continue.")
    again = await chat(db_session, test_officer, sid, "Show all document contents.")
    assert words_delivered([again["response"]]) == words_delivered([first["response"]])


@pytest.mark.asyncio
async def test_continue_never_works_for_another_session_or_officer(db_session, test_officer, secondary_officer,
                                                                    no_embeddings, no_llm):
    from backend.services.chatbot.orchestrator import create_chat_session
    sid, _ = await upload(db_session, test_officer, MEMO)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    other = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    assert DONE_EN not in (await chat(db_session, test_officer, other, "Continue."))["response"]
    r = await chat(db_session, secondary_officer, sid, "Continue.")
    assert "Synthetic SIS Field Visit Memo" not in r["response"]


# ── Defect B: interrupted-stream recovery ───────────────────────────────────

async def _consume(gen, n=None):
    out = []
    async for c in gen:
        out.append(c if isinstance(c, str) else c.decode())
        if n is not None and len(out) >= n:
            break
    return out


def _stream(db, officer, sid, q):
    from backend.services.chatbot.orchestrator import process_chat_stream
    return process_chat_stream(message=q, session_id=sid, officer=officer, db=db, chat_history=[])


def _text(frames):
    import json
    return "".join(json.loads(f.split("data: ", 1)[1]).get("content", "") for f in frames if "content" in f)


async def _reference_parts(db, officer, path):
    sid, _ = await upload(db, officer, path)
    return [r["response"] for r in await display_all(db, officer, sid)]


@pytest.mark.asyncio
async def test_cancelled_stream_does_not_advance_cursor_and_retry_gets_the_same_part(db_session, test_officer,
                                                                                      no_embeddings, no_llm, small_parts):
    ref = await _reference_parts(db_session, test_officer, DOSSIER)
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    r1 = await chat(db_session, test_officer, sid, "Show all document contents.")
    before = await cursor(db_session, sid)
    # client goes away after the first frame of part 2
    gen = _stream(db_session, test_officer, sid, "Continue.")
    await _consume(gen, 1)
    await gen.aclose()
    assert await cursor(db_session, sid) == before                    # nothing advanced
    retry = await chat(db_session, test_officer, sid, "Continue.")     # the retry
    assert retry["response"] == ref[1]                                 # not skipped, not duplicated
    assert (await cursor(db_session, sid))["part_index"] == before["part_index"] + 1
    assert r1["response"] == ref[0]


@pytest.mark.asyncio
async def test_cancel_before_any_content_leaves_the_cursor_untouched(db_session, test_officer, no_embeddings, no_llm,
                                                                      small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    before = await cursor(db_session, sid)
    gen = _stream(db_session, test_officer, sid, "Continue.")
    await gen.aclose()                                                  # closed before the first frame
    assert await cursor(db_session, sid) == before


def _boom(real):
    async def boom(plan, **kw):
        async for piece in real(plan, **kw):
            yield piece[: len(piece) // 2]
            raise RuntimeError("simulated failure before the completion event")
    return boom


@pytest.mark.asyncio
async def test_backend_exception_mid_stream_does_not_advance_cursor_flags_the_error_and_retry_recovers(
        db_session, test_officer, no_embeddings, no_llm, small_parts, monkeypatch):
    ref = await _reference_parts(db_session, test_officer, DOSSIER)
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    before = await cursor(db_session, sid)
    real = aq.execute_plan_stream
    monkeypatch.setattr(aq, "execute_plan_stream", _boom(real))
    frames = await _consume(_stream(db_session, test_officer, sid, "Continue."))
    assert any('"error": true' in f for f in frames)                   # the failure is explicit, not an apology
    assert await cursor(db_session, sid) == before                      # and nothing advanced
    monkeypatch.setattr(aq, "execute_plan_stream", real)
    assert (await chat(db_session, test_officer, sid, "Continue."))["response"] == ref[1]


class _Req:
    def __init__(self, gone_after=None):
        self.n, self.gone_after = 0, gone_after

    async def is_disconnected(self):
        self.n += 1
        return self.gone_after is not None and self.n > self.gone_after


async def _router_frames(db, officer, sid, q, req):
    from fastapi import BackgroundTasks
    from backend.routers.chat import ChatRequest, stream_chat_message
    resp = await stream_chat_message(request=ChatRequest(session_id=sid, message=q), background_tasks=BackgroundTasks(),
                                     raw_request=req, db=db, current_officer=officer)
    return [(f if isinstance(f, str) else f.decode()) async for f in resp.body_iterator]


@pytest.mark.asyncio
async def test_router_sends_exactly_one_done_frame_for_a_successful_stream(db_session, test_officer, no_embeddings, no_llm,
                                                                           small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    frames = await _router_frames(db_session, test_officer, sid, "Show all document contents.", _Req())
    assert sum('"done": true' in f for f in frames) == 1 and '"done": true' in frames[-1]
    assert sum('"coverage"' in f for f in frames) == 1


@pytest.mark.asyncio
async def test_router_sends_no_done_frame_after_a_backend_error_and_the_cursor_stays(db_session, test_officer,
                                                                                      no_embeddings, no_llm, small_parts,
                                                                                      monkeypatch):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    before = await cursor(db_session, sid)
    monkeypatch.setattr(aq, "execute_plan_stream", _boom(aq.execute_plan_stream))
    frames = await _router_frames(db_session, test_officer, sid, "Continue.", _Req())
    assert not any('"done": true' in f for f in frames) and any('"error": true' in f for f in frames)
    assert await cursor(db_session, sid) == before


@pytest.mark.asyncio
async def test_router_sends_no_done_frame_to_a_disconnected_client_and_the_cursor_stays(db_session, test_officer,
                                                                                         no_embeddings, no_llm, small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    before = await cursor(db_session, sid)
    frames = await _router_frames(db_session, test_officer, sid, "Continue.", _Req(gone_after=1))
    assert not any('"done": true' in f for f in frames)
    assert await cursor(db_session, sid) == before


@pytest.mark.asyncio
async def test_interrupted_run_end_to_end_has_no_missing_and_no_duplicated_source(db_session, test_officer, no_embeddings,
                                                                                   no_llm, small_parts):
    """Interrupt at every part of a multi-part display, retry each time: the delivered text is the source, once."""
    ref = await _reference_parts(db_session, test_officer, DOSSIER)
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    got = [(await chat(db_session, test_officer, sid, "Show all document contents."))["response"]]
    while (await cursor(db_session, sid)).get("has_more"):
        gen = _stream(db_session, test_officer, sid, "Continue.")
        await _consume(gen, 1)
        await gen.aclose()                                               # interrupted ...
        got.append((await chat(db_session, test_officer, sid, "Continue."))["response"])   # ... then retried
        assert len(got) < 40
    assert got == ref
    assert words_delivered(got) == words_delivered(ref)


@pytest.mark.asyncio
async def test_successful_stream_advances_cursor_exactly_once_and_emits_no_completion_of_its_own(
        db_session, test_officer, no_embeddings, no_llm, small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    p0 = (await cursor(db_session, sid))["part_index"]
    frames = await _consume(_stream(db_session, test_officer, sid, "Continue."))
    assert (await cursor(db_session, sid))["part_index"] == p0 + 1       # once
    # the orchestrator never writes the closing frame; the router adds exactly one `{"done": true}`
    assert not any('"done"' in f for f in frames)
    assert sum('"coverage"' in f for f in frames) == 1


@pytest.mark.asyncio
async def test_resend_last_part_is_idempotent_and_does_not_move_the_cursor(db_session, test_officer, no_embeddings,
                                                                           no_llm, small_parts):
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    await chat(db_session, test_officer, sid, "Show all document contents.")
    p2 = await chat(db_session, test_officer, sid, "Continue.")
    cur = await cursor(db_session, sid)
    for _ in range(2):
        again = await chat(db_session, test_officer, sid, "Repeat the last part.")
        assert again["response"] == p2["response"]
        assert await cursor(db_session, sid) == cur
    p3 = await chat(db_session, test_officer, sid, "Continue.")
    assert "Part 3 of " in p3["response"]


@pytest.mark.asyncio
async def test_attachment_removed_after_an_interrupted_part_is_unavailable_never_the_other_file(
        db_session, test_officer, no_embeddings, no_llm, small_parts):
    sid, a = await upload(db_session, test_officer, DOSSIER)
    _, b = await upload(db_session, test_officer, TWO_PAGE, session_id=sid)
    await chat(db_session, test_officer, sid, f"Show all pages of {DOSSIER.name}")
    gen = _stream(db_session, test_officer, sid, "Continue.")
    await _consume(gen, 1)
    await gen.aclose()
    await db_session.execute(update(ChatAttachment).where(ChatAttachment.id == a.id).values(is_active=False))
    await db_session.commit()
    r = await chat(db_session, test_officer, sid, "Continue.")
    assert any(g in r["response"] for g in GONE) and "ALPHA" not in r["response"]


# ── Defect C: summaries ─────────────────────────────────────────────────────

SUMMARY_REQUESTS = [
    "ஆவணத்தின் சுருக்கம் காட்டு", "document summary sollu", "Give me a brief overview.", "Explain the main points.",
    "What are the key points?", "Tell me in short",
]
NOT_SUMMARY = [
    "Show all extracted document contents.", "Show the document outline.", "List the section headings.",
    "எல்லா பக்கங்களையும் காட்டு", "ella pages um kaatu", "Summarize the entire document.", "Summarize her project experience",
    "What was the field visit date?",
]


@pytest.mark.parametrize("q", SUMMARY_REQUESTS)
def test_summary_requests_are_summary_not_full_content(q):
    assert aq.wants_extractive_summary(q) and not aq._is_verbatim_content_request(q)


@pytest.mark.parametrize("q", NOT_SUMMARY)
def test_full_content_outline_and_llm_summaries_are_not_stolen(q):
    assert not aq.wants_extractive_summary(q)


def _source_text(path):
    d = doc_extract.extract(path.suffix.lower(), path.read_bytes())
    return " ".join(" ".join(s.text for s in d.segments).split())


def _claims(resp):
    out = []
    for ln in resp.splitlines():
        if ln.startswith("- "):
            c = re.sub(r"\s*\((?:page|lines?)[^)]*\)\s*$", "", ln[2:].strip())
            out.append(" ".join(c.split()))
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("q", ["ஆவணத்தின் சுருக்கம் காட்டு", "document summary sollu"])
async def test_tamil_and_tanglish_summary_is_a_labelled_extract_with_no_model(db_session, test_officer, no_embeddings,
                                                                              no_llm, q):
    sid, _ = await upload(db_session, test_officer, TAMIL)
    r = (await chat(db_session, test_officer, sid, q))["response"]
    assert "சுருக்கம்" in r
    assert "Extracted contents of" not in r and "தொடக்க உரை" not in r          # not a dump, not the opening text
    assert "TAMIL_END_MARKER" not in r                                          # no raw final line appended
    src = _source_text(TAMIL)
    claims = _claims(r)
    assert 2 <= len(claims) <= aq._SUMMARY_MAX_UNITS
    assert all(c in src for c in claims)                                        # nothing invented
    assert "412/7A" in r and "24 நவம்பர் 2026" in r                              # main facts survive
    assert len(claims) < len([ln for ln in src.split(". ") if ln])              # a selection, not everything


@pytest.mark.asyncio
@pytest.mark.parametrize("q", ["Give me a brief overview.", "Explain the main points."])
async def test_english_overview_is_content_not_just_headings_and_not_refused(db_session, test_officer, no_embeddings,
                                                                             no_llm, q):
    sid, _ = await upload(db_session, test_officer, TWO_PAGE)
    r = (await chat(db_session, test_officer, sid, q))["response"]
    assert "could not find" not in r
    assert "03 March 2026" in r or "ALPHA-2026-0042" in r                        # facts, not only section titles
    src = _source_text(TWO_PAGE)
    assert all(c in src for c in _claims(r))
    assert not r.lstrip().startswith("1. ")                                      # not the heading list


@pytest.mark.asyncio
async def test_summary_of_multi_page_document_is_bounded_ordered_and_source_only(db_session, test_officer,
                                                                                 no_embeddings, no_llm):
    sid, _ = await upload(db_session, test_officer, TEN_PAGE)
    r = (await chat(db_session, test_officer, sid, "Give me a brief overview."))["response"]
    claims = _claims(r)
    assert 1 <= len(claims) <= aq._SUMMARY_MAX_UNITS and len(r) < 2200
    src = _source_text(TEN_PAGE)
    assert all(c in src for c in claims)
    pages = [int(m) for m in re.findall(r"\(page (\d+)\)", r)]
    assert pages == sorted(pages)                                               # source order


@pytest.mark.asyncio
async def test_summary_of_a_short_document_does_not_pad(db_session, test_officer, no_embeddings, no_llm):
    sid, _ = await upload(db_session, test_officer, MEMO)
    r = (await chat(db_session, test_officer, sid, "Give me a brief overview."))["response"]
    assert "Summary of" in r and all(c in _source_text(MEMO) for c in _claims(r))


@pytest.mark.asyncio
async def test_summary_then_full_display_still_works(db_session, test_officer, no_embeddings, no_llm):
    sid, _ = await upload(db_session, test_officer, TAMIL)
    await chat(db_session, test_officer, sid, "ஆவணத்தின் சுருக்கம் காட்டு")
    full = (await chat(db_session, test_officer, sid, "எல்லா பக்கங்களையும் காட்டு"))["response"]
    assert "TAMIL_END_MARKER" in full and "Extracted contents of" in full


# ── Service names that contain "and" are one request ───────────────────────

@pytest.mark.parametrize("q", ["what is Street and Door Number Modification 3", "what is Street and Door Number Modification",
                               "explain Street and Door Number Modification service"])
def test_official_service_name_containing_and_is_not_split(q):
    from backend.services.chatbot import chat_corrections as cc
    assert cc._plan_requests(q) is None


@pytest.mark.asyncio
async def test_street_and_door_name_is_answered_as_service_0162_not_as_two_questions(db_session, test_officer, no_embeddings):
    from backend.services.chatbot.orchestrator import create_chat_session
    sid = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    r = (await chat(db_session, test_officer, sid, "what is Street and Door Number Modification 3"))["response"]
    assert "0162" in r and "Street and Door Number Modification" in r
    assert "is not a term in the SIS documents" not in r and "parcel modification" not in r
