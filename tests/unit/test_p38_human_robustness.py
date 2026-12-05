"""P3.8 human-like input: Tanglish normalisation, service-name typos, ambiguity, number safety."""
import re
import pytest

from backend.services.chatbot.tanglish_norm import normalise
from backend.services.chatbot.orchestrator import process_chat, create_chat_session
from backend.utils.helpers import exact_service_fragment, ambiguous_service_word


@pytest.mark.parametrize("raw,want", [
    ("ella applications-um kaatu", "show all applications"),
    ("ella applications um kaatu", "show all applications"),
    ("pending la irukkura applications kaatu", "show pending applications"),
    ("approved mattum", "only approved"),
    ("intha application oda status enna?", "what is the status of this application"),
    ("indha application eppo submit pannanga?", "when was this application submitted"),
    ("idhu eppo submit aachu?", "when was it submitted"),
    ("reject aana reason enna?", "what is the rejection reason"),
    ("indha application oda workflow kaatu", "show the workflow of this application"),
    ("ithoda workflow enna?", "what is the workflow of this application"),
    ("approved evlo?", "how many approved"),
    ("citizen portal la vandhadhu mattum", "from citizen portal only"),
    ("showall applications", "show all applications"),
    ("show allll applications", "show all applications"),
])
def test_tanglish_and_slips_normalise(raw, want):
    assert normalise(raw) == want


@pytest.mark.parametrize("raw", ["Show details of 2026/0158/02/000002", "show pending applications",
                                 "status of 2026/0158/02/000002", "What is a field visit?"])
def test_plain_english_and_numbers_untouched(raw):
    assert normalise(raw) == raw


@pytest.mark.parametrize("text", ["modifcation / anadeenam", "modificaton / anadeenam", "modification / anadhenam",
                                  "modification / anaadheenam", "anadeenam"])
def test_service_name_typos_resolve_to_one_code(text):
    assert exact_service_fragment(text) == "0158"


@pytest.mark.parametrize("text", ["Modification", "Settlement", "banana", "pending", "0158x", "modification of 0158"])
def test_ambiguous_or_unrelated_never_resolves(text):
    assert exact_service_fragment(text) is None


def test_ambiguous_word_lists_every_candidate():
    assert {c for c, _ in ambiguous_service_word("Modification")} >= {"0158", "0162"}
    assert ambiguous_service_word("Anadeenam") == [] and ambiguous_service_word("what is 0158?") == []


async def _ask(db, officer, turns):
    sid = str((await create_chat_session(db, str(officer.officer_id))).id)
    hist, out = [], None
    for m in turns:
        out = await process_chat(m, sid, officer, db, list(hist))
        hist += [{"role": "user", "content": m}, {"role": "assistant", "content": out.get("response") or ""}]
    return out.get("response") or ""


@pytest.mark.asyncio
async def test_ambiguous_service_word_asks_which(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["show all applications", "Modification"])
    assert "more than one service" in text and "0158" in text and "specify the application number" not in text


@pytest.mark.asyncio
async def test_typo_service_name_filters_the_list(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["show all applications", "modifcation / anadeenam"])
    assert "under 0158" in text


@pytest.mark.asyncio
async def test_tanglish_follow_up_keeps_the_application(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["Show details of 2026/0158/02/000002", "idhu eppo submit aachu?"])
    assert "2026-01-01" in text and "000002" in text


@pytest.mark.asyncio
async def test_tanglish_status_refinement_stays_inside_the_list(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["show all applications", "0158", "approved mattum"])
    assert re.search(r"of those \d+", text)


@pytest.mark.asyncio
async def test_mistyped_application_number_is_never_corrected(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["Show details of 2026/0158/02/00002"])
    assert "does not exist" in text and "2026/0158/02/00002" in text
    assert not re.search(r"2026/0158/02/000002", text)


def test_short_shared_word_is_ambiguous():
    assert len(ambiguous_service_word("TSLR")) >= 3


@pytest.mark.asyncio
async def test_this_service_with_no_service_on_screen_asks_which(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["எல்லா விண்ணப்பங்களையும் காட்டு", "இந்த சேவைக்கான விண்ணப்பங்களைக் காட்டு"])
    assert "எந்த சேவை" in text


@pytest.mark.asyncio
async def test_approved_only_phrase_is_a_register_filter_after_a_focus(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["2026/0158/02/000002", "show approved applications only"])
    assert re.search(r"Found 78 approved", re.sub(r"<[^>]+>", "", text))


@pytest.mark.asyncio
async def test_tamil_approved_synonym_is_a_status_filter(db_session, test_officer):
    text = await _ask(db_session, test_officer, ["அனுமதிக்கப்பட்ட விண்ணப்பங்கள் மட்டும் காட்டு"])
    assert "78" in text


def test_this_service_after_a_code_definition_means_that_code():
    from backend.services.chatbot import orchestrator as o
    hist = [{"role": "assistant", "content": "Service code 0154 = ISD"}]
    assert "0154" in o._this_service_from_history("show this service applications", hist)
    assert o._this_service_from_history("show this service applications", []) == "show this service applications"
