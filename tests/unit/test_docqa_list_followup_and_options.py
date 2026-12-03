"""Regression tests for list follow-up re-scoping after attachments and uniform Ollama options."""
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import delete

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.config import settings
from backend.models import ChatSession
from backend.services import attachment_store, doc_extract, rag_llm
from backend.services.chatbot import attachment_qa
from backend.services.chatbot.chat_followups import _rescope_list_followup
from backend.services.rag import parse_intent

FIXTURES_DIR = ROOT / "tests" / "fixtures" / "docqa"


def test_llm_with_options_preserves_ollama_gpu_options():
    """Never call ChatOllama.bind(options=...) and drop num_gpu / num_ctx."""

    class ChatOllama:
        num_gpu = 28
        num_ctx = 16384

        def __init__(self):
            self.bind_calls = []

        def bind(self, **kwargs):
            self.bind_calls.append(kwargs)
            return ("BOUND", kwargs)

    fake_ollama = ChatOllama()
    with patch.object(rag_llm, "_llm", return_value=fake_ollama):
        chosen = rag_llm._llm_with_options(512)
    assert chosen is fake_ollama
    assert fake_ollama.bind_calls == []

    class GenericChatModel:
        def __init__(self):
            self.bind_calls = []

        def bind(self, **kwargs):
            self.bind_calls.append(kwargs)
            return ("BOUND", kwargs)

    fake_other = GenericChatModel()
    with patch.object(rag_llm, "_llm", return_value=fake_other):
        chosen_other = rag_llm._llm_with_options(512)
    from backend.services import embeddings

    assert embeddings.embeddings_model.num_gpu == 0
    assert chosen_other == ("BOUND", {"options": {"num_predict": 512}})
    assert fake_other.bind_calls == [{"options": {"num_predict": 512}}]


def test_rescope_list_followup_skips_attachment_and_project_queries():
    """Follow-ups after attachment replies or asking about document projects are never folded."""
    att_history = [
        {"role": "user", "content": "List all information."},
        {
            "role": "assistant",
            "content": (
                "Extracted contents of **sis_table_and_bullets_pack.docx** "
                "(464 characters, 1 page):\n\nPage 1\n- Canal Bund Alignment [sis_table_and_bullets_pack.docx, paragraphs 1-14]"
            ),
        },
    ]
    assert _rescope_list_followup("List all projects.", att_history) == "List all projects."
    assert _rescope_list_followup("Show all data.", att_history) == "Show all data."

    proj_history = [
        {"role": "user", "content": "List all projects."},
        {"role": "assistant", "content": "There are 3 projects in the dossier pack: Project P-700, Project P-500, Project P-200."},
    ]
    assert _rescope_list_followup("Show all data.", proj_history) == "Show all data."

    reg_history = [
        {"role": "user", "content": "Show pending applications"},
        {"role": "assistant", "content": "Found 5 pending applications."},
    ]
    assert _rescope_list_followup("List all projects.", reg_history) == "List all projects."

    csc_history = [
        {"role": "user", "content": "show applications from CSC"},
        {"role": "assistant", "content": "Found 12 applications."},
    ]
    assert (
        _rescope_list_followup("how many of them are approved", csc_history)
        == "show applications from CSC how many of them are approved"
    )

    nisd_history = [
        {"role": "user", "content": "total nisd application count"},
        {"role": "assistant", "content": "28 NISD applications found."},
    ]
    assert (
        _rescope_list_followup("display all the record", nisd_history)
        == "total nisd application count display all the record"
    )


async def _noop_embed(texts=(), *_args, **_kwargs):
    return [None] * len(texts)


@pytest.mark.asyncio
async def test_docx_list_all_then_list_projects_routes_cleanly(db_session, test_officer):
    """DOCX 'List all information.' followed by 'List all projects.' must answer projects, not re-dump."""
    fixture = FIXTURES_DIR / "sis_table_and_bullets_pack.docx"
    raw = fixture.read_bytes()
    extracted = doc_extract.extract(".docx", raw)

    session = ChatSession(
        officer_id=test_officer.officer_id,
        session_token=f"test-docqa-{uuid.uuid4().hex}",
    )
    db_session.add(session)
    await db_session.commit()
    await db_session.refresh(session)

    doc = None
    try:
        with patch.object(
            attachment_store, "_embed_chunks", side_effect=_noop_embed
        ):
            doc = await attachment_store.save_document(
                db_session,
                test_officer.officer_id,
                session.id,
                fixture.name,
                ".docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                raw,
                extracted,
            )

        plan1 = await attachment_qa.plan_answer(
            db_session,
            test_officer,
            str(session.id),
            "List all information.",
            parse_intent("List all information."),
            "en",
        )
        assert plan1 is not None
        assert plan1.kind == attachment_qa.KIND_DETERMINISTIC
        text1, cov1 = await attachment_qa.execute_plan(
            plan1, message="List all information.", language="en"
        )
        assert cov1["status"] == "complete"
        assert "Canal Bund Alignment" in text1
        assert "Ward 108 Contour Grid" in text1

        history = [
            {"role": "user", "content": "List all information."},
            {"role": "assistant", "content": text1},
        ]
        rewritten = _rescope_list_followup("List all projects.", history)
        assert rewritten == "List all projects."

        plan2 = await attachment_qa.plan_answer(
            db_session,
            test_officer,
            str(session.id),
            rewritten,
            parse_intent(rewritten),
            "en",
        )
        assert plan2 is not None
        assert plan2.kind == attachment_qa.KIND_ANSWER
        assert "Canal Bund Alignment" in plan2.prompt
        assert "Ward 108 Contour Grid" in plan2.prompt
    finally:
        if doc is not None:
            await attachment_store.delete_document(
                db_session, test_officer.officer_id, session.id, doc.id
            )
        await db_session.execute(delete(ChatSession).where(ChatSession.id == session.id))
        await db_session.commit()


@pytest.mark.asyncio
async def test_five_page_summary_uses_bounded_batches_and_uniform_num_predict(
    db_session, test_officer
):
    """5-page PDF summary splits into bounded batches using uniform LLM_NUM_PREDICT."""
    fixture = FIXTURES_DIR / "sis_five_page_survey_pack.pdf"
    raw = fixture.read_bytes()
    extracted = doc_extract.extract(".pdf", raw)

    session = ChatSession(
        officer_id=test_officer.officer_id,
        session_token=f"test-docqa-{uuid.uuid4().hex}",
    )
    db_session.add(session)
    await db_session.commit()
    await db_session.refresh(session)

    doc = None
    try:
        with patch.object(
            attachment_store, "_embed_chunks", side_effect=_noop_embed
        ):
            doc = await attachment_store.save_document(
                db_session,
                test_officer.officer_id,
                session.id,
                fixture.name,
                ".pdf",
                "application/pdf",
                raw,
                extracted,
            )

        assert attachment_qa.DOCUMENT_SUMMARY_NUM_PREDICT == settings.LLM_NUM_PREDICT
        plan = await attachment_qa.plan_answer(
            db_session,
            test_officer,
            str(session.id),
            "Summarize the entire document.",
            parse_intent("Summarize the entire document."),
            "en",
        )
        assert plan is not None
        assert plan.kind == attachment_qa.KIND_ANSWER
        assert len(plan.expected_evidences) == 5
        assert len(plan.batches) >= 2
        assert plan.num_predict == settings.LLM_NUM_PREDICT
        assert all(b["num_predict"] == settings.LLM_NUM_PREDICT for b in plan.batches)
    finally:
        if doc is not None:
            await attachment_store.delete_document(
                db_session, test_officer.officer_id, session.id, doc.id
            )
        await db_session.execute(delete(ChatSession).where(ChatSession.id == session.id))
        await db_session.commit()



@pytest.mark.asyncio
async def test_multi_batch_omitted_page_detected_by_unique_tokens_and_recovered():
    """Omitted Page 4 must be flagged even when Page 3 says 'fees' or Page 1 says 'fictional', and recovered."""
    from backend.services import rag_llm

    fixture = FIXTURES_DIR / "sis_five_page_survey_pack.pdf"
    extracted = doc_extract.extract(".pdf", fixture.read_bytes())
    raw_chunks = attachment_store.build_chunks(fixture.name, extracted.segments)
    evs = [
        attachment_store.Evidence(
            document_id="doc-5",
            filename=fixture.name,
            chunk_index=i,
            content=txt,
            citation=f"{fixture.name}, page {i + 1}",
            location=loc,
        )
        for i, (txt, loc) in enumerate(raw_chunks)
    ]

    # Simulate Batch 2 dropping Page 4 while mentioning shared words ('fictional', 'fees')
    partial_text = (
        "### Page 1\nPACK-2026-FIV-001 412/7A Selvamuthu Nadarajan (fictional).\n\n"
        "### Page 2\nETS-902 Survey 412/6 irrigation feeder canal B-19.\n\n"
        "### Page 3\nTank Bund Restoration Scheme, Storm Water Drain Mapping, FMB Vector Digitization Drive. "
        "No application numbers or fees mentioned.\n\n"
        "### Page 5\nORDER-5509-FINAL 412/7A1 412/7A2 FINAL_PAGE_MARKER_991."
    )
    uncovered = attachment_qa._find_uncovered_evidences(partial_text, evs)
    assert [e.chunk_index for e in uncovered] == [3]

    plan = attachment_qa.AttachmentPlan(
        kind=attachment_qa.KIND_ANSWER,
        prompt="",
        batches=[
            {"prompt": "b1", "num_predict": settings.LLM_NUM_PREDICT, "enumeration_mode": False},
            {"prompt": "b2", "num_predict": settings.LLM_NUM_PREDICT, "enumeration_mode": False},
            {"prompt": "b3", "num_predict": settings.LLM_NUM_PREDICT, "enumeration_mode": False},
        ],
        expected_evidences=evs,
        is_whole_doc=True,
        sources=[fixture.name],
    )
    replies = [
        "### Page 1\nPACK-2026-FIV-001 412/7A Selvamuthu Nadarajan.\n\n### Page 2\nETS-902 feeder canal B-19.",
        "### Page 3\nTank Bund Restoration Scheme, Storm Water Drain Mapping, FMB Vector Digitization Drive. No fees mentioned.",
        "### Page 5\nORDER-5509-FINAL FINAL_PAGE_MARKER_991.",
        "### Page 4\nReceipt CH-88412 Rs. 1600, CH-88413 Rs. 450, SBI 99041-B, Inspector Rajeshwari.",
    ]
    idx = {"i": 0}

    async def fake_stream(_prompt, meta, **_kwargs):
        txt = replies[idx["i"]]
        idx["i"] += 1
        meta.done_reason = "stop"
        meta.eval_count = 20
        yield txt

    with patch.object(rag_llm, "stream_llama_with_meta", side_effect=fake_stream):
        text, cov = await attachment_qa.execute_plan(
            plan, message="Summarize the entire document.", language="en"
        )

    assert idx["i"] == 4
    assert "CH-88412" in text and "CH-88413" in text
    assert cov["status"] == "concise_summary"
    assert cov["uncovered_citations"] == []
