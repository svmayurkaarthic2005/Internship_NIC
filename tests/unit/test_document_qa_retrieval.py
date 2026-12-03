"""Uploaded-document QA: extraction, chunking, section retrieval, follow-ups, LLM failures, isolation.

Regression for the reported failure: after uploading a resume, "What projects has she worked on?"
answered "I could not find this in the uploaded document." and "projects" answered "The model
stopped responding". Fixtures: tests/fixtures/docqa/resume_kavya.{txt,docx,pdf} (a fictional
person; rebuild with tests/fixtures/docqa/make_resume_fixtures.py). No test here calls the LLM.
"""
import asyncio
import io
import uuid
from pathlib import Path

import pytest

from backend.config import settings
from backend.services import attachment_store as st
from backend.services import doc_extract, llm_gate
from backend.services.chatbot import attachment_qa as aq

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "docqa"
PROJECTS = ["Smart Irrigation Scheduler", "Hospital Bed Availability Dashboard",
            "Land Records Digitisation Pipeline", "Public Transport Delay Predictor",
            "Volunteer Shift Planner"]
SEVEN = ["What projects has she worked on?", "Projects",
         "List all the projects mentioned in the document.", "Describe the first project.",
         "What technologies were used in the second project?", "Which projects involved Python?",
         "Summarize her project experience."]
FORMATS = [".txt", ".docx", ".pdf"]


def _chunks(ext):
    raw = (FIX / f"resume_kavya{ext}").read_bytes()
    doc = doc_extract.extract(ext, raw)
    built = st.build_chunks(f"resume_kavya{ext}", doc.segments)
    return doc, [(i, t, doc_extract.citation_label(f"resume_kavya{ext}", loc))
                 for i, (t, loc) in enumerate(built)]


# ── extraction and chunking ──────────────────────────────────────────────────

@pytest.mark.parametrize("ext", FORMATS)
def test_extraction_is_complete(ext):
    doc, chunks = _chunks(ext)
    text = "\n".join(s.text for s in doc.segments)
    assert not doc.truncated
    for name in PROJECTS + ["CERTIFICATIONS", "Twilio"]:      # first project to last section
        assert name in text, name


def test_pdf_keeps_page_numbers_and_projects_are_on_a_later_page():
    doc, chunks = _chunks(".pdf")
    pages = {s.location.get("page") for s in doc.segments}
    assert pages == {1, 2, 3}
    first_chunk = chunks[0][1]
    assert not any(p in first_chunk for p in PROJECTS)
    assert any("page 3" in c for _i, t, c in chunks if PROJECTS[0] in t)


def test_docx_project_list_spans_two_chunks():
    # the case the old retrieval missed: three projects sit in a chunk with no word "project"
    _doc, chunks = _chunks(".docx")
    holders = {i for i, t, _c in chunks for p in PROJECTS if p in t}
    assert len(holders) == 2


def test_empty_file_and_unsupported_types_are_rejected():
    with pytest.raises(doc_extract.ExtractionError):
        doc_extract.validate_signature(".txt", b"")
    with pytest.raises(doc_extract.UnsupportedFile):
        doc_extract.validate_signature(".png", b"\x89PNG\r\n\x1a\n....")
    with pytest.raises(doc_extract.UnsupportedFile):
        doc_extract.extract(".xls", b"anything")


def test_scanned_pdf_page_is_read_by_ocr():
    import shutil
    if not shutil.which("tesseract"):
        pytest.skip("Tesseract is not installed")
    from fpdf import FPDF
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1400, 300), "white")
    try:
        font = ImageFont.truetype("arial.ttf", 64)
    except OSError:
        pytest.skip("no TrueType font to draw the scan with")
    ImageDraw.Draw(img).text((40, 100), "PROJECT ORCHID PIPELINE", fill="black", font=font)
    # Tesseract itself must be able to load the app's languages here; a sandbox that cannot read
    # TESSDATA_PREFIX is an environment gap, not an OCR regression in doc_extract.
    import pytesseract
    from backend.ingest import OCR_LANG_TESSERACT
    try:
        pytesseract.image_to_string(img, lang=OCR_LANG_TESSERACT)
    except pytesseract.TesseractError as e:
        pytest.skip(f"Tesseract cannot load {OCR_LANG_TESSERACT} here: {str(e)[:120]}")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pdf = FPDF()
    pdf.add_page()
    pdf.image(io.BytesIO(buf.getvalue()), x=10, y=10, w=190)
    doc = doc_extract.extract(".pdf", bytes(pdf.output()))
    assert doc.ocr_pages == [1]
    assert "ORCHID" in " ".join(s.text for s in doc.segments).upper()


# ── the evidence floor ───────────────────────────────────────────────────────

def test_word_forms():
    assert st._word_forms("projects") >= {"projects", "project"}
    assert "work" in st._word_forms("worked")
    assert "technolog" in st._word_forms("technologies")
    assert st._word_forms("used") == {"used"}          # no 2-letter stem
    assert st._word_forms("பட்டா") == {"பட்டா"}         # English only


@pytest.mark.parametrize("ext", FORMATS)
def test_question_frame_words_no_longer_sink_the_score(ext):
    _doc, chunks = _chunks(ext)
    best = max(st.lexical_score("What projects has she worked on?", t) for _i, t, _c in chunks)
    assert best >= settings.UPLOAD_MIN_EVIDENCE_SCORE        # was 0.25: she/has/worked counted


def test_genuinely_absent_information_still_scores_zero():
    _doc, chunks = _chunks(".pdf")
    for q in ("What is her Aadhaar number?", "aadhaar number", "What is her blood group?"):
        assert max(st.lexical_score(q, t) for _i, t, _c in chunks) < settings.UPLOAD_MIN_EVIDENCE_SCORE
        assert st.find_sections(q, chunks) == []


# ── section retrieval ────────────────────────────────────────────────────────

@pytest.mark.parametrize("ext", FORMATS)
@pytest.mark.parametrize("question", SEVEN)
def test_the_seven_questions_reach_the_whole_projects_section(ext, question):
    _doc, chunks = _chunks(ext)
    sections = st.find_sections(question, chunks)
    assert sections, question
    top = sections[0]
    assert top["heading"] == "PROJECTS"
    for name in PROJECTS:
        assert name in top["text"]
    assert "CERTIFICATIONS" not in top["text"]                 # stops at the next title
    assert top["text"].count(PROJECTS[0]) == 1                 # chunk overlap not repeated


def test_section_carries_every_chunk_citation_it_spans():
    _doc, chunks = _chunks(".docx")
    sec = st.find_sections("projects", chunks)[0]
    assert len(sec["chunks"]) == 2 and len(sec["citations"]) == 2


def test_long_section_is_cut_and_says_so():
    body = "\n".join(f"- item {i} " + "x" * 80 for i in range(80))
    chunks = [(0, f"INTRO\nhello\nPROJECTS\n{body}\nREFERENCES\nnone", "f.txt, lines 1-90")]
    sec = st.find_sections("projects", chunks)[0]
    assert sec["cut"] and len(sec["text"]) <= st.SECTION_MAX_CHARS


def test_numbered_entry_is_its_own_section():
    _doc, chunks = _chunks(".txt")
    sec = st.find_sections("Tell me about the irrigation scheduler", chunks)[0]
    assert sec["text"].startswith("1. Smart Irrigation Scheduler")
    assert "Hospital Bed" not in sec["text"]


def test_merge_evidence_dedupes_and_caps():
    def ev(i, kind="lines", n=100, **loc):
        return st.Evidence(document_id="d", filename="f", chunk_index=i, content="x" * n,
                           citation="c", location={"kind": kind, **loc}, score=1, lexical=1)
    section = ev(1, kind="section", heading="PROJECTS", chunks=[1, 2])
    out = aq.merge_evidence([ev(1), ev(3)], [section, ev(3), ev(4, n=10_000)])
    assert out[0] is section                      # sections lead
    assert [e.chunk_index for e in out[1:]] == [3]  # 1 covered by the section, 3 once, 4 too big


# ── follow-ups ───────────────────────────────────────────────────────────────

def test_followup_topic_rules():
    ok = {"response_topic": "document_qa", "is_refusal": False, "prior_question": "List her projects."}
    assert aq.followup_topic("Tell me more about the second one.", ok) == "List her projects."
    assert aq.followup_topic("Which technologies did she use?", ok) == "List her projects."
    assert aq.followup_topic("What is the education section?", ok) is None      # names its subject
    assert aq.followup_topic("Tell me more about it", {**ok, "is_refusal": True}) is None
    assert aq.followup_topic("Tell me more about it", None) is None
    assert aq.followup_topic("Tell me more about it", {**ok, "response_topic": "evidence_refusal"}) is None


def test_prompt_carries_the_earlier_turn_only_as_reference():
    e = st.Evidence(document_id="d", filename="f.pdf", chunk_index=0, content="PROJECTS\n1. A",
                    citation="f.pdf, page 3", location={"kind": "page", "page": 3})
    p = aq.build_prompt("Tell me more about the second one.", "en", [e],
                        earlier=("List her projects.", "1. A 2. B"))
    assert "EARLIER IN THIS CONVERSATION" in p and "take every fact from the EVIDENCE" in p
    assert p.index("EARLIER IN THIS") < p.index("=== EVIDENCE ===")
    assert "EARLIER IN THIS" not in aq.build_prompt("x", "en", [e])


# ── LLM failures ─────────────────────────────────────────────────────────────

def test_first_token_deadline_grows_with_the_prompt():
    assert llm_gate.first_token_deadline(0) == settings.LLM_FIRST_TOKEN_TIMEOUT_SECONDS
    big = llm_gate.first_token_deadline(12_000)
    assert big > settings.LLM_FIRST_TOKEN_TIMEOUT_SECONDS
    assert big == pytest.approx(3000 / settings.LLM_PROMPT_TOKENS_PER_SECOND)


class _FakeLLM:
    def __init__(self, chunks=(), first_delay=0.0, raise_exc=None):
        self.chunks, self.first_delay, self.raise_exc = list(chunks), first_delay, raise_exc
        self.calls = 0

    async def astream(self, prompt):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        for i, c in enumerate(self.chunks):
            if i == 0 and self.first_delay:
                await asyncio.sleep(self.first_delay)
            if c is None:
                await asyncio.sleep(10)
            yield type("C", (), {"content": c})()

    async def ainvoke(self, prompt):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        return type("R", (), {"content": "ok", "usage_metadata": None})()


async def _collect(gen):
    return "".join([c async for c in gen])


@pytest.mark.asyncio
async def test_stream_that_never_starts_says_so(monkeypatch):
    from backend.services import rag, rag_llm
    monkeypatch.setattr(settings, "LLM_FIRST_TOKEN_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(settings, "LLM_PROMPT_TOKENS_PER_SECOND", 1e9)
    monkeypatch.setattr(rag, "llm", _FakeLLM(["late"], first_delay=1.0))
    out = await _collect(rag_llm.call_llama_stream("short prompt"))
    assert out == rag_llm._NO_START_TEXT                  # not "cut short": nothing was written


@pytest.mark.asyncio
async def test_stream_that_stops_midway_is_cut_short(monkeypatch):
    from backend.services import rag, rag_llm
    monkeypatch.setattr(settings, "LLM_STREAM_IDLE_SECONDS", 0.05)
    monkeypatch.setattr(rag, "llm", _FakeLLM(["The projects are", None]))
    out = await _collect(rag_llm.call_llama_stream("p"))
    assert out.startswith("The projects are") and rag_llm._STALLED_TEXT in out


@pytest.mark.asyncio
async def test_http_read_timeout_is_a_timeout_and_is_not_retried(monkeypatch):
    import httpx
    from backend.services import rag, rag_llm
    fake = _FakeLLM(raise_exc=httpx.ReadTimeout(""))     # str() is empty, as in the incident
    monkeypatch.setattr(rag, "llm", fake)
    assert await rag_llm.call_llama("p") == rag_llm._SLOW_TEXT
    assert fake.calls == 1
    fake2 = _FakeLLM(raise_exc=httpx.ReadTimeout(""))
    monkeypatch.setattr(rag, "llm", fake2)
    assert await _collect(rag_llm.call_llama_stream("p")) == rag_llm._NO_START_TEXT


@pytest.mark.asyncio
async def test_connection_failure_is_retried_then_reported(monkeypatch):
    import httpx
    from backend.services import rag, rag_llm
    monkeypatch.setattr(rag_llm, "INITIAL_RETRY_DELAY", 0)
    fake = _FakeLLM(raise_exc=httpx.ConnectError("connection refused"))
    monkeypatch.setattr(rag, "llm", fake)
    out = await rag_llm.call_llama("p")
    assert "error" in out.lower() and fake.calls == rag_llm.MAX_LLM_RETRIES + 1


def test_http_client_timeout_sits_above_the_app_deadlines():
    from backend.services import rag_llm
    t = rag_llm.llm.client_kwargs["timeout"]
    assert t > settings.LLM_TIMEOUT_SECONDS and t > settings.LLM_STREAM_TOTAL_SECONDS


# ── against the database: plan_answer end to end, and isolation ─────────────

async def _upload(db, officer, ext=".pdf", session_id=None):
    from backend.services.chatbot.orchestrator import create_chat_session
    sid = session_id or str((await create_chat_session(db, str(officer.officer_id))).id)
    raw = (FIX / f"resume_kavya{ext}").read_bytes()
    doc = await st.save_document(db, officer.officer_id, sid, f"resume_kavya{ext}", ext,
                                 "application/octet-stream", raw, doc_extract.extract(ext, raw))
    await db.commit()
    return sid, doc


@pytest.fixture
def no_embeddings(monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)


async def _plan(db, officer, sid, q):
    return await aq.plan_answer(db, officer, sid, q, "general_query", "en")


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", FORMATS)
async def test_seven_questions_get_grounded_project_evidence(db_session, test_officer, no_embeddings, ext):
    sid, _doc = await _upload(db_session, test_officer, ext)
    for q in SEVEN:
        plan = await _plan(db_session, test_officer, sid, q)
        assert plan is not None and plan.kind == aq.KIND_ANSWER, (q, plan and plan.text[:120])
        evidence = plan.prompt.split("=== EVIDENCE ===")[1]
        for name in PROJECTS:
            assert name in evidence, (q, name)
        assert len(evidence) < aq.EVIDENCE_MAX_CHARS + 1500     # bounded prompt


@pytest.mark.asyncio
async def test_whole_document_summary_still_lists_sections(db_session, test_officer, no_embeddings):
    sid, _doc = await _upload(db_session, test_officer, ".txt")
    plan = await _plan(db_session, test_officer, sid, "Summarize the document")
    assert plan.kind == aq.KIND_DETERMINISTIC and "sections" in plan.text


@pytest.mark.asyncio
async def test_absent_information_is_refused_without_the_llm(db_session, test_officer, no_embeddings):
    sid, _doc = await _upload(db_session, test_officer, ".pdf")
    plan = await _plan(db_session, test_officer, sid, "What is her Aadhaar number in the document?")
    assert plan.kind == aq.KIND_REFUSAL and plan.prompt is None


@pytest.mark.asyncio
async def test_followup_chain_keeps_the_document_subject(db_session, test_officer, no_embeddings):
    from backend.services.chatbot.orchestrator import save_chat_messages
    sid, _doc = await _upload(db_session, test_officer, ".docx")
    first = await _plan(db_session, test_officer, sid, "List her projects.")
    assert first.kind == aq.KIND_ANSWER
    await save_chat_messages(db=db_session, session_id=sid, user_message="List her projects.",
                             assistant_message="1. Smart Irrigation Scheduler 2. Hospital Bed Availability Dashboard",
                             language="en", response_time_ms=1, officer_id=test_officer.officer_id,
                             structured_context={"entity": "attachment", "document_ids": first.document_ids,
                                                 **first.extra})
    second = await _plan(db_session, test_officer, sid, "Tell me more about the second one.")
    assert second.kind == aq.KIND_ANSWER
    assert "Officer asked: List her projects." in second.prompt
    assert "Hospital Bed Availability Dashboard" in second.prompt.split("=== EVIDENCE ===")[1]
    assert second.extra["prior_question"].startswith("List her projects.")


@pytest.mark.asyncio
async def test_new_chat_and_other_officer_see_no_document(db_session, test_officer, secondary_officer,
                                                          no_embeddings):
    from backend.services.chatbot.orchestrator import create_chat_session
    sid, doc = await _upload(db_session, test_officer, ".pdf")
    other_sid = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    assert await st.active_documents(db_session, test_officer.officer_id, other_sid) == []
    assert await _plan(db_session, test_officer, other_sid, "What projects has she worked on?") is None
    # another officer naming this session (and this document's id) reaches nothing
    assert await st.active_documents(db_session, secondary_officer.officer_id, sid) == []
    assert await st.retrieve_evidence(db_session, secondary_officer.officer_id, sid, [doc.id], "projects") == []
    assert await st.section_evidence(db_session, secondary_officer.officer_id, sid, [doc.id], "projects") == []
    assert await _plan(db_session, secondary_officer, sid, "projects") is None


@pytest.mark.asyncio
async def test_two_documents_ask_which_one(db_session, test_officer, no_embeddings):
    sid, _doc = await _upload(db_session, test_officer, ".pdf")
    await _upload(db_session, test_officer, ".txt", session_id=sid)
    plan = await _plan(db_session, test_officer, sid, "What projects has she worked on in the document?")
    assert plan.kind == aq.KIND_CLARIFY and "resume_kavya.pdf" in plan.text


@pytest.mark.asyncio
async def test_deleted_document_is_no_longer_retrieved(db_session, test_officer, no_embeddings):
    sid, doc = await _upload(db_session, test_officer, ".pdf")
    assert await st.delete_document(db_session, test_officer.officer_id, sid, doc.id)
    await db_session.commit()
    assert await st.section_evidence(db_session, test_officer.officer_id, sid, [doc.id], "projects") == []
    assert await st.retrieve_evidence(db_session, test_officer.officer_id, sid, [doc.id], "projects") == []


# ── outline detection vs. content-dump routing (Bug A & Bug B regressions) ───

SIS_MEMO = Path(__file__).resolve().parents[2] / "backend" / "test_fixtures" / "sis_field_visit_memo.pdf"


async def _upload_bytes(db, officer, filename: str, raw: bytes, session_id=None):
    from backend.services.chatbot.orchestrator import create_chat_session
    sid = session_id or str((await create_chat_session(db, str(officer.officer_id))).id)
    ext = Path(filename).suffix.lower()
    doc = await st.save_document(
        db, officer.officer_id, sid, filename, ext,
        "application/octet-stream", raw, doc_extract.extract(ext, raw),
    )
    await db.commit()
    return sid, doc


@pytest.mark.asyncio
async def test_wrapped_sis_memo_sentence_is_not_treated_as_heading(db_session, test_officer, no_embeddings):
    raw = SIS_MEMO.read_bytes()
    sid, doc = await _upload_bytes(db_session, test_officer, "sis_field_visit_memo.pdf", raw)
    outline = await st.document_outline(db_session, test_officer.officer_id, sid, [doc.id])
    heads = outline.get(str(doc.id)) or []
    assert not any("Carry the field book" in h for h in heads)
    assert len(heads) < 2


@pytest.mark.asyncio
async def test_genuine_headings_including_numbered_and_short_titles_preserved(db_session, test_officer, no_embeddings):
    sid, doc = await _upload(db_session, test_officer, ".pdf")
    outline = await st.document_outline(db_session, test_officer.officer_id, sid, [doc.id])
    heads = outline.get(str(doc.id)) or []
    for expected in ("PROFILE", "WORK EXPERIENCE", "PROJECTS", "Smart Irrigation Scheduler (2023)", "CERTIFICATIONS"):
        assert expected in heads
    # Comma/digit prose lines must not be mistaken for section headings in outline
    assert not any("Senior Software Engineer, Meridian" in h for h in heads)


@pytest.mark.asyncio
@pytest.mark.parametrize("q", [
    "Show the document outline.",
    "List the section headings.",
    "What are the sections in this PDF?",
    "Give me the table of contents.",
])
async def test_explicit_outline_requests_return_valid_outline_for_structured_doc(
    db_session, test_officer, no_embeddings, q
):
    from backend.services.rag import parse_intent
    txt = b"OVERVIEW\nSummary of case.\n\nFIELD CHECKLIST\nVerify survey stones and measurements.\n"
    sid, _doc = await _upload_bytes(db_session, test_officer, "structured_guide.txt", txt)
    intent = parse_intent(q)
    plan = await aq.plan_answer(db_session, test_officer, sid, q, intent, "en")
    assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC
    assert "sections:" in plan.text and "OVERVIEW" in plan.text and "FIELD CHECKLIST" in plan.text


@pytest.mark.asyncio
@pytest.mark.parametrize("q", [
    "List all data.",
    "Show all information",
    "Show all the information in the document.",
    "Summarize the entire document.",
    "Explain all the contents.",
    "What information does this file contain?",
])
async def test_content_dump_requests_return_document_contents_for_short_sis_memo(
    db_session, test_officer, no_embeddings, q
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, "sis_field_visit_memo.pdf", SIS_MEMO.read_bytes())
    intent = parse_intent(q)
    plan = await aq.plan_answer(db_session, test_officer, sid, q, intent, "en")
    assert plan is not None
    assert "has 2 sections" not in (plan.text or "")
    if "summar" in q.lower():
        assert plan.kind == aq.KIND_ANSWER
        evidence = plan.prompt.split("=== EVIDENCE ===")[1]
        assert "TEST-2026-ISD-001" in evidence
        assert "Carry the field book" in evidence
        assert "sis_field_visit_memo.pdf, page 1" in evidence
        assert "sis_field_visit_memo.pdf, page 2" in evidence
        assert len(plan.expected_evidences) == 2
    else:
        assert plan.kind == aq.KIND_DETERMINISTIC
        assert plan.prompt is None
        assert "TEST-2026-ISD-001" in plan.text
        assert "Carry the field book" in plan.text
        assert "sis_field_visit_memo.pdf, page 1" in plan.text
        assert "sis_field_visit_memo.pdf, page 2" in plan.text
        assert plan.extra["coverage"]["status"] == "complete"


@pytest.mark.asyncio
async def test_summarize_entire_document_on_structured_doc_uses_extracted_text(
    db_session, test_officer, no_embeddings
):
    sid, _doc = await _upload(db_session, test_officer, ".txt")
    plan = await aq.plan_answer(db_session, test_officer, sid, "Summarize the entire document.", "general_query", "en")
    assert plan is not None and plan.kind == aq.KIND_ANSWER
    evidence = plan.prompt.split("=== EVIDENCE ===")[1]
    assert "KAVYA RAMESH" in evidence and "Smart Irrigation Scheduler" in evidence


@pytest.mark.asyncio
async def test_short_document_content_dump_includes_all_chunks_past_top_k(
    db_session, test_officer, no_embeddings
):
    # 8 short sections -> 8 small chunks (~1200 chars total <= EVIDENCE_MAX_CHARS), > UPLOAD_RETRIEVAL_TOP_K (6)
    lines = "\n\n".join(f"Section {i}: detail item-{i} data record." for i in range(1, 9))
    raw = lines.encode("utf-8")
    from backend.services.chatbot.orchestrator import create_chat_session
    from backend.services.doc_extract import ExtractedDocument, Segment
    sid = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    segs = [Segment(text=f"Page {i} information data fact-{i}.", location={"kind": "page", "page": i}) for i in range(1, 9)]
    doc = await st.save_document(
        db_session, test_officer.officer_id, sid, "eight_short_pages.pdf", ".pdf",
        "application/pdf", raw, ExtractedDocument(segments=segs, page_count=8),
    )
    await db_session.commit()
    plan = await aq.plan_answer(
        db_session, test_officer, sid, "What information does this file contain?", "general_query", "en"
    )
    assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC
    assert plan.prompt is None
    for i in range(1, 9):
        assert f"fact-{i}" in plan.text
        assert f"eight_short_pages.pdf, page {i}" in plan.text


@pytest.mark.asyncio
async def test_large_document_uses_bounded_retrieval_without_truncating_relevant_section(
    db_session, test_officer, no_embeddings
):
    filler = "\n".join(f"Background paragraph {i}: routine procedural note without keywords." for i in range(180))
    big_txt = (
        f"INTRO\nOpening overview paragraph.\n\n{filler}\n\n"
        "COMPENSATION\nKey compensation award amount is Rs 50000 for parcel 91/2.\n\n"
        "APPENDIX\nFinal closing audit remark."
    ).encode("utf-8")
    sid, _doc = await _upload_bytes(db_session, test_officer, "large_manual.txt", big_txt)
    content_plan = await aq.plan_answer(
        db_session, test_officer, sid, "Summarize the entire document.", "general_query", "en"
    )
    assert content_plan is not None and content_plan.kind == aq.KIND_ANSWER
    ev_text = content_plan.prompt.split("=== EVIDENCE ===")[1]
    assert len(ev_text) <= aq.EVIDENCE_MAX_CHARS + 1500
    assert "Opening overview" in ev_text and "Final closing audit remark" in ev_text

    sec_plan = await aq.plan_answer(
        db_session, test_officer, sid, "What is the compensation?", "general_query", "en"
    )
    assert sec_plan is not None and sec_plan.kind == aq.KIND_ANSWER
    assert "Rs 50000 for parcel 91/2" in sec_plan.prompt


@pytest.mark.asyncio
async def test_targeted_questions_on_memo_and_db_field_visits_isolation(
    db_session, test_officer, no_embeddings
):
    from backend.services.chatbot.orchestrator import save_chat_messages
    from backend.services.rag import parse_intent
    sid, doc = await _upload_bytes(db_session, test_officer, "sis_field_visit_memo.pdf", SIS_MEMO.read_bytes())

    p_page2 = await aq.plan_answer(db_session, test_officer, sid, "What happened on page two?", "general_query", "en")
    assert p_page2 is not None and p_page2.kind == aq.KIND_ANSWER
    assert "sis_field_visit_memo.pdf, page 2" in p_page2.prompt and "field book" in p_page2.prompt

    # Mark attachment conversation active (as happens after previous turns)
    await save_chat_messages(
        db=db_session, session_id=sid, user_message="List all data.",
        assistant_message="Test-only case TEST-2026-ISD-001...", language="en", response_time_ms=1,
        officer_id=test_officer.officer_id,
        structured_context={"entity": "attachment", "document_ids": [str(doc.id)],
                            "response_topic": "document_qa", "is_refusal": False, "prior_question": "List all data."},
    )

    p_fv = await aq.plan_answer(
        db_session, test_officer, sid,
        "What information is available about the field visit?",
        parse_intent("What information is available about the field visit?"), "en",
    )
    assert p_fv is not None and p_fv.kind == aq.KIND_ANSWER
    assert "TEST-2026-ISD-001" in p_fv.prompt

    # Genuine officer register field-visit query must STILL route to live PostgreSQL handler (plan is None)
    p_db = await aq.plan_answer(
        db_session, test_officer, sid,
        "Show my completed field visits",
        parse_intent("Show my completed field visits"), "en",
    )
    assert p_db is None


@pytest.mark.asyncio
async def test_plain_memo_outline_request_returns_page_outline_without_fake_heading(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, "sis_field_visit_memo.pdf", SIS_MEMO.read_bytes())
    q = "Show the document outline."
    plan = await aq.plan_answer(db_session, test_officer, sid, q, parse_intent(q), "en")
    assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC
    assert "Carry the field book" not in plan.text
    assert "page 1" in plan.text and "page 2" in plan.text


def test_build_prompt_single_vs_multi_file_and_content_dump_rules():
    e1 = st.Evidence(document_id="d1", filename="sis_field_visit_memo.pdf", chunk_index=0,
                     content="Page 1 text", citation="sis_field_visit_memo.pdf, page 1",
                     location={"kind": "page", "page": 1})
    e2 = st.Evidence(document_id="d1", filename="sis_field_visit_memo.pdf", chunk_index=1,
                     content="Page 2 text", citation="sis_field_visit_memo.pdf, page 2",
                     location={"kind": "page", "page": 2})
    single_prompt = aq.build_prompt("show all data", "en", [e1, e2])
    assert "[1 attached file: sis_field_visit_memo.pdf — all 2 excerpt(s) below" in single_prompt
    assert 'NEVER say "two files"' in single_prompt
    assert "Do not merge facts from different files" not in single_prompt
    assert "Do NOT compress multiple facts into a short one-sentence summary" in single_prompt

    e_other = st.Evidence(document_id="d2", filename="other.pdf", chunk_index=0,
                          content="Other text", citation="other.pdf, page 1",
                          location={"kind": "page", "page": 1})
    multi_prompt = aq.build_prompt("Compare them", "en", [e1, e_other])
    assert "[2 attached files: sis_field_visit_memo.pdf, other.pdf]" in multi_prompt
    assert "Do not merge facts from different files without naming each file." in multi_prompt


# ── complete content coverage, batching, & incomplete-generation detection ───

FIVE_PAGE_PDF = FIX / "sis_five_page_survey_pack.pdf"
TABLE_BULLETS_DOCX = FIX / "sis_table_and_bullets_pack.docx"
LONG_DOSSIER_PDF = FIX / "sis_long_dossier_pack.pdf"


@pytest.mark.asyncio
async def test_five_page_pdf_content_dumps_cover_every_page_deterministically(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    raw = FIVE_PAGE_PDF.read_bytes()
    extracted = doc_extract.extract(".pdf", raw)
    assert extracted.page_count == 5
    sid, _doc = await _upload_bytes(db_session, test_officer, FIVE_PAGE_PDF.name, raw)

    expected_facts = [
        "PACK-2026-FIV-001",        # Page 1
        "ETS-902",                  # Page 2
        "Tank Bund Restoration Scheme",  # Page 3
        "CH-88412",                 # Page 4
        "FINAL_PAGE_MARKER_991",    # Page 5
    ]
    for q in ("Show all data.", "List all information.", "Show all the information in this document."):
        plan = await aq.plan_answer(db_session, test_officer, sid, q, parse_intent(q), "en")
        assert plan is not None and plan.kind == aq.KIND_DETERMINISTIC
        text, cov = await aq.execute_plan(plan, message=q, language="en")
        assert cov["status"] == "complete"
        for fact in expected_facts:
            assert fact in text, (q, fact)
        for pno in range(1, 6):
            assert f"### Page {pno}" in text
            assert f"{FIVE_PAGE_PDF.name}, page {pno}" in text


@pytest.mark.asyncio
async def test_five_page_pdf_projects_final_page_and_followup_context(
    db_session, test_officer, no_embeddings
):
    from backend.services.chatbot.orchestrator import save_chat_messages
    from backend.services.rag import parse_intent

    sid, doc = await _upload_bytes(db_session, test_officer, FIVE_PAGE_PDF.name, FIVE_PAGE_PDF.read_bytes())

    # 1. Projects list
    p_proj = await aq.plan_answer(db_session, test_officer, sid, "List all projects.", parse_intent("List all projects."), "en")
    assert p_proj is not None and p_proj.kind == aq.KIND_ANSWER
    ev_proj = p_proj.prompt.split("=== EVIDENCE ===")[1]
    for pname in ("Tank Bund Restoration Scheme", "Storm Water Drain Mapping", "FMB Vector Digitization Drive"):
        assert pname in ev_proj

    # Persist first answer and verify follow-up retains document context
    first_text, _ = aq.render_content_dump([doc], await st.document_chunks(db_session, test_officer.officer_id, sid, [doc.id]), "en")
    await save_chat_messages(
        db=db_session, session_id=sid, user_message="Show all data.", assistant_message=first_text,
        language="en", response_time_ms=5, officer_id=test_officer.officer_id,
        structured_context={"entity": "attachment", "document_ids": [str(doc.id)],
                            "response_topic": "document_qa", "is_refusal": False, "prior_question": "Show all data."},
    )

    # 2. Explain final page / last page -> dynamically resolves to Page 5
    for fq in ("Explain the final page.", "What is on the last page?"):
        p_final = await aq.plan_answer(db_session, test_officer, sid, fq, parse_intent(fq), "en")
        assert p_final is not None
        combined = p_final.text or p_final.prompt or ""
        assert "ORDER-5509-FINAL" in combined and "FINAL_PAGE_MARKER_991" in combined
        assert f"{FIVE_PAGE_PDF.name}, page 5" in combined


@pytest.mark.asyncio
async def test_docx_tables_and_bullet_lists_covered_in_full_and_multi_chunk(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, TABLE_BULLETS_DOCX.name, TABLE_BULLETS_DOCX.read_bytes())

    plan_all = await aq.plan_answer(db_session, test_officer, sid, "List all information.", parse_intent("List all information."), "en")
    assert plan_all is not None and plan_all.kind == aq.KIND_DETERMINISTIC
    for needle in ("Steel measuring tape (30m)", "Canal Bund Alignment", "Lot-A", "305/1A", "Lot-B", "Pending Sketch", "table 1"):
        assert needle in plan_all.text, needle

    plan_proj = await aq.plan_answer(db_session, test_officer, sid, "List all projects.", parse_intent("List all projects."), "en")
    assert plan_proj is not None and plan_proj.kind == aq.KIND_ANSWER
    assert "Canal Bund Alignment" in plan_proj.prompt and "Ward 108 Contour Grid" in plan_proj.prompt


@pytest.mark.asyncio
async def test_large_document_summarize_uses_bounded_batches_and_covers_all_pages(
    db_session, test_officer, no_embeddings, monkeypatch
):
    from backend.services import rag, rag_llm
    raw = LONG_DOSSIER_PDF.read_bytes()
    doc_ex = doc_extract.extract(".pdf", raw)
    assert doc_ex.page_count == 8 and doc_ex.char_count > aq.EVIDENCE_MAX_CHARS

    sid, _doc = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, raw)
    plan = await aq.plan_answer(db_session, test_officer, sid, "Summarize the entire document.", "general_query", "en")
    assert plan is not None and plan.kind == aq.KIND_ANSWER
    assert len(plan.batches) >= 2
    for b in plan.batches:
        ev_slice = b["prompt"].split("=== EVIDENCE ===")[1]
        assert len(ev_slice) <= aq.BATCH_EVIDENCE_CHARS + 1600
    assert len(plan.expected_evidences) == 8

    seen_prompts = []

    class _BatchLLM:
        async def astream(self, prompt):
            seen_prompts.append(prompt)
            # Echo back every source citation & unique marker found in this batch's evidence
            lines = []
            for p in range(1, 9):
                marker = f"BATCH_FACT_{p}0{p}"
                if marker in prompt:
                    lines.append(f"### Page {p}\n- Covered {marker} ({LONG_DOSSIER_PDF.name}, page {p}).")
            if "DOSSIER_END_FACT_808" in prompt:
                lines.append("- Closing sign-off DOSSIER_END_FACT_808 included.")
            yield type("C", (), {"content": "\n".join(lines), "response_metadata": {"done_reason": "stop", "eval_count": 40, "prompt_eval_count": 120}})()

    monkeypatch.setattr(rag, "llm", _BatchLLM())
    text, cov = await aq.execute_plan(plan, message="Summarize the entire document.", language="en")
    assert len(seen_prompts) == len(plan.batches)
    assert cov["status"] == "concise_summary"
    assert cov["batch_count"] == len(plan.batches)
    assert cov["uncovered_citations"] == []
    for p in range(1, 9):
        assert f"BATCH_FACT_{p}0{p}" in text
        assert f"{LONG_DOSSIER_PDF.name}, page {p}" in text
    assert "DOSSIER_END_FACT_808" in text


@pytest.mark.asyncio
async def test_incomplete_generation_detection_and_missing_page_recovery(
    db_session, test_officer, no_embeddings, monkeypatch
):
    from backend.services import rag

    # Case 1: Model omits Page 2 on initial short-doc summary -> auto-recovery covers Page 2
    sid, _doc = await _upload_bytes(db_session, test_officer, SIS_MEMO.name, SIS_MEMO.read_bytes())
    plan = await aq.plan_answer(db_session, test_officer, sid, "Summarize the entire document.", "general_query", "en")
    assert plan is not None and len(plan.expected_evidences) == 2

    class _RecoveringLLM:
        def __init__(self):
            self.calls = 0

        async def astream(self, prompt):
            self.calls += 1
            if self.calls == 1:
                txt = "Page 1: Visit date 18 October 2026 in Ward 102, survey 77/3B, applicant Kavitha Raman, TEST-2026-ISD-001 (sis_field_visit_memo.pdf, page 1)."
            else:
                txt = "Page 2: Carry field book, measuring tape, owner notice acknowledgement, prior sketch; sketch is missing (sis_field_visit_memo.pdf, page 2)."
            yield type("C", (), {"content": txt, "response_metadata": {"done_reason": "stop", "eval_count": 45, "prompt_eval_count": 90}})()

    monkeypatch.setattr(rag, "llm", _RecoveringLLM())
    full_txt, cov_ok = await aq.execute_plan(plan, message="Summarize the entire document.", language="en")
    assert cov_ok["status"] == "concise_summary"
    assert "TEST-2026-ISD-001" in full_txt and "measuring tape" in full_txt

    # Case 2: Token output ceiling hit (`done_reason == "length"`) -> must warn partially covered
    class _TruncatedLLM:
        async def astream(self, prompt):
            yield type("C", (), {
                "content": "Page 1 summary only (sis_field_visit_memo.pdf, page 1).",
                "response_metadata": {"done_reason": "length", "eval_count": 256, "prompt_eval_count": 100},
            })()

    monkeypatch.setattr(rag, "llm", _TruncatedLLM())
    trunc_txt, cov_trunc = await aq.execute_plan(plan, message="Summarize the entire document.", language="en")
    assert cov_trunc["status"] == "partial_truncated"
    assert "length" in cov_trunc["finish_reasons"]
    assert "Partial response notice" in trunc_txt and "sis_field_visit_memo.pdf, page 2" in trunc_txt

    # Case 3: Document exceeding MAX_SUMMARY_BATCHES marks omitted tail explicitly
    ev_many = [
        st.Evidence(
            document_id="d_big", filename="huge.pdf", chunk_index=i,
            content=("Word" + str(i) + " ") * 250,
            citation=f"huge.pdf, page {i + 1}", location={"kind": "page", "page": i + 1},
        )
        for i in range(10)
    ]
    kept, omitted = aq._partition_evidence_batches(ev_many, max_batch_chars=1500, max_chunks=1, max_batches=3)
    assert len(kept) == 3 and len(omitted) == 7
    cov_omitted = aq.verify_generation_completeness(
        "Summary of pages 1 to 3 with Word0 Word1 Word2.",
        meta_list=[type("M", (), {"done_reason": "stop", "eval_count": 50, "prompt_eval_count": 100, "truncated": False, "error_kind": None})()],
        expected_evidences=[e for b in kept for e in b],
        omitted_evidences=omitted,
        is_whole_doc=True,
        is_summary=True,
    )
    assert cov_omitted["status"] == "partial_truncated"
    assert "huge.pdf, page 10" in cov_omitted["omitted_citations"]

    # Case 4: Genuine missing info stays distinct as missing_info
    ref_plan = await aq.plan_answer(db_session, test_officer, sid, "What is the owner's Aadhaar number in the document?", "general_query", "en")
    ref_txt, ref_cov = await aq.execute_plan(ref_plan, message="What is the owner's Aadhaar number in the document?", language="en")
    assert ref_cov["status"] == "missing_info"
    assert "Partial response notice" not in ref_txt


@pytest.mark.asyncio
async def test_vector_distances_skips_embed_when_no_vectors_stored(db_session, test_officer, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)
    sid, doc = await _upload(db_session, test_officer, ".pdf")
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", True)

    called = {"count": 0}
    from backend.services import embeddings
    monkeypatch.setattr(embeddings, "generate_embedding", lambda q: called.__setitem__("count", called["count"] + 1) or [0.0] * 768)

    dists = await st._vector_distances(db_session, "projects", [doc.id])
    assert dists == {}
    assert called["count"] == 0


@pytest.mark.asyncio
async def test_long_dossier_multi_chunk_project_enumeration_captures_all_batches(
    db_session, test_officer, no_embeddings
):
    from backend.services.rag import parse_intent
    sid, _doc = await _upload_bytes(db_session, test_officer, LONG_DOSSIER_PDF.name, LONG_DOSSIER_PDF.read_bytes())
    plan = await aq.plan_answer(db_session, test_officer, sid, "List all projects.", parse_intent("List all projects."), "en")
    assert plan is not None and plan.kind == aq.KIND_ANSWER
    covered_text = "\n".join(e.content for e in (plan.expected_evidences or [])) + "\n" + (plan.prompt or "")
    for code in ("P-200", "P-500", "P-700"):
        assert code in covered_text, code




