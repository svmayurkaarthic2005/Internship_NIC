"""Full Document Content Display (Full-Text Mode) — dedicated regression suite.

Covers:
  1. 2-page sis_field_visit_memo.pdf → "List all data." → both pages, all facts.
  2. All Full-Text trigger phrases route to KIND_DETERMINISTIC (not KIND_ANSWER).
  3. LLM is NEVER called in Full-Text Mode.
  4. Numbered list items preserved (not prefixed "- 1.").
  5. 10-page sis_ten_page_fulltext_pack.pdf → all 10 pages in a single response.
  6. Paginated multi-part display: "Continue." advances parts.
  7. "Show Page 2 again." → is_positional_only → deterministic.
  8. OCR-failed page placeholder at correct position.
  9. Outline vs Full-Text routing separation.
  10. Summary vs Full-Text routing separation.
  11. Multi-file ambiguity → KIND_CLARIFY.
  12. Cross-session isolation.
  13. Post-last-part "Continue." graceful response.

No test here calls the LLM.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.config import settings
from backend.services import attachment_store as st
from backend.services import doc_extract
from backend.services.chatbot import attachment_qa as aq

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "docqa"
SIS_MEMO = Path(__file__).resolve().parents[2] / "backend" / "test_fixtures" / "sis_field_visit_memo.pdf"
TEN_PAGE_PDF = FIX / "sis_ten_page_fulltext_pack.pdf"
LONG_DOSSIER_PDF = FIX / "sis_long_dossier_pack.pdf"
TABLE_BULLETS_DOCX = FIX / "sis_table_and_bullets_pack.docx"


@pytest.fixture
def no_embeddings(monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)


# ── helpers ──────────────────────────────────────────────────────────────────

async def _upload_bytes(db, officer, filename: str, raw: bytes, session_id: Optional[str] = None) -> tuple:
    from backend.services.chatbot.orchestrator import create_chat_session
    sid = session_id or str((await create_chat_session(db, str(officer.officer_id))).id)
    ext = Path(filename).suffix.lower()
    doc = await st.save_document(
        db, officer.officer_id, sid, filename, ext,
        "application/octet-stream", raw, doc_extract.extract(ext, raw),
    )
    await db.commit()
    return sid, doc


# ── 1. 2-page memo: "List all data." covers both pages ───────────────────────

@pytest.mark.asyncio
async def test_list_all_data_covers_both_pages_of_sis_memo(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    raw = SIS_MEMO.read_bytes()
    sid, doc = await _upload_bytes(db_session, test_officer, SIS_MEMO.name, raw)

    plan = await aq.plan_answer(
        db_session, test_officer, sid, "List all data.", parse_intent("List all data."), "en"
    )
    assert plan is not None
    assert plan.kind == aq.KIND_DETERMINISTIC, f"Expected KIND_DETERMINISTIC, got {plan.kind}"

    text, cov = await aq.execute_plan(plan, message="List all data.", language="en")

    # Both page headings must be present.
    assert "### Page 1" in text, "Page 1 heading missing"
    assert "### Page 2" in text, "Page 2 heading missing"

    # Key facts from each page.
    assert "TEST-2026-ISD-001" in text, "Page-1 fact TEST-2026-ISD-001 missing"
    assert "Carry the field book" in text, "Page-2 fact missing"

    # Status complete (single-part, no OCR failure).
    assert cov["status"] == "complete", f"Expected complete, got {cov['status']}"
    pag = cov.get("pagination", {})
    assert pag.get("total_parts", 1) == 1
    assert pag.get("has_more", False) is False

    # Must NOT return outline-only text.
    assert "has 2 sections" not in text
    assert "Ask about any section" not in text.lower()


# ── 2. All trigger phrases → KIND_DETERMINISTIC ───────────────────────────────

TRIGGER_PHRASES = [
    "List all data.",
    "Show all content.",
    "Show all the information in this document.",
    "Display the content.",
    "Show the entire document.",
    "Display all information.",
    "Give me the complete document contents.",
    "Show all pages.",
    "Extract and display everything.",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", TRIGGER_PHRASES)
async def test_all_trigger_phrases_route_to_kind_deterministic(
    phrase, db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes())
    plan = await aq.plan_answer(
        db_session, test_officer, sid, phrase, parse_intent(phrase), "en"
    )
    assert plan is not None, f"plan_answer returned None for: {phrase!r}"
    assert plan.kind == aq.KIND_DETERMINISTIC, (
        f"Expected KIND_DETERMINISTIC for {phrase!r}, got {plan.kind!r}. "
        f"plan.text[:120]={getattr(plan, 'text', '')[:120]!r}"
    )


# ── 3. LLM is never called in Full-Text Mode ─────────────────────────────────

@pytest.mark.asyncio
async def test_llm_never_called_in_full_text_mode(
    db_session, test_officer, no_embeddings, monkeypatch
):
    from backend.services.rag import parse_intent
    from backend.services import rag

    def _llm_must_not_be_called(*args, **kwargs):
        pytest.fail("LLM was called during Full-Text Mode — this must not happen.")

    mock_llm = MagicMock()
    mock_llm.astream = AsyncMock(side_effect=_llm_must_not_be_called)
    monkeypatch.setattr(rag, "llm", mock_llm)

    sid, _doc = await _upload_bytes(db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes())
    for phrase in ["List all data.", "Show all content.", "Display the content."]:
        plan = await aq.plan_answer(
            db_session, test_officer, sid, phrase, parse_intent(phrase), "en"
        )
        assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC
        await aq.execute_plan(plan, message=phrase, language="en")  # LLM must NOT be touched


# ── 4. Numbered list items preserved ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_numbered_list_items_preserved_not_prefixed_with_dash(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(
        db_session, test_officer, TABLE_BULLETS_DOCX.name, TABLE_BULLETS_DOCX.read_bytes()
    )
    plan = await aq.plan_answer(
        db_session, test_officer, sid, "List all information.", parse_intent("List all information."), "en"
    )
    assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC

    text = plan.text or ""
    # "Canal Bund Alignment" must appear.
    assert "Canal Bund Alignment" in text, "Canal Bund Alignment missing from full-text output"
    # Must NOT appear as "- 1. Canal Bund Alignment".
    assert "- 1." not in text, (
        f"Numbered item was incorrectly formatted as '- 1. ...' in output:\n{text[:300]}"
    )


# ── 5. 10-page PDF: all pages in a single response ───────────────────────────

@pytest.mark.asyncio
async def test_ten_page_pdf_all_pages_in_single_response(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent

    assert TEN_PAGE_PDF.exists(), f"Fixture missing: {TEN_PAGE_PDF}. Run make_completeness_fixtures.py"
    raw = TEN_PAGE_PDF.read_bytes()
    extracted = doc_extract.extract(".pdf", raw)
    assert extracted.page_count == 10, f"Expected 10 pages, got {extracted.page_count}"

    sid, _doc = await _upload_bytes(db_session, test_officer, TEN_PAGE_PDF.name, raw)
    plan = await aq.plan_answer(
        db_session, test_officer, sid, "Show all pages.", parse_intent("Show all pages."), "en"
    )
    assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC

    text, cov = await aq.execute_plan(plan, message="Show all pages.", language="en")

    # All 10 page headings must be present.
    for pno in range(1, 11):
        assert f"### Page {pno}" in text, f"Page {pno} heading missing in 10-page output"

    # All 10 marker tokens must be present.
    for pno in range(1, 11):
        marker = f"FULLTEXT-PAGE-{pno}-MARKER"
        assert marker in text, f"Marker {marker} missing in 10-page output"

    # Single-part for a ~200-char-per-page doc.
    pag = cov.get("pagination", {})
    assert pag.get("total_parts", 1) == 1, (
        f"Expected single-part response for 10-page doc, got {pag.get('total_parts')} parts"
    )


# ── 6. Paginated multi-part: Continue. advances parts ────────────────────────

@pytest.mark.asyncio
async def test_paginated_multi_part_continue_advances_parts(
    db_session, test_officer, no_embeddings
):
    from backend.services.chatbot.orchestrator import save_chat_messages
    from backend.services.rag import parse_intent

    raw = LONG_DOSSIER_PDF.read_bytes()
    # Force parts by using a very small part_max_chars (patch constant temporarily).
    # Instead of patching, we use the 8-page dossier which is known to exceed
    # FULL_TEXT_PART_MAX_CHARS (20000) if we pass a tiny budget directly to render_content_dump.
    # Test render_content_dump directly with a forced small budget.
    sid, doc = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, raw)
    all_chunks = await st.document_chunks(
        db_session, test_officer.officer_id, sid, [doc.id]
    )
    assert len(all_chunks) >= 2, "Need at least 2 chunks to test pagination"

    # Force pagination by passing tiny part_max_chars.
    text1, cov1 = aq.render_content_dump(
        [doc], all_chunks, "en",
        part_index=0,
        part_max_chars=500,   # tiny budget → forces at least 2 parts
        part_max_pages=1,
    )
    assert cov1["pagination"]["total_parts"] > 1, "Expected multiple parts with tiny budget"
    assert cov1["pagination"]["has_more"] is True
    assert "Part 1 of" in text1
    assert "Type **continue**" in text1

    # Retrieve part 2.
    total = cov1["pagination"]["total_parts"]
    text2, cov2 = aq.render_content_dump(
        [doc], all_chunks, "en",
        part_index=1,
        part_max_chars=500,
        part_max_pages=1,
    )
    assert "Part 2 of" in text2

    # Last part has no continuation prompt.
    text_last, cov_last = aq.render_content_dump(
        [doc], all_chunks, "en",
        part_index=total - 1,
        part_max_chars=500,
        part_max_pages=1,
    )
    assert f"All {total} part(s) displayed." in text_last
    assert cov_last["pagination"]["has_more"] is False


# ── 7. "Show Page 2 again." → is_positional_only → True ─────────────────────

def test_show_page_again_is_positional_only():
    """is_positional_only must recognise "again" as a read-only word."""
    from backend.services.chatbot.attachment_qa import is_positional_only
    # "Show Page 2 again." should be recognized as a positional query (page 2 verbatim).
    result = is_positional_only("Show Page 2 again.", ["sis_field_visit_memo.pdf"])
    assert result is True, (
        f"Expected is_positional_only=True for 'Show Page 2 again.', got {result}"
    )


# ── 8. OCR-failed page placeholder ───────────────────────────────────────────

def test_ocr_failed_page_placeholder_at_correct_position():
    """A doc with an OCR-failed page 2 must show the failure notice in page-order."""
    # Build a mock doc with status_detail indicating page 2 OCR failure.
    mock_doc = MagicMock()
    mock_doc.id = uuid.uuid4()
    mock_doc.filename = "ocr_test.pdf"
    mock_doc.status_detail = "page(s) 2 had no selectable text and OCR could not read them either."

    # Build evidence for pages 1 and 3 only (page 2 had no text → no chunk stored).
    ev1 = st.Evidence(
        document_id=str(mock_doc.id),
        filename="ocr_test.pdf",
        chunk_index=0,
        content="Page 1 content: Survey identification data.",
        citation="ocr_test.pdf, page 1",
        location={"kind": "page", "page": 1},
    )
    ev3 = st.Evidence(
        document_id=str(mock_doc.id),
        filename="ocr_test.pdf",
        chunk_index=2,
        content="Page 3 content: Approval and order details.",
        citation="ocr_test.pdf, page 3",
        location={"kind": "page", "page": 3},
    )

    text, cov = aq.render_content_dump([mock_doc], [ev1, ev3], "en")

    # Page 2 failure placeholder must appear between page 1 and page 3.
    p1_pos = text.find("### Page 1")
    p2_pos = text.find("### Page 2")
    p3_pos = text.find("### Page 3")
    assert p1_pos != -1, "Page 1 heading missing"
    assert p2_pos != -1, "Page 2 heading (OCR failure notice) missing"
    assert p3_pos != -1, "Page 3 heading missing"
    assert p1_pos < p2_pos < p3_pos, "Page order incorrect (expected Page 1 < Page 2 < Page 3)"

    # OCR failure text must be in the page 2 block.
    page2_block = text[p2_pos:p3_pos]
    assert "Extraction / OCR failed" in page2_block, "OCR failure notice missing for page 2"

    # Coverage must be partial_truncated (OCR failure counts as partial).
    assert cov["status"] == "partial_truncated", (
        f"Expected partial_truncated, got {cov['status']}"
    )


# ── 9. Outline vs Full-Text routing separation ────────────────────────────────

@pytest.mark.asyncio
async def test_outline_request_does_not_trigger_full_text_mode(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes())

    for outline_q in [
        "Show the document outline.",
        "List the section headings.",
        "What are the sections in this PDF?",
        "Give me the table of contents.",
    ]:
        plan = await aq.plan_answer(
            db_session, test_officer, sid, outline_q, parse_intent(outline_q), "en"
        )
        assert plan is not None, f"plan_answer returned None for: {outline_q!r}"
        # Outline requests return KIND_DETERMINISTIC but with section-listing text,
        # NOT the "Extracted contents of" full-text format.
        if plan.kind == aq.KIND_DETERMINISTIC:
            text = plan.text or ""
            assert "Extracted contents of" not in text, (
                f"Outline query {outline_q!r} returned full-text format instead of outline:\n{text[:200]}"
            )


# ── 10. Summary vs Full-Text routing separation ───────────────────────────────

@pytest.mark.asyncio
async def test_summary_request_routes_to_kind_answer_not_full_text(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes())

    for summary_q in ["Summarize this document.", "Give me a summary of this file."]:
        plan = await aq.plan_answer(
            db_session, test_officer, sid, summary_q, parse_intent(summary_q), "en"
        )
        assert plan is not None, f"plan_answer returned None for: {summary_q!r}"
        # Summary must NOT use Full-Text Mode — it goes to KIND_ANSWER (LLM).
        assert plan.kind == aq.KIND_ANSWER, (
            f"Summary query {summary_q!r} expected KIND_ANSWER, got {plan.kind!r}"
        )


# ── 11. Multi-file ambiguity → KIND_CLARIFY ───────────────────────────────────

@pytest.mark.asyncio
async def test_multi_file_ambiguity_returns_kind_clarify(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    # Upload two different documents into the same session.
    sid, _doc1 = await _upload_bytes(
        db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes()
    )
    _sid2, _doc2 = await _upload_bytes(
        db_session, test_officer,
        "sis_five_page_survey_pack.pdf",
        (FIX / "sis_five_page_survey_pack.pdf").read_bytes(),
        session_id=sid,
    )

    plan = await aq.plan_answer(
        db_session, test_officer, sid, "List all data.", parse_intent("List all data."), "en"
    )
    assert plan is not None
    assert plan.kind == aq.KIND_CLARIFY, (
        f"Expected KIND_CLARIFY when 2 files active and no filename specified, got {plan.kind!r}"
    )


# ── 12. Cross-session isolation ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cross_session_isolation_officer_cannot_see_other_session_docs(
    db_session, test_officer, secondary_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    # Upload into officer A's session.
    sid_a, doc_a = await _upload_bytes(
        db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes()
    )

    # Officer B trying to access officer A's session should get no result.
    result = await st.active_documents(db_session, secondary_officer.officer_id, sid_a)
    assert result == [], "Secondary officer must not see primary officer's documents"

    plan = await aq.plan_answer(
        db_session, secondary_officer, sid_a, "List all data.", parse_intent("List all data."), "en"
    )
    # plan_answer must return None (no accessible docs) or KIND_CLARIFY/KIND_REFUSAL.
    if plan is not None:
        assert plan.kind != aq.KIND_DETERMINISTIC, (
            "Cross-session isolation breach: secondary officer got full-text from primary's doc"
        )


# ── 13. Post-last-part Continue. graceful ─────────────────────────────────────

@pytest.mark.asyncio
async def test_post_last_part_continue_gives_graceful_response(
    db_session, test_officer, no_embeddings
):
    from backend.services.chatbot.orchestrator import save_chat_messages
    from backend.services.rag import parse_intent

    raw = LONG_DOSSIER_PDF.read_bytes()
    sid, doc = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, raw)
    all_chunks = await st.document_chunks(
        db_session, test_officer.officer_id, sid, [doc.id]
    )

    # Render the final part directly.
    text_last, cov_last = aq.render_content_dump(
        [doc], all_chunks, "en",
        part_index=0,
        part_max_chars=500,
        part_max_pages=1,
    )
    total = cov_last["pagination"]["total_parts"]

    # Render the actual last part.
    text_final, cov_final = aq.render_content_dump(
        [doc], all_chunks, "en",
        part_index=total - 1,
        part_max_chars=500,
        part_max_pages=1,
    )
    assert f"All {total} part(s) displayed." in text_final
    assert cov_final["pagination"]["has_more"] is False

    # Save to chat history so the continuation handler sees has_more=False.
    await save_chat_messages(
        db=db_session, session_id=sid,
        user_message="Show all pages.",
        assistant_message=text_final,
        language="en", response_time_ms=10, officer_id=test_officer.officer_id,
        structured_context={
            "entity": "attachment",
            "document_ids": [str(doc.id)],
            "response_topic": "document_qa",
            "is_refusal": False,
            "prior_question": "Show all pages.",
            "pagination": cov_final["pagination"],
        },
    )

    # Now "Continue." must return the graceful post-last-part deterministic reply.
    plan_cont = await aq.plan_answer(
        db_session, test_officer, sid, "Continue.", parse_intent("Continue."), "en"
    )
    assert plan_cont is not None and plan_cont.kind == aq.KIND_DETERMINISTIC
    cont_text = plan_cont.text or ""
    assert "already been displayed" in cont_text.lower(), (
        f"Expected graceful 'already been displayed' message after final part, got:\n{cont_text[:200]}"
    )


# ── 14. Trailing OCR-failed page placeholder ──────────────────────────────────

def test_trailing_ocr_failed_page_renders_after_last_readable_page():
    """When the final page(s) fail OCR (no chunk after them), notice still appears."""
    mock_doc = MagicMock()
    mock_doc.id = uuid.uuid4()
    mock_doc.filename = "trailing_ocr.pdf"
    mock_doc.status_detail = "page(s) 3 had no selectable text and OCR could not read them either."

    ev1 = st.Evidence(
        document_id=str(mock_doc.id), filename="trailing_ocr.pdf", chunk_index=0,
        content="Page 1 content: Initial filing.",
        citation="trailing_ocr.pdf, page 1", location={"kind": "page", "page": 1},
    )
    ev2 = st.Evidence(
        document_id=str(mock_doc.id), filename="trailing_ocr.pdf", chunk_index=1,
        content="Page 2 content: Sketch measurements.",
        citation="trailing_ocr.pdf, page 2", location={"kind": "page", "page": 2},
    )
    text, cov = aq.render_content_dump([mock_doc], [ev1, ev2], "en")
    p1 = text.find("### Page 1")
    p2 = text.find("### Page 2")
    p3 = text.find("### Page 3")
    assert -1 not in (p1, p2, p3)
    assert p1 < p2 < p3
    assert "Extraction / OCR failed" in text[p3:]
    assert cov["status"] == "partial_truncated"


# ── 15. End-to-end process_chat pagination & Continue. cycle ──────────────────

@pytest.mark.asyncio
async def test_e2e_process_chat_pagination_and_continue_no_llm(
    db_session, test_officer, no_embeddings, monkeypatch
):
    from backend.services.chatbot.orchestrator import process_chat
    from backend.services import rag

    def _fail_llm(*args, **kwargs):
        pytest.fail("LLM must never be invoked during Full-Text pagination cycle")

    mock_llm = MagicMock()
    mock_llm.astream = AsyncMock(side_effect=_fail_llm)
    mock_llm.ainvoke = AsyncMock(side_effect=_fail_llm)
    monkeypatch.setattr(rag, "llm", mock_llm)

    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)

    sid, _doc = await _upload_bytes(
        db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes()
    )

    history = []
    # Turn 1: Initial full-text request -> Part 1 of K
    r1 = await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=list(history))
    assert r1["attachment_kind"] == aq.KIND_DETERMINISTIC
    assert "Part 1 of " in r1["response"]
    assert "Type **continue**" in r1["response"]
    total_parts = r1["coverage"]["pagination"]["total_parts"]
    assert total_parts >= 2
    history.extend([
        {"role": "user", "content": "Show all pages."},
        {"role": "assistant", "content": r1["response"], "intent": r1.get("intent")},
    ])

    # Advance sequentially with "Continue." across remaining parts.
    combined_responses = [r1["response"]]
    for expected_part in range(2, total_parts + 1):
        rk = await process_chat("Continue.", sid, test_officer, db_session, chat_history=list(history))
        assert rk["attachment_kind"] == aq.KIND_DETERMINISTIC
        assert f"Part {expected_part} of {total_parts}" in rk["response"], rk["response"][:200]
        combined_responses.append(rk["response"])
        history.extend([
            {"role": "user", "content": "Continue."},
            {"role": "assistant", "content": rk["response"], "intent": rk.get("intent")},
        ])

    # Last part must say "All K part(s) displayed."
    assert f"All {total_parts} part(s) displayed." in combined_responses[-1]

    # Every single page 1..8 must have been delivered across the parts in order.
    joined = "\n".join(combined_responses)
    for pno in range(1, 9):
        assert f"### Page {pno}" in joined
        assert f"BATCH_FACT_{pno}0{pno}" in joined

    # One more "Continue." after completion must return graceful completion notice.
    r_done = await process_chat("Continue.", sid, test_officer, db_session, chat_history=list(history))
    assert r_done["attachment_kind"] == aq.KIND_DETERMINISTIC
    assert "already been displayed" in r_done["response"].lower()


# ── 16. End-to-end process_chat_stream + "Show Page 2 again." ─────────────────

@pytest.mark.asyncio
async def test_e2e_stream_and_show_page_2_again_no_llm(
    db_session, test_officer, no_embeddings, monkeypatch
):
    import json as _json
    from backend.services.chatbot.orchestrator import process_chat, process_chat_stream
    from backend.services import rag

    def _fail_llm(*args, **kwargs):
        pytest.fail("LLM must never be invoked for Full-Text stream or positional repeat")

    mock_llm = MagicMock()
    mock_llm.astream = AsyncMock(side_effect=_fail_llm)
    monkeypatch.setattr(rag, "llm", mock_llm)

    sid, _doc = await _upload_bytes(
        db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes()
    )

    chunks = []
    coverage_ev = None
    async for raw_ev in process_chat_stream("Display the content.", sid, test_officer, db_session, chat_history=[]):
        line = raw_ev.decode("utf-8") if isinstance(raw_ev, bytes) else raw_ev
        for part in line.splitlines():
            if part.startswith("data: ") and part != "data: [DONE]":
                payload = _json.loads(part[6:])
                if "content" in payload:
                    chunks.append(payload["content"])
                if "coverage" in payload:
                    coverage_ev = payload["coverage"]

    stream_text = "".join(chunks)
    assert "### Page 1" in stream_text and "### Page 2" in stream_text
    assert "TEST-2026-ISD-001" in stream_text and "Carry the field book" in stream_text
    assert coverage_ev is not None and coverage_ev["status"] == "complete"

    # Follow up with "Show Page 2 again." -> deterministic Page 2 text.
    r2 = await process_chat(
        "Show Page 2 again.", sid, test_officer, db_session,
        chat_history=[
            {"role": "user", "content": "Display the content."},
            {"role": "assistant", "content": stream_text},
        ],
    )
    assert r2["attachment_kind"] == aq.KIND_DETERMINISTIC
    assert "Carry the field book" in r2["response"]


# ── 17. Large TXT (>20KB) auto-paginates under default settings ───────────────

@pytest.mark.asyncio
async def test_large_document_over_20kb_auto_paginates_under_defaults(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    # Build a synthetic ~28KB TXT file with 40 numbered lines/sections so it exceeds
    # FULL_TEXT_PART_MAX_CHARS (20,000) cleanly using production defaults.
    lines = [
        f"Record {i:03d}: Survey parcel {400 + i}/2A inspection verified by Ward Surveyor; "
        f"chaining length {10 + i}.5 metres along northern boundary stone B-{i:03d}, "
        f"remarks: boundary clear and demarcation stones intact across traverse point T-{i:03d}."
        for i in range(1, 160)
    ]
    big_txt = "\n".join(lines).encode("utf-8")
    assert len(big_txt) > aq.FULL_TEXT_PART_MAX_CHARS

    sid, _doc = await _upload_bytes(db_session, test_officer, "large_survey_register.txt", big_txt)
    plan = await aq.plan_answer(
        db_session, test_officer, sid, "Extract and display everything.", parse_intent("Extract and display everything."), "en"
    )
    assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC
    text, cov = await aq.execute_plan(plan, message="Extract and display everything.", language="en")
    assert cov["pagination"]["total_parts"] >= 2
    assert cov["pagination"]["has_more"] is True
    assert "Part 1 of " in text
    assert "Record 001" in text



# ── 14. "summarize ..." must not be rewritten into "explain ..." (a verbatim dump) ──

def test_summarize_document_is_not_rewritten_to_explain():
    from backend.services.chatbot import negq
    for q in ["summarize the entire document", "summarise this document", "summarize the file"]:
        assert negq.explain_rewrite(q) is None, q
    assert negq.explain_rewrite("explain ISD") == "what is ISD"  # glossary rewrite unchanged


# ═════════════════════════════════════════════════════════════════════════════
# P3.6 privacy-safe revalidation: synthetic fixtures, Tamil, integrity, cursor
# ═════════════════════════════════════════════════════════════════════════════

import types

P36_A = FIX / "p36_a_two_page.pdf"
P36_B = FIX / "p36_b_ten_page.pdf"
P36_C = FIX / "p36_c_forty_page.pdf"
P36_D = FIX / "p36_d_resume_nila.pdf"
P36_E_TXT = FIX / "p36_e_tamil_notes.txt"
P36_E_DOCX = FIX / "p36_e_tamil_notes.docx"

_WRAPPER_RE = re.compile(
    r"^(?:### |- Source:|---$|End of Part|Complete document contents|\*\*Part |Total pages:|"
    r"Extracted contents of|All \d+ part\(s\) displayed)")


def _words_delivered(responses):
    """Delivered text reduced to its source words: wrappers dropped, list bullets stripped."""
    out = []
    for resp in responses:
        for ln in resp.splitlines():
            s = ln.strip()
            if not s or _WRAPPER_RE.match(s):
                continue
            s = re.sub(r"^(?:[-*•]\s+)", "", s)
            out.extend(s.split())
    return out


def _words_source(raw: bytes, filename: str):
    d = doc_extract.extract(Path(filename).suffix.lower(), raw)
    out = []
    for seg in d.segments:
        for ln in seg.text.splitlines():
            s = re.sub(r"^(?:[-*•]\s+)", "", ln.strip())
            out.extend(s.split())
    return out


@pytest.fixture
def no_llm(monkeypatch):
    from backend.services import rag

    def _fail(*a, **k):
        pytest.fail("LLM must not be called for a deterministic full-document display")

    m = MagicMock()
    m.astream = AsyncMock(side_effect=_fail)
    m.ainvoke = AsyncMock(side_effect=_fail)
    monkeypatch.setattr(rag, "llm", m)


async def _display_all(db, officer, sid, first="Show all document contents.", limit=12):
    from backend.services.chatbot.orchestrator import process_chat
    res = [await process_chat(first, sid, officer, db, chat_history=[])]
    while res[-1].get("coverage", {}).get("pagination", {}).get("has_more") and len(res) < limit:
        res.append(await process_chat("Continue.", sid, officer, db, chat_history=[]))
    return res


# ── 18. Full-content intent: English, Tamil, Tanglish; kept apart from outline / summary / QA ──

@pytest.mark.parametrize("q", [
    "list all data", "display the content", "show all content", "show the entire document",
    "show the complete document", "display all information", "give me all contents",
    "show all pages", "extract and display everything", "show the full text",
    "display the content again",
    "முழு ஆவணத்தையும் காட்டு", "ஆவணத்தின் முழு உள்ளடக்கத்தை காட்டு", "அனைத்து தகவல்களையும் காட்டு",
    "எல்லா விவரங்களையும் காட்டுங்கள்",
    "full document kaattu", "ella data kaattu", "document muzhusa kaattu",
])
def test_full_content_phrases_recognised(q):
    assert aq.is_content_request(q), q
    assert aq._is_verbatim_content_request(q), q


@pytest.mark.parametrize("q", [
    "show the document outline", "list the section headings", "show the table of contents",
    "summarize the document", "give me a brief overview", "explain the key points",
    "what projects are described?", "what date is mentioned?", "what technologies are listed?",
    "ஆவணத்தின் சுருக்கம் சொல்லு", "document summary sollu", "இந்த ஆவணத்தில் என்ன திட்டங்கள் உள்ளன?",
])
def test_outline_summary_and_qa_are_not_full_content(q):
    assert not aq._is_verbatim_content_request(q), q


# ── 19. Ordered integrity on the 2-, 10- and 40-page synthetic PDFs ──────────

@pytest.mark.asyncio
@pytest.mark.parametrize("path,pages,min_parts", [(P36_A, 2, 1), (P36_B, 10, 1), (P36_C, 40, 3)])
async def test_synthetic_pdf_full_display_is_ordered_complete_and_llm_free(
    db_session, test_officer, no_embeddings, no_llm, path, pages, min_parts
):
    raw = path.read_bytes()
    sid, doc = await _upload_bytes(db_session, test_officer, path.name, raw)
    res = await _display_all(db_session, test_officer, sid)
    texts = [r["response"] for r in res]
    assert len(res) >= min_parts
    assert all(r["attachment_kind"] == aq.KIND_DETERMINISTIC for r in res)
    assert not res[-1]["coverage"]["pagination"]["has_more"]
    # the word sequence delivered == the word sequence extracted: nothing missing, repeated or reordered
    assert _words_delivered(texts) == _words_source(raw, path.name)
    joined = "\n".join(texts)
    heads = [int(n) for n in re.findall(r"^### Page (\d+)", joined, re.M)]
    assert heads == list(range(1, pages + 1)), "page headings repeated, skipped or out of order"
    if path is not P36_A:
        for i in range(1, pages + 1):
            for tag in (f"PAGE_{i:03d}_MARKER", f"UNIQUE_FACT_{i:03d}_A", f"UNIQUE_FACT_{i:03d}_B"):
                assert joined.count(tag) == 1, tag
        order = [joined.index(f"PAGE_{i:03d}_MARKER") for i in range(1, pages + 1)]
        assert order == sorted(order)
    assert f"Total pages: {pages}" in texts[0] or min_parts > 1


@pytest.mark.asyncio
async def test_forty_page_pdf_needs_several_parts_with_stated_ranges(
    db_session, test_officer, no_embeddings, no_llm
):
    sid, _ = await _upload_bytes(db_session, test_officer, P36_C.name, P36_C.read_bytes())
    res = await _display_all(db_session, test_officer, sid)
    n = res[0]["coverage"]["pagination"]["total_parts"]
    assert n >= 3 and len(res) == n
    for i, r in enumerate(res, 1):
        assert f"Part {i} of {n}" in r["response"]
        assert r["coverage"]["pagination"]["has_more"] == (i < n)
    assert f"All {n} part(s) displayed." in res[-1]["response"]


# ── 20. A page larger than one part is cut at stable offsets ─────────────────

def _fake_doc():
    return types.SimpleNamespace(id=uuid.uuid4(), filename="big.pdf", status_detail=None)


def _pages_ev(d, pages):
    return [st.Evidence(str(d.id), d.filename, i, txt, f"big.pdf, page {i + 1}",
                        {"kind": "page", "page": i + 1}) for i, txt in enumerate(pages)]


def _all_parts(d, ev):
    parts, covs, i = [], [], 0
    while True:
        text, cov = aq.render_content_dump([d], ev, "en", part_index=i)
        parts.append(text)
        covs.append(cov)
        if not cov["pagination"]["has_more"]:
            return parts, covs
        i += 1


def test_oversized_page_is_split_without_loss_or_overlap():
    d = _fake_doc()
    sentences = " ".join(f"Sentence number {i:05d} states fact {i * 3}." for i in range(1500))   # one 60 KB line
    rows = "\n".join(f"row {i:05d} " + ("x" * 60) for i in range(700))
    pages = ["Intro line page one", rows + "\n" + sentences, "Closing line page three"]
    parts, covs = _all_parts(d, _pages_ev(d, pages))
    assert len(parts) >= 4
    assert all(len(t) < aq.FULL_TEXT_PART_MAX_CHARS + 1500 for t in parts), "a part exceeded its budget"
    assert _words_delivered(parts) == " ".join(pages).split(), "text lost, repeated or reordered"
    assert "(continued" in "\n".join(parts)
    # a sentence is never cut in the middle: every segment of the long line ends at a sentence end
    for t in parts:
        for ln in t.splitlines():
            if ln.startswith("- Sentence number") and not ln.rstrip().endswith("."):
                pytest.fail("a sentence was split across segments")


def test_single_unbroken_token_longer_than_budget_is_kept_whole():
    d = _fake_doc()
    token = "L" * 45000
    parts, _ = _all_parts(d, _pages_ev(d, ["before", token, "after"]))
    assert any(token in t for t in parts), "the unbroken token was cut"
    assert _words_delivered(parts) == ["before", token, "after"]


def test_one_page_document_larger_than_a_part_paginates_with_page_and_offset_cursor():
    d = _fake_doc()
    page = "\n".join(f"line {i:05d} " + ("y" * 70) for i in range(1200))                  # ~96 KB on one page
    parts, covs = _all_parts(d, _pages_ev(d, [page]))
    assert len(parts) >= 5
    assert _words_delivered(parts) == page.split()
    starts = [c["pagination"]["start"] for c in covs]
    assert all(s[0] == 1 for s in starts) and [s[1] for s in starts] == sorted({s[1] for s in starts})
    for c, nxt in zip(covs, covs[1:]):
        assert c["pagination"]["next"]["offset"] == nxt["pagination"]["start"][1]
        assert c["pagination"]["next"]["page"] == 1 and c["pagination"]["document_ids"] == [str(d.id)]


def test_forty_pages_with_one_exceptionally_long_page_and_multiple_large_pages():
    d = _fake_doc()
    pages = [f"PAGE_{i:03d} fact {i * 11} " + "word " * 40 for i in range(1, 41)]
    pages[6] = "\n".join(f"big7 {j:05d} " + "z" * 60 for j in range(900))
    pages[19] = " ".join(f"Sentence {j:05d} ends here." for j in range(1500))
    pages[30] = "\n\n".join(f"Paragraph {j:04d}. " + "q" * 400 for j in range(120))
    parts, _ = _all_parts(d, _pages_ev(d, pages))
    joined = "\n".join(parts)
    assert [int(n) for n in re.findall(r"^### Page (\d+)", joined, re.M) if True][:1] == [1]
    assert _words_delivered(parts) == " ".join(pages).split()
    heads = []
    for n in re.findall(r"^### Page (\d+)", joined, re.M):
        if not heads or heads[-1] != int(n):
            heads.append(int(n))
    assert heads == list(range(1, 41))


def test_page_boundary_inside_a_sentence_and_numbered_lists_and_tables_survive():
    d = _fake_doc()
    pages = ["1. First item\n2. Second item\nThe sentence starts on page one and",
             "continues on page two. 3. Third item\nDesk | Items | Status\nNorth | 12 | Done"]
    parts, _ = _all_parts(d, _pages_ev(d, pages))
    assert _words_delivered(parts) == " ".join(pages).split()


# ── 21. Cursor: advances only after delivery; scoped to session, officer and file ──

@pytest.mark.asyncio
async def test_interrupted_delivery_does_not_advance_the_cursor(
    db_session, test_officer, no_embeddings, no_llm, monkeypatch
):
    from backend.services.chatbot.orchestrator import process_chat, process_chat_stream
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, _ = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    r1 = await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=[])
    assert "Part 1 of " in r1["response"]

    # the officer's connection drops after the first piece of Part 2
    agen = process_chat_stream("Continue.", sid, test_officer, db_session, chat_history=[])
    first = await agen.__anext__()
    assert b"content" in first
    await agen.aclose()

    # retry: the cursor is still after Part 1, so Part 2 is sent again in full
    r2 = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    assert "Part 2 of " in r2["response"], r2["response"][:120]
    r3 = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    assert "Part 3 of " in r3["response"]


@pytest.mark.asyncio
async def test_new_full_display_request_resets_the_cursor(
    db_session, test_officer, no_embeddings, no_llm, monkeypatch
):
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, _ = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=[])
    await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    again = await process_chat("Show all document contents.", sid, test_officer, db_session, chat_history=[])
    assert "Part 1 of " in again["response"]


@pytest.mark.asyncio
async def test_continue_in_a_fresh_chat_does_not_inherit_another_sessions_cursor(
    db_session, test_officer, no_embeddings, no_llm, monkeypatch
):
    from backend.services.chatbot.orchestrator import create_chat_session, process_chat
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, _ = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=[])
    other = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    r = await process_chat("Continue.", other, test_officer, db_session, chat_history=[])
    assert "Part 2 of" not in r["response"] and "BATCH_FACT" not in r["response"]


@pytest.mark.asyncio
async def test_other_officer_cannot_page_or_read_a_foreign_session(
    db_session, test_officer, secondary_officer, no_embeddings, no_llm, monkeypatch
):
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, _ = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=[])
    for q in ("Continue.", "Show all document contents."):
        r = await process_chat(q, sid, secondary_officer, db_session, chat_history=[])
        assert "BATCH_FACT" not in r["response"] and "### Page" not in r["response"], q


@pytest.mark.asyncio
async def test_continue_after_the_file_expired_never_pages_something_else(
    db_session, test_officer, no_embeddings, no_llm, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update
    from backend.models import ChatAttachment
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, doc = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=[])
    await db_session.execute(update(ChatAttachment).where(ChatAttachment.id == doc.id)
                             .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await db_session.commit()
    r = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    assert "BATCH_FACT" not in r["response"] and "### Page" not in r["response"]


@pytest.mark.asyncio
async def test_continue_with_two_files_uses_the_file_the_cursor_belongs_to(
    db_session, test_officer, no_embeddings, no_llm, monkeypatch
):
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, _ = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    await _upload_bytes(db_session, test_officer, P36_A.name, P36_A.read_bytes(), session_id=sid)
    r1 = await process_chat(f"Show all pages of {LONG_DOSSIER_PDF.name}", sid, test_officer, db_session, chat_history=[])
    assert "Part 1 of " in r1["response"]
    r2 = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    assert "Part 2 of " in r2["response"] and "ALPHA_END_MARKER" not in r2["response"]


# ── 22. Tamil and synthetic-resume coverage ──────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("path", [P36_E_TXT, P36_E_DOCX])
@pytest.mark.parametrize("q", ["முழு ஆவணத்தையும் காட்டு", "full document kaattu", "Show all content."])
async def test_tamil_document_full_display_keeps_every_line(
    db_session, test_officer, no_embeddings, no_llm, path, q
):
    from backend.services.chatbot.orchestrator import process_chat
    sid, _ = await _upload_bytes(db_session, test_officer, path.name, path.read_bytes())
    r = await process_chat(q, sid, test_officer, db_session, chat_history=[])
    assert r["attachment_kind"] == aq.KIND_DETERMINISTIC
    assert _words_delivered([r["response"]]) == _words_source(path.read_bytes(), path.name)
    assert "TAMIL_END_MARKER" in r["response"] and "குளக்கரை புனரமைப்பு" in r["response"]


@pytest.mark.asyncio
async def test_synthetic_resume_project_questions_then_full_display(
    db_session, test_officer, no_embeddings
):
    """Project extraction stays on the evidence path; only the last question is a verbatim dump."""
    from backend.services.rag import parse_intent
    sid, _ = await _upload_bytes(db_session, test_officer, P36_D.name, P36_D.read_bytes())
    for q in ("What projects are mentioned?", "List all projects in the document."):
        plan = await aq.plan_answer(db_session, test_officer, sid, q, parse_intent(q), "en")
        assert plan is not None
        assert plan.kind != aq.KIND_REFUSAL, q
    plan = await aq.plan_answer(db_session, test_officer, sid, "Show all extracted document contents.",
                                parse_intent("Show all extracted document contents."), "en")
    assert plan.kind == aq.KIND_DETERMINISTIC
    text, _cov = await aq.execute_plan(plan, message="Show all extracted document contents.", language="en")
    for name in ("Harvest Planner", "Bus Arrival Board", "Library Shelf Locator", "NA-LATE-9917"):
        assert name in text
    assert text.index("Harvest Planner") < text.index("Bus Arrival Board") < text.index("Library Shelf Locator")
