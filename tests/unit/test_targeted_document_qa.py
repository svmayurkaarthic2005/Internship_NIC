"""P3.7.1 -- targeted questions about an uploaded document reach the document.

Fixture: tests/fixtures/docqa/p36_b_ten_page.pdf (synthetic; "PAGE_00N_MARKER", "detailNxM" and
"UNIQUE_FACT_00N_A/B" lines are intentional fixture data, one pair of facts per page: block N has
lantern count 7*N and survey token TK-<131*N zero-padded to 5>).

The failure these guard: "What is the survey token for block 1?" parses as an SIS survey question
(-> the survey card) and "...for block 10?" hit the block-jurisdiction refusal, because
`plan_answer` only claimed turns whose intent was `general_query`. Real DB + real routing code; no
LLM and no Ollama (the model is a stub; the plan's prompt is what is asserted).
"""
import io
import time
import uuid
from pathlib import Path

import pytest
from fastapi import BackgroundTasks
from starlette.datastructures import Headers, UploadFile

import backend.database as _bdb
from backend.config import settings
from backend.routers import chat as chat_router
from backend.services import attachment_store as st
from backend.services import embeddings as emb
from backend.services import rag_llm
from backend.services.chatbot import attachment_qa as aq
from tests.conftest import TestSessionLocal
from tests.unit import test_p361_display_hardening as H

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "docqa" / "p36_b_ten_page.pdf"
PDF = "p36_b_ten_page.pdf"


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    monkeypatch.setattr(_bdb, "AsyncSessionLocal", TestSessionLocal)
    st._resume_attempts.clear(); st._indexing_now.clear()
    yield
    st._resume_attempts.clear(); st._indexing_now.clear()


async def _session(db, officer):
    from backend.services.chatbot.orchestrator import create_chat_session
    return str((await create_chat_session(db, str(officer.officer_id))).id)


async def _upload(db, officer, sid, path=FIX, mime="application/pdf", name=None):
    uf = UploadFile(file=io.BytesIO(path.read_bytes()), filename=name or path.name,
                    headers=Headers({"content-type": mime}))
    res = await chat_router.upload_chat_file(background_tasks=BackgroundTasks(), file=uf, session_id=sid,
                                             db=db, current_officer=officer)
    return res.data["document_id"]


async def _ask(db, officer, sid, q, intent="survey_detail", lang="en"):
    return await aq.plan_answer(db, officer, sid, q, intent, lang)


@pytest.fixture
async def pdf_session(db_session, test_officer):
    sid = await _session(db_session, test_officer)
    return sid, await _upload(db_session, test_officer, sid)


def _claimed(plan, *needles):
    assert plan is not None, "turn was not claimed by the attachment layer"
    assert plan.prompt, f"no evidence prompt ({plan.kind}): {plan.text[:120]}"
    for n in needles:
        assert n in plan.prompt, n


# 1-3 page-1 facts, any SIS-looking intent -------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["survey_detail", "application_status", "general_query"])
async def test_exact_page1_question_is_answered_from_the_pdf(db_session, test_officer, pdf_session, intent):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?", intent)
    _claimed(p, "TK-00131", "page 1")


@pytest.mark.asyncio
async def test_natural_variation(db_session, test_officer, pdf_session):
    sid, _ = pdf_session
    _claimed(await _ask(db_session, test_officer, sid, "Can you tell me the lantern count of block 1 please?"),
             "lantern count for block 1 is 7")


@pytest.mark.asyncio
async def test_two_facts_both_in_evidence(db_session, test_officer, pdf_session):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "Tell me the two facts about block 1 from the uploaded document.")
    _claimed(p, "lantern count for block 1 is 7", "TK-00131")


# 4 later page -- including a block number outside the officer's wards (the jurisdiction refusal) --
@pytest.mark.asyncio
async def test_later_page_fact_beyond_officer_jurisdiction_still_reads_the_document(db_session, test_officer, pdf_session):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 10?")
    _claimed(p, "TK-01310", "page 10")
    p = await _ask(db_session, test_officer, sid, "What is the lantern count for block 5?", "general_query")
    _claimed(p, "lantern count for block 5 is 35")


# 5 absent ----------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_absent_fact_is_not_found_not_invented(db_session, test_officer, pdf_session):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 99?")
    # either a deterministic refusal, or an evidence prompt that does not contain a block-99 value
    assert p is not None
    if p.prompt:
        evidence = p.prompt.split("=== EVIDENCE ===")[1].split("=== END EVIDENCE ===")[0]
        assert "block 99" not in evidence and "TK-12969" not in evidence
    else:
        assert p.kind == aq.KIND_REFUSAL and aq.REFUSAL_EN in p.text


@pytest.mark.asyncio
async def test_distinctive_word_not_in_document_claims_nothing(db_session, test_officer, pdf_session):
    sid, _ = pdf_session
    assert await _ask(db_session, test_officer, sid, "What is the helicopter budget for block 1?") is None


# 6-8 index states -------------------------------------------------------------------------------
async def _vec(db, doc_id):
    return (await db.execute(st.select(st.func.count(st.AttachmentChunk.id), st.func.count(st.AttachmentChunk.embedding))
                             .where(st.AttachmentChunk.document_id == doc_id))).one()


@pytest.mark.asyncio
async def test_pending_index_null_vectors_still_answers(db_session, test_officer, pdf_session, monkeypatch):
    sid, doc = pdf_session
    total, embedded = await _vec(db_session, doc)
    assert total > 0 and embedded == 0                      # P3.6.5: upload writes no vectors
    _claimed(await _ask(db_session, test_officer, sid, "What is the survey token for block 1?"), "TK-00131")


class _Model:
    def __init__(self, fail=False): self.fail = fail; self.calls = 0
    def embed_documents(self, t):
        self.calls += 1
        if self.fail:
            import httpx; raise httpx.ConnectError("down")
        return [[0.1] * settings.EMBED_DIMENSIONS for _ in t]
    def embed_query(self, t): return self.embed_documents([t])[0]


@pytest.mark.asyncio
async def test_after_indexing_completes(db_session, test_officer, pdf_session, monkeypatch):
    sid, doc = pdf_session
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", True)
    m = _Model(); monkeypatch.setattr(emb, "embeddings_model", m); emb.reset_gate()
    await st.resume_indexing(db_session, doc)
    total, embedded = await _vec(db_session, doc)
    assert total == embedded > 0
    _claimed(await _ask(db_session, test_officer, sid, "What is the survey token for block 10?"), "TK-01310", "page 10")


@pytest.mark.asyncio
async def test_embedding_outage_degrades_to_lexical_quickly(db_session, test_officer, pdf_session, monkeypatch):
    sid, _ = pdf_session
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", True)
    m = _Model(fail=True); monkeypatch.setattr(emb, "embeddings_model", m); emb.reset_gate()
    t = time.monotonic()
    p1 = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?")
    p2 = await _ask(db_session, test_officer, sid, "What is the survey token for block 5?")
    assert time.monotonic() - t < 5
    _claimed(p1, "TK-00131"); _claimed(p2, "TK-00655")
    assert m.calls <= 1                                      # fast-fail window after the first transport error


# 9-10 two attachments ----------------------------------------------------------------------------
def _beacon_doc():
    body = ("BEACON REGISTER\nUNIQUE_FACT_B1: the beacon count for block 1 is 3.\n"
            "UNIQUE_FACT_B2: the beacon code for block 1 is ZZ-777.\n"
            "UNIQUE_FACT_B3: the lantern count for block 1 is 3.\n")
    return H._tmp_txt(body.encode())


@pytest.mark.asyncio
async def test_two_attachments_select_the_right_one(db_session, test_officer, pdf_session):
    sid, pdf_id = pdf_session
    other = await _upload(db_session, test_officer, sid, _beacon_doc(), "text/plain", name="beacons.txt")
    p = await _ask(db_session, test_officer, sid, "What is the beacon count for block 1?")
    _claimed(p, "beacon count for block 1 is 3")
    assert p.document_ids == [other] and "TK-00131" not in p.prompt
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?")
    assert p.document_ids == [pdf_id] and "ZZ-777" not in p.prompt


@pytest.mark.asyncio
async def test_word_in_both_documents_never_mixes_them(db_session, test_officer, pdf_session):
    sid, _ = pdf_session
    await _upload(db_session, test_officer, sid, _beacon_doc(), "text/plain", name="beacons.txt")
    p = await _ask(db_session, test_officer, sid, "What is the lantern count for block 1?")
    # "lantern" is in both files: the existing focus rule picks one file, or the officer is asked --
    # but one answer never carries evidence from both
    assert p is not None
    if p.kind == aq.KIND_CLARIFY:
        assert set(p.sources) == {PDF, "beacons.txt"}
    else:
        assert len(p.document_ids) == 1 and not ("TK-00131" in p.prompt and "ZZ-777" in p.prompt)


@pytest.mark.asyncio
async def test_explicit_filename_selects_that_file_only(db_session, test_officer, pdf_session):
    sid, pdf_id = pdf_session
    await _upload(db_session, test_officer, sid, _beacon_doc(), "text/plain", name="beacons.txt")
    p = await _ask(db_session, test_officer, sid, f"In {PDF}, what is the lantern count for block 1?")
    _claimed(p, "lantern count for block 1 is 7")
    assert p.document_ids == [pdf_id] and "ZZ-777" not in p.prompt


# 11-12 isolation ---------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_foreign_session_cannot_read_the_attachment(db_session, test_officer, pdf_session):
    _sid, _ = pdf_session
    other_sid = await _session(db_session, test_officer)
    assert await _ask(db_session, test_officer, other_sid, "What is the survey token for block 1?") is None
    assert await _ask(db_session, test_officer, str(uuid.uuid4()), "What is the survey token for block 1?") is None


@pytest.mark.asyncio
async def test_foreign_officer_cannot_read_the_attachment(db_session, test_officer, secondary_officer, pdf_session):
    sid, _ = pdf_session
    p = await _ask(db_session, secondary_officer, sid, "What is the survey token for block 1?")
    assert p is None or not p.prompt or "TK-00131" not in p.prompt


@pytest.mark.asyncio
async def test_deleted_attachment_is_not_read(db_session, test_officer, pdf_session):
    sid, doc = pdf_session
    row = await db_session.get(st.ChatAttachment, uuid.UUID(doc))
    row.is_active = False
    await db_session.flush()
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?")
    assert p is None or not (p.prompt and "TK-00131" in p.prompt)


# 13 long answer over the stream + source line ------------------------------------------------------
def _stub_llm(monkeypatch, pieces):
    async def fake(prompt, meta_out=None, *, num_predict=None):
        for x in pieces:
            yield x

    async def fake_call(prompt, num_predict=None, **kw):            # the one constrained retry after a refusal
        return "".join(pieces), rag_llm.LLMGenerationMeta()
    monkeypatch.setattr(rag_llm, "stream_llama_with_meta", fake)
    monkeypatch.setattr(rag_llm, "call_llama_with_meta", fake_call)


@pytest.mark.asyncio
async def test_uncited_answer_gets_a_source_line_from_chunk_metadata(db_session, test_officer, pdf_session, monkeypatch):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 10?")
    _stub_llm(monkeypatch, ["The survey token for block 10 is ", "TK-01310."])
    text, cov = await aq.execute_plan(p, message="x", language="en")
    assert text.startswith("The survey token for block 10 is TK-01310.")
    assert text.rstrip().endswith("page 10") and text.count("Source:") == 1


@pytest.mark.asyncio
async def test_model_citation_is_not_duplicated_and_refusal_gets_none(db_session, test_officer, pdf_session, monkeypatch):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?")
    _stub_llm(monkeypatch, [f"TK-00131 ({PDF}, page 1)"])
    text, _ = await aq.execute_plan(p, message="x", language="en")
    assert "Source:" not in text
    _stub_llm(monkeypatch, [aq.REFUSAL_EN])
    text, _ = await aq.execute_plan(p, message="x", language="en")
    assert "Source:" not in text and aq.REFUSAL_EN in text


@pytest.mark.asyncio
async def test_long_answer_survives_streaming_intact(db_session, test_officer, pdf_session, monkeypatch):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "Tell me the two facts about block 1 from the uploaded document.")
    long = [f"Fact {i}: TK-00131 lantern 7. " for i in range(400)]
    _stub_llm(monkeypatch, long)
    got = []
    async for piece in aq.execute_plan_stream(p, message="x", language="en"):
        got.append(piece)
    full = "".join(got)
    assert full.startswith("".join(long)) and len(full) > 10_000 and full.count("Source:") == 1


# 15 Tamil / Tanglish -----------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("q,lang", [("block 1 ku survey token enna?", "tanglish"),
                                    ("block 1 இன் survey token என்ன?", "ta")])
async def test_tamil_and_tanglish_questions_reach_the_document(db_session, test_officer, pdf_session, q, lang):
    sid, _ = pdf_session
    _claimed(await _ask(db_session, test_officer, sid, q, "survey_detail", lang), "TK-00131")


# SIS routing is not stolen -------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("q,intent", [
    ("What is the area of survey 5?", "survey_detail"),
    ("show my pending applications", "pending_applications"),
    ("which block is ward 001 in", "officer_directory"),
    ("who is the owner of survey 20", "survey_owners"),
    ("how many applications are approved", "application_status"),
    ("what is the status of 2026/0154/02/013642", "application_status"),
])
async def test_register_questions_still_go_to_sis(db_session, test_officer, pdf_session, q, intent):
    sid, _ = pdf_session
    assert await _ask(db_session, test_officer, sid, q, intent) is None


# ── P3.7.2: the source line names the chunk that holds the answer, not the top-ranked one ───────────
def _ev(idx, text, page):
    return st.Evidence(document_id="d", filename=PDF, chunk_index=idx, content=text,
                       citation=f"{PDF}, page {page}", location={"page": page}, score=1.0 - idx / 10)


def test_source_is_the_chunk_containing_the_answer_not_the_top_ranked_one():
    pool = [_ev(0, "block 1 lantern 7 token TK-00131", 1), _ev(1, "block 7 lantern 49 token TK-00917", 7),
            _ev(2, "block 2 lantern 14 token TK-00262", 2)]
    assert aq.supporting_citations("The survey token for block 7 is TK-00917.", "survey token for block 7?", pool) \
        == [f"{PDF}, page 7"]


def test_no_distinguishing_value_means_no_source_line():
    pool = [_ev(0, "lantern count block 1 is 7", 1), _ev(1, "lantern count block 2 is 14", 2)]
    assert aq.supporting_citations("It is mentioned in the document.", "what is it", pool) == []
    assert aq.supporting_citations("The lantern count is stated", "lantern count", pool) == []   # words in every chunk


def test_two_chunks_holding_the_values_are_both_cited_in_rank_order():
    pool = [_ev(0, "alpha TK-1", 1), _ev(1, "beta TK-2", 2), _ev(2, "gamma", 3)]
    assert aq.supporting_citations("Values: TK-1 and TK-2.", "values", pool) == [f"{PDF}, page 1", f"{PDF}, page 2"]


@pytest.mark.asyncio
async def test_wrong_value_not_in_evidence_gets_no_source(db_session, test_officer, pdf_session, monkeypatch):
    sid, _ = pdf_session
    p = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?")
    _stub_llm(monkeypatch, ["The survey token for block 1 is QQ-99999."])        # a value the evidence does not hold
    text, _ = await aq.execute_plan(p, message="What is the survey token for block 1?", language="en")
    assert "Source:" not in text


# P3.7.2 routing hardening: a strong register intent is never hijacked ---------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["block_info", "pending_applications", "isd_applications", "all_service_code_applications"])
async def test_strong_register_intent_is_not_claimed(db_session, test_officer, pdf_session, intent):
    sid, _ = pdf_session
    plan = await _ask(db_session, test_officer, sid, "What is the survey token for block 1?", intent)
    assert plan is None


@pytest.mark.asyncio
@pytest.mark.parametrize("q", [
    "What is the status of 2026/0153/02/045470 lantern?",
    "show my pending applications with lantern",
    "which applications need a field visit for lantern",
])
async def test_register_markers_win_over_document_words(db_session, test_officer, pdf_session, q):
    sid, _ = pdf_session
    assert await _ask(db_session, test_officer, sid, q) is None


# P3.7.3: the one A/B false claim -- a generic SIS policy question whose only non-vocabulary word was an
# inflection of "number" ("numbered") matched the survey pack through the stem "number".
@pytest.mark.asyncio
async def test_policy_question_with_only_inflected_register_words_is_not_claimed(db_session, test_officer):
    sid = await _session(db_session, test_officer)
    pack = Path(__file__).resolve().parents[1] / "fixtures" / "docqa" / "sis_five_page_survey_pack.pdf"
    await _upload(db_session, test_officer, sid, pack)
    q = "How are first, second and third level sub-divisions numbered?"
    assert await _ask(db_session, test_officer, sid, q) is None
    # the same file still answers a question that names the document
    assert await _ask(db_session, test_officer, sid, q + " in the uploaded document") is not None
