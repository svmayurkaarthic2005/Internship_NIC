"""P3.6.1 — full-document display hardening (intent, chunking, pagination, cursor security).

Extends tests/unit/test_document_full_content_display.py. Synthetic documents only. No LLM.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import update

from backend.config import settings
from backend.models import ChatAttachment
from backend.services import attachment_store as st
from backend.services import doc_extract
from backend.services.chatbot import attachment_qa as aq

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "docqa"
ONE_LARGE = FIX / "p361_a_one_large_page.pdf"
FORTY_LONG = FIX / "p361_b_forty_with_long_pages.pdf"
FORTY = FIX / "p36_c_forty_page.pdf"
MEMO = FIX.parents[2] / "backend" / "test_fixtures" / "sis_field_visit_memo.pdf"
DOSSIER = FIX / "sis_long_dossier_pack.pdf"

_WRAP = re.compile(r"^(?:### |- Source:|---$|End of Part|Complete document contents|\*\*Part |Total pages:|"
                   r"Extracted contents of|All \d+ part\(s\) displayed)")


def words_delivered(texts):
    out = []
    for t in texts:
        for ln in t.splitlines():
            s = ln.strip()
            if s and not _WRAP.match(s):
                out.extend(re.sub(r"^(?:[-*•]\s+)", "", s).split())
    return out


def words_source(raw, name):
    d = doc_extract.extract(Path(name).suffix.lower(), raw)
    out = []
    for seg in d.segments:
        for ln in seg.text.splitlines():
            out.extend(re.sub(r"^(?:[-*•]\s+)", "", ln.strip()).split())
    return out


@pytest.fixture
def no_embeddings(monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_EMBEDDINGS_ENABLED", False)


@pytest.fixture
def no_llm(monkeypatch):
    from backend.services import rag

    def _fail(*a, **k):
        pytest.fail("LLM must not be called for a deterministic full-document display")

    m = MagicMock()
    m.astream = AsyncMock(side_effect=_fail)
    m.ainvoke = AsyncMock(side_effect=_fail)
    monkeypatch.setattr(rag, "llm", m)


async def upload(db, officer, path: Path, session_id=None):
    from backend.services.chatbot.orchestrator import create_chat_session
    sid = session_id or str((await create_chat_session(db, str(officer.officer_id))).id)
    raw = path.read_bytes()
    ext = path.suffix.lower()
    doc = await st.save_document(db, officer.officer_id, sid, path.name, ext,
                                 "application/octet-stream", raw, doc_extract.extract(ext, raw))
    await db.commit()
    return sid, doc


async def display_all(db, officer, sid, first="Show all document contents.", limit=20):
    from backend.services.chatbot.orchestrator import process_chat
    res = [await process_chat(first, sid, officer, db, chat_history=[])]
    while res[-1].get("coverage", {}).get("pagination", {}).get("has_more") and len(res) < limit:
        res.append(await process_chat("Continue.", sid, officer, db, chat_history=[]))
    return res


# ── A + B: intent ────────────────────────────────────────────────────────────

FULL = [
    # English, including adjectives between "all" and the noun
    "List all data.", "Show all content.", "Display the entire document.", "Show all extracted document contents",
    "show all available document contents", "display all extracted text", "display complete extracted contents",
    "show all the extracted information", "list all information present in the document",
    "Display all information.", "Show all pages.", "Show the full text.",
    # Tamil
    "ஆவணத்தில் உள்ள அனைத்து உள்ளடக்கத்தையும் காட்டு", "முழு ஆவணத்தையும் காட்டு",
    "எல்லா பக்கங்களையும் காட்டு", "அனைத்து தகவல்களையும் காட்டு",
    # Tanglish
    "document la irukura ella content um kaatu", "full document ah kaatu", "ella pages um kaatu",
    "extracted content ellame kudu",
]
NOT_FULL = [
    "Show the document outline.", "List the section headings.", "Show the table of contents.",
    "Summarize the entire document.", "Give me a brief overview.", "Explain the key points.",
    "What was the field visit date?", "What projects are described?", "What technologies are listed?",
    "ஆவணத்தின் சுருக்கம் காட்டு", "document summary sollu", "இந்த ஆவணத்தில் என்ன திட்டங்கள் உள்ளன?",
    # SIS application requests in Tanglish / English must not be taken for a document dump
    "ella pending application details kaatu", "show all pending applications", "how many applications are approved",
    "எல்லா நிலுவை விண்ணப்பங்களையும் காட்டு",
]


@pytest.mark.parametrize("q", FULL)
def test_full_content_intent(q):
    assert aq.is_content_request(q) and aq._is_verbatim_content_request(q), q


@pytest.mark.parametrize("q", NOT_FULL)
def test_not_full_content_intent(q):
    assert not aq._is_verbatim_content_request(q), q


def test_summarize_is_still_not_rewritten_by_explain_rewrite():
    from backend.services.chatbot import negq
    for q in ("summarize the entire document", "summarise this document"):
        assert negq.explain_rewrite(q) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("q", ["முழு ஆவணத்தையும் காட்டு", "ella pages um kaatu", "extracted content ellame kudu",
                               "Show all extracted document contents",
                               "ஆவணத்தில் உள்ள அனைத்து உள்ளடக்கத்தையும் காட்டு", "எல்லா பக்கங்களையும் காட்டு",
                               "அனைத்து தகவல்களையும் காட்டு"])
async def test_phrasings_select_full_display_with_zero_model_calls(db_session, test_officer, no_embeddings, no_llm, q):
    from backend.services.chatbot.orchestrator import process_chat
    sid, _ = await upload(db_session, test_officer, MEMO)
    r = await process_chat(q, sid, test_officer, db_session, chat_history=[])
    assert r.get("attachment_kind") == aq.KIND_DETERMINISTIC, (r.get("intent"), r["response"][:200])
    assert words_delivered([r["response"]]) == words_source(MEMO.read_bytes(), MEMO.name)


# ── D: chunking ──────────────────────────────────────────────────────────────

def _seg(text, page=1):
    return doc_extract.Segment(text=text, location={"kind": "page", "page": page})


def _rebuild(chunks):
    """Chunks → text, the way the display does it (overlap removed)."""
    out, prev = [], ""
    for text, _loc in chunks:
        out.append(st.strip_overlap_prefix(prev, text))
        prev = text
    return " ".join(" ".join(out).split())


def _prose(n):
    return " ".join(f"Sentence{i:04d} states value{i * 13} for item{i % 7}." for i in range(n))


def test_chunks_never_split_a_word_and_rebuild_exactly():
    text = _prose(400)
    chunks = st.build_chunks("f.pdf", [_seg(text)], chunk_chars=700, overlap=90)
    assert len(chunks) > 3
    vocab = set(text.split())
    for c, _ in chunks:
        assert set(c.split()) <= vocab, "a word was cut across chunks"
    assert _rebuild(chunks) == " ".join(text.split())


def test_chunks_prefer_paragraph_then_line_then_sentence():
    paras = ["Paragraph %d. " % i + "word " * 60 for i in range(12)]
    chunks = st.build_chunks("f.pdf", [_seg("\n\n".join(paras))], chunk_chars=800, overlap=60)
    assert all(not c.endswith(" ") for c, _ in chunks)
    # every chunk except the last ends at the end of a paragraph (its last word is "word")
    assert all(c.split()[-1] == "word" for c, _ in chunks[:-1])
    lines = ["line %03d " % i + "alpha " * 20 for i in range(60)]
    ch2 = st.build_chunks("f.pdf", [_seg("\n".join(lines))], chunk_chars=800, overlap=60)
    assert all(c.rstrip().endswith("alpha") for c, _ in ch2[:-1])
    sentences = " ".join("This is sentence number %04d of the text." % i for i in range(200))
    ch3 = st.build_chunks("f.pdf", [_seg(sentences)], chunk_chars=500, overlap=60)
    assert all(c.endswith(".") for c, _ in ch3[:-1])
    for chunks_ in (chunks, ch2, ch3):
        assert _rebuild(chunks_)


def test_chunks_keep_paragraph_order_and_lose_nothing():
    paras = [f"P{i:03d} " + " ".join(f"w{i}x{j}" for j in range(80)) for i in range(15)]
    src = "\n\n".join(paras)
    chunks = st.build_chunks("f.pdf", [_seg(src)], chunk_chars=600, overlap=80)
    got = _rebuild(chunks)
    assert got == " ".join(src.split())
    order = [got.index(f"P{i:03d}") for i in range(15)]
    assert order == sorted(order)


def test_one_unbroken_token_longer_than_a_chunk_is_still_covered():
    tok = "Z" * 3000
    chunks = st.build_chunks("f.pdf", [_seg("before " + tok + " after")], chunk_chars=500, overlap=50)
    assert "".join(c for c, _ in chunks).count("Z") >= 3000


@pytest.mark.asyncio
async def test_full_display_has_no_duplicated_fragment_on_a_long_page(db_session, test_officer, no_embeddings, no_llm):
    text = "\n".join(f"Record {i:04d}: " + _prose(3) for i in range(150))
    raw = text.encode("utf-8")
    sid, _ = await upload(db_session, test_officer, _tmp_txt(raw))
    res = await display_all(db_session, test_officer, sid)
    got = words_delivered([r["response"] for r in res])
    assert got == words_source(raw, "t.txt")
    assert len(set(re.findall(r"Record \d{4}", " ".join(got)))) == 150


def _tmp_txt(raw: bytes) -> Path:
    p = Path(__file__).parent / f"_tmp_{uuid.uuid4().hex[:8]}.txt"
    p.write_bytes(raw)
    import atexit
    atexit.register(lambda: p.unlink(missing_ok=True))
    return p


# ── C: real large documents, production budgets (nothing monkeypatched) ──────

@pytest.mark.asyncio
async def test_one_page_pdf_far_above_the_budget_pages_by_offset(db_session, test_officer, no_embeddings, no_llm):
    raw = ONE_LARGE.read_bytes()
    assert len(words_source(raw, ONE_LARGE.name)) > 5000
    sid, _ = await upload(db_session, test_officer, ONE_LARGE)
    res = await display_all(db_session, test_officer, sid)
    pg = [r["coverage"]["pagination"] for r in res]
    assert len(res) >= 3 and pg[0]["total_parts"] == len(res)
    assert words_delivered([r["response"] for r in res]) == words_source(raw, ONE_LARGE.name)
    offs = [p["start"][1] for p in pg]
    assert all(p["start"][0] == 1 for p in pg) and offs == sorted(offs) and offs[0] == 0 and len(set(offs)) == len(offs)
    for a, b in zip(pg, pg[1:]):
        assert a["next"]["offset"] == b["start"][1] and a["next"]["page"] == 1
    assert "LONGPAGE_A_START" in res[0]["response"] and "LONGPAGE_A_END" in res[-1]["response"]


@pytest.mark.asyncio
async def test_forty_pages_with_three_very_long_pages_full_coverage(db_session, test_officer, no_embeddings, no_llm):
    raw = FORTY_LONG.read_bytes()
    sid, _ = await upload(db_session, test_officer, FORTY_LONG)
    res = await display_all(db_session, test_officer, sid)
    texts = [r["response"] for r in res]
    assert words_delivered(texts) == words_source(raw, FORTY_LONG.name)
    joined = "\n".join(texts)
    for i in range(1, 41):
        if i not in (7, 21, 33):
            assert joined.count(f"PAGE_{i:03d}_MARKER") == 1
    heads = []
    for n in re.findall(r"^### Page (\d+)", joined, re.M):
        if not heads or heads[-1] != int(n):
            heads.append(int(n))
    assert heads == list(range(1, 41))
    assert all(p in joined for p in ("LONGPAGE_P07_END", "LONGPAGE_P21_END", "LONGPAGE_P33_END"))


@pytest.mark.asyncio
async def test_new_request_resets_to_part_one_after_partial_paging(db_session, test_officer, no_embeddings, no_llm):
    from backend.services.chatbot.orchestrator import process_chat
    sid, _ = await upload(db_session, test_officer, FORTY)
    await process_chat("Show all document contents.", sid, test_officer, db_session, chat_history=[])
    await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    r = await process_chat("Show all document contents.", sid, test_officer, db_session, chat_history=[])
    assert "Part 1 of " in r["response"]


# ── E: cursor security ───────────────────────────────────────────────────────

NO_FILE = ("no longer available", "இனி கிடைக்கவில்லை")


def _refused_and_silent(resp: str, *must_not_contain: str):
    assert any(m in resp for m in NO_FILE), resp[:200]
    for bad in must_not_contain:
        assert bad not in resp


async def _cursor_on_a_with_b_present(db, officer, monkeypatch):
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(aq, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, a = await upload(db, officer, DOSSIER)
    _, b = await upload(db, officer, FIX / "p36_a_two_page.pdf", session_id=sid)
    r1 = await process_chat(f"Show all pages of {DOSSIER.name}", sid, officer, db, chat_history=[])
    assert "Part 1 of " in r1["response"]
    return sid, a, b


@pytest.mark.asyncio
async def test_cursor_attachment_removed_while_b_exists_never_shows_b(db_session, test_officer, no_embeddings, no_llm,
                                                                      monkeypatch):
    from backend.services.chatbot.orchestrator import process_chat
    sid, a, b = await _cursor_on_a_with_b_present(db_session, test_officer, monkeypatch)
    await db_session.execute(update(ChatAttachment).where(ChatAttachment.id == a.id).values(is_active=False))
    await db_session.commit()
    r = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    _refused_and_silent(r["response"], "ALPHA", "BATCH_FACT", "### Page")
    # the refusal ended the cursor; a second "continue" has nothing to continue and still never shows B
    r2 = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    for bad in ("ALPHA", "BATCH_FACT", "### Page"):
        assert bad not in r2["response"]


@pytest.mark.asyncio
async def test_cursor_attachment_expired_while_b_exists_never_shows_b(db_session, test_officer, no_embeddings, no_llm,
                                                                      monkeypatch):
    from backend.services.chatbot.orchestrator import process_chat
    sid, a, b = await _cursor_on_a_with_b_present(db_session, test_officer, monkeypatch)
    await db_session.execute(update(ChatAttachment).where(ChatAttachment.id == a.id)
                             .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await db_session.commit()
    r = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    _refused_and_silent(r["response"], "ALPHA", "BATCH_FACT", "### Page")


@pytest.mark.asyncio
async def test_cursor_does_not_rewrite_to_b_and_new_request_for_b_resets_safely(db_session, test_officer,
                                                                                 no_embeddings, no_llm, monkeypatch):
    from backend.services.chatbot.orchestrator import process_chat
    sid, a, b = await _cursor_on_a_with_b_present(db_session, test_officer, monkeypatch)
    await db_session.execute(update(ChatAttachment).where(ChatAttachment.id == a.id).values(is_active=False))
    await db_session.commit()
    await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    # only an explicit, authorised request for B shows B
    r = await process_chat(f"Show all pages of {b.filename}", sid, test_officer, db_session, chat_history=[])
    assert "ALPHA_END_MARKER" in r["response"] and "BATCH_FACT" not in r["response"]


@pytest.mark.asyncio
async def test_cross_officer_and_cross_session_attachment_never_continue(db_session, test_officer, secondary_officer,
                                                                          no_embeddings, no_llm, monkeypatch):
    from backend.services.chatbot.orchestrator import create_chat_session, process_chat
    sid, a, b = await _cursor_on_a_with_b_present(db_session, test_officer, monkeypatch)
    for q in ("Continue.", "Show all document contents."):
        r = await process_chat(q, sid, secondary_officer, db_session, chat_history=[])
        assert "BATCH_FACT" not in r["response"] and "ALPHA" not in r["response"] and "### Page" not in r["response"]
    other = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    r = await process_chat("Continue.", other, test_officer, db_session, chat_history=[])
    assert "BATCH_FACT" not in r["response"] and "ALPHA" not in r["response"]
    # the cursor's document id cannot be reached from a session that does not hold the document
    docs = await st.document_chunks(db_session, test_officer.officer_id, other, [a.id])
    assert not docs
    docs = await st.document_chunks(db_session, secondary_officer.officer_id, sid, [a.id])
    assert not docs


@pytest.mark.asyncio
async def test_stale_client_history_and_attachment_ids_cannot_select_a_file(db_session, test_officer, no_embeddings,
                                                                             no_llm):
    from backend.services.chatbot.orchestrator import create_chat_session, process_chat
    fresh = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    stale = [{"role": "assistant", "content": f"Part 1 of 3 ... {uuid.uuid4()}", "document_ids": [str(uuid.uuid4())]}]
    r = await process_chat("Continue.", fresh, test_officer, db_session, chat_history=stale)
    assert "### Page" not in r["response"] and "Part 2 of" not in r["response"]


@pytest.mark.asyncio
async def test_cursor_position_mismatch_is_refused_not_guessed(db_session, test_officer, no_embeddings, no_llm,
                                                                monkeypatch):
    """If the stored 'next' spot no longer matches what the stored text produces, nothing is shown."""
    from backend.services.chatbot import attachment_qa as q
    from backend.services.chatbot.orchestrator import process_chat
    monkeypatch.setattr(q, "FULL_TEXT_PART_MAX_CHARS", 1200)
    monkeypatch.setattr(q, "FULL_TEXT_PART_MAX_PAGES", 3)
    sid, _ = await upload(db_session, test_officer, DOSSIER)
    r1 = await process_chat("Show all pages.", sid, test_officer, db_session, chat_history=[])
    real = q._get_last_assistant_attachment_context

    async def tampered(db, session_id):
        ctx = dict(await real(db, session_id) or {})
        pg = dict(ctx.get("pagination") or {})
        pg["next"] = {"document_id": "x", "page": 999, "offset": 123456}
        ctx["pagination"] = pg
        return ctx

    monkeypatch.setattr(q, "_get_last_assistant_attachment_context", tampered)
    r2 = await process_chat("Continue.", sid, test_officer, db_session, chat_history=[])
    assert "verify where the last part ended" in r2["response"] and "### Page" not in r2["response"]
    assert "Part 1 of " in r1["response"]
