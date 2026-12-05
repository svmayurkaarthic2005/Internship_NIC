"""P3.8 -- fixes found by the real-browser acceptance run (officer arun_m@, live DB)."""
import re
import pytest

from backend.services import followup_context as fctx
from backend.services.chatbot.orchestrator import process_chat, create_chat_session
from backend.services.postgres import get_all_service_code_applications

APP_NO = re.compile(r"\d{4}/\d{4}/\d{2}/\d{6}")


async def _chat(db, officer, turns):
    sid = str((await create_chat_session(db, str(officer.officer_id))).id)
    hist, outs = [], []
    for m in turns:
        out = await process_chat(m, sid, officer, db, list(hist))
        outs.append(out)
        hist += [{"role": "user", "content": m}, {"role": "assistant", "content": out.get("response") or ""}]
    return outs


async def _first(db, officer, status):
    rows = (await get_all_service_code_applications(db, officer, service_code="0158", status=status,
                                                    hide_rejected=False))["applications"]
    return [r["application_number"] for r in rows]


def test_difference_question_is_a_pair_comparison_not_a_rule_question():
    ctx = fctx.FollowupContext(entity=fctx.ENTITY_APPLICATION_LIST, intent="compare_applications",
                               application_numbers=["2026/0158/02/000002", "2026/0158/02/001060"])
    for q in ("What is the difference in their stages?", "How do they differ?", "differences between them"):
        r = fctx.resolve(q, ctx)
        assert r.is_comparison and len(r.application_numbers) == 2, q


def test_general_difference_question_is_still_self_contained():
    from backend.services.chatbot.chat_followups import _followup_is_self_contained
    assert _followup_is_self_contained("What is the difference between ISD and NISD in the process?")
    assert not _followup_is_self_contained("What is the difference in their stages?")


@pytest.mark.asyncio
async def test_under_process_is_the_pending_filter(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", "Under process"])
    assert "of those" in (second.get("response") or "") and second.get("intent") != "general_query"


@pytest.mark.asyncio
async def test_status_filter_table_caption_matches_status(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["show all applications", "Approved"])
    td = second.get("table_data") or {}
    assert "pending" not in str(td.get("title") or td.get("query_type") or "").lower()


@pytest.mark.asyncio
async def test_two_register_only_numbers_both_found(db_session, test_officer):
    nums = (await _first(db_session, test_officer, None))[:2]
    assert len(nums) == 2
    (out,) = await _chat(db_session, test_officer, [f"Show details of {nums[0]} and {nums[1]}"])
    text = out.get("response") or ""
    assert nums[0] in text and nums[1] in text and "does not exist" not in text


@pytest.mark.asyncio
async def test_pair_comparison_card_has_stage(db_session, test_officer):
    nums = (await _first(db_session, test_officer, None))[:2]
    (out,) = await _chat(db_session, test_officer, [f"Compare {nums[0]} and {nums[1]}"])
    assert "Stage" in (out.get("response") or "")


@pytest.mark.asyncio
async def test_rejected_after_register_list_reads_the_hidden_rejected_rows(db_session, test_officer):
    want = len(await _first(db_session, test_officer, "rejected"))
    _, second = await _chat(db_session, test_officer, ["Show applications under 0158", "Filter rejected applications"])
    text = second.get("response") or ""
    if want:
        assert f"Found {want} rejected" in text.replace("<strong>", "").replace("</strong>", "")
    assert "None of those" not in text


@pytest.mark.asyncio
async def test_fresh_count_question_does_not_inherit_service_code(db_session, test_officer):
    _, second = await _chat(db_session, test_officer, ["How many 0158 applications are there?",
                                                       "How many applications came through CSC?"])
    assert "under 0158" not in (second.get("response") or "")
