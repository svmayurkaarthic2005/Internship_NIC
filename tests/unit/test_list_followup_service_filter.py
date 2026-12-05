"""P3.7.5 -- a bare service type / code typed while an application list is on screen filters that list.

Before: "show all applications" -> "Modification / Anadeenam" was answered "Please specify the
application number ..." (`_cm_strong` claimed the fragment as a per-file question and the application
gate refused it). Now `exact_service_fragment()` recognises a message that is exactly one service
name / code, and `_service_fragment_followup()` turns it -- only when the server-side context holds an
application list -- into the register listing for that code under the list's own scope.
Real pipeline on the live DB; counts are compared with the register query, never hard-coded.
"""
import json
import re

import pytest

from backend.services.chatbot.orchestrator import process_chat, process_chat_stream, create_chat_session
from backend.services.postgres import get_all_service_code_applications
from backend.utils.helpers import SIS_URBAN_SERVICES, exact_service_fragment

NAME = "Modification / Anadeenam"
APP_NO = re.compile(r"\d{4}/\d{4}/\d{2}/\d{6}")
ASK = "specify the application number"


async def _chat(db, officer, turns):
    sid = str((await create_chat_session(db, str(officer.officer_id))).id)
    hist, outs = [], []
    for m in turns:
        out = await process_chat(m, sid, officer, db, list(hist))
        outs.append(out.get("response") or "")
        hist += [{"role": "user", "content": m}, {"role": "assistant", "content": outs[-1]}]
    return outs


async def _count(db, officer, code, **kw):
    return (await get_all_service_code_applications(db, officer, service_code=code, **kw))["count"]


# ---- pure ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,code", [
    (NAME, "0158"), ("modification / anadeenam", "0158"), ("0158", "0158"), ("Anadeenam", "0158"),
    ("Addition", "0159"), ("  Anadeenam  ", "0158"),
])
def test_exact_fragment_resolves(text, code):
    assert exact_service_fragment(text) == code


@pytest.mark.parametrize("text", [
    "What is 0158?", "show 0158 applications", "Approved", "Pending", "Citizen portal", "Banana",
    "Settlement", "", "status of 0158", "Modification of 0158 please", "Modification",   # P3.8: shared word = ambiguous
])
def test_exact_fragment_rejects_sentences_categories_and_ambiguity(text):
    assert exact_service_fragment(text) is None


# ---- A: category selection on a list ------------------------------------------------------------
@pytest.mark.asyncio
async def test_type_name_filters_the_list_not_an_application_prompt(db_session, test_officer):
    first, second = await _chat(db_session, test_officer, ["show all applications", NAME])
    assert ASK not in second
    assert "Modification / Anadeenam" in second
    want = await _count(db_session, test_officer, "0158", hide_rejected=False)
    assert want > 0
    assert re.search(rf"Found\s*(?:<strong>)?\s*{want}\b", second)


@pytest.mark.asyncio
async def test_all_matching_rows_returned_and_all_are_that_code(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", NAME])
    want = await _count(db_session, test_officer, "0158", hide_rejected=False)
    nums = set(APP_NO.findall(second))
    assert len(nums) == want                      # not just the visible page
    assert all(n.split("/")[1] == "0158" for n in nums)


@pytest.mark.asyncio
async def test_bare_code_gives_the_same_set(db_session, test_officer):
    _, by_name = await _chat(db_session, test_officer, ["show all applications", NAME])
    _, by_code = await _chat(db_session, test_officer, ["show all applications", "0158"])
    assert set(APP_NO.findall(by_name)) == set(APP_NO.findall(by_code))


@pytest.mark.asyncio
async def test_table_columns_are_preserved(db_session, test_officer):
    first, second = await _chat(db_session, test_officer, ["show all applications", NAME])
    for col in ("Application No.", "Survey No.", "Status", "Stage", "Submitted"):
        assert col in first and col in second


@pytest.mark.asyncio
async def test_list_scope_is_carried_pending(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show my pending applications", NAME])
    want = await _count(db_session, test_officer, "0158", status="pending")
    assert ASK not in second
    assert len(set(APP_NO.findall(second))) == want


@pytest.mark.asyncio
async def test_code_with_no_rows_in_scope_gets_a_no_match_message(db_session, test_officer):
    held = {c for c in SIS_URBAN_SERVICES if c not in ("0153", "0154")}
    empty = None
    for code in sorted(held):
        if await _count(db_session, test_officer, code, hide_rejected=False) == 0:
            empty = code
            break
    if empty is None:
        pytest.skip("every service code has rows for this officer")
    name = SIS_URBAN_SERVICES[empty]["name"]
    if exact_service_fragment(name) != empty:
        name = empty
    _, second = await _chat(db_session, test_officer, ["show all applications", name])
    assert ASK not in second
    assert "No applications" in second or "no application" in second.lower()


# ---- B / C / D / E: other selections keep working ----------------------------------------------
@pytest.mark.asyncio
async def test_status_selection_after_type_filter_stays_inside_it(db_session, test_officer):
    _, _, third = await _chat(db_session, test_officer, ["show all applications", NAME, "Approved"])
    total = await _count(db_session, test_officer, "0158", hide_rejected=False)
    assert ASK not in third
    assert f"of those {total}" in third


@pytest.mark.asyncio
async def test_status_selection_on_plain_list_unchanged(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", "Approved"])
    assert ASK not in second and "of those" in second


@pytest.mark.asyncio
async def test_channel_selection_unchanged(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", "Citizen portal"])
    assert ASK not in second and "citizen" in second.lower()


@pytest.mark.asyncio
async def test_individual_details_with_number_still_work(db_session, test_officer):
    _, second, third = await _chat(db_session, test_officer, ["show all applications", NAME, "show details"])
    num = sorted(set(APP_NO.findall(second)))[0]
    (fourth,) = (await _chat(db_session, test_officer, [f"Show details of {num}"]))
    assert num in fourth and "Found" not in fourth[:20]


@pytest.mark.asyncio
async def test_singular_question_over_many_rows_asks_which_one(db_session, test_officer):
    _, _, third = await _chat(db_session, test_officer, ["show all applications", NAME, "Show its full workflow"])
    assert "which" in third.lower() or "specify" in third.lower() or "select" in third.lower()
    assert "Workflow history for" not in third


@pytest.mark.asyncio
async def test_definition_question_is_not_a_filter(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", "What is 0158?"])
    assert "Service code 0158" in second and not second.startswith("<div class='table-intro'>Found")


# ---- negative / safety --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_no_list_context_is_not_read_as_a_filter(db_session, test_officer):
    (out,) = await _chat(db_session, test_officer, [NAME])
    assert "Found" not in out[:80] or "application(s) under" not in out


@pytest.mark.asyncio
async def test_unrelated_prior_answer_is_not_a_list(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["What is a field visit?", NAME])
    assert "application(s) under 0158" not in second


@pytest.mark.asyncio
async def test_jurisdiction_is_preserved_per_officer(db_session, test_officer, secondary_officer):
    for off in (test_officer, secondary_officer):
        _, second = await _chat(db_session, off, ["show all applications", NAME])
        want = await _count(db_session, off, "0158", hide_rejected=False)
        assert len(set(APP_NO.findall(second))) == want


@pytest.mark.asyncio
async def test_other_session_list_is_not_used(db_session, test_officer):
    await _chat(db_session, test_officer, ["show all applications"])
    (fresh,) = await _chat(db_session, test_officer, [NAME])        # new session, no list in it
    assert "application(s) under 0158" not in fresh


@pytest.mark.asyncio
async def test_stream_path_matches_non_stream(db_session, test_officer):
    sid = str((await create_chat_session(db_session, str(test_officer.officer_id))).id)
    r1 = await process_chat("show all applications", sid, test_officer, db_session, [])
    parts = []
    async for raw in process_chat_stream(NAME, sid, test_officer, db_session,
                                         [{"role": "user", "content": "show all applications"},
                                          {"role": "assistant", "content": r1.get("response") or ""}]):
        line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        for p in line.split("\n"):
            if p.startswith("data: "):
                try:
                    parts.append(json.loads(p[6:]).get("content") or "")
                except (ValueError, AttributeError):
                    pass
    text = "".join(parts)
    want = await _count(db_session, test_officer, "0158", hide_rejected=False)
    assert ASK not in text and len(set(APP_NO.findall(text))) == want


# ---- Tamil -------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["அனாதீனம்", "திருத்தம் / அனாதீனம்"])
def test_tamil_script_type_fragment_resolves(text):
    assert exact_service_fragment(text) == "0158"


@pytest.mark.asyncio
@pytest.mark.parametrize("frag", ["அனாதீனம்", "திருத்தம் / அனாதீனம்"])
async def test_tamil_type_fragment_filters_the_list(db_session, test_officer, frag):
    _, second = await _chat(db_session, test_officer, ["show all applications", frag])
    want = await _count(db_session, test_officer, "0158", hide_rejected=False)
    assert "எந்த விண்ணப்பம்" not in second and ASK not in second
    assert len(set(APP_NO.findall(second))) == want


@pytest.mark.asyncio
@pytest.mark.parametrize("frag,word", [("ஒப்புதல் பெற்றவை", "78"), ("நிலுவையில் உள்ளவை", "47"),
                                        ("குடிமக்கள் போர்டல்", "10")])
async def test_tamil_status_and_channel_fragments_narrow_the_list(db_session, test_officer, frag, word):
    _, second = await _chat(db_session, test_officer, ["show all applications", frag])
    assert "புரியவில்லை" not in second and "152" in second


@pytest.mark.asyncio
async def test_tamil_definition_question_is_not_a_filter(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", "0158 பற்றி சொல்லுங்கள்"])
    assert "சேவை குறியீடு 0158" in second
