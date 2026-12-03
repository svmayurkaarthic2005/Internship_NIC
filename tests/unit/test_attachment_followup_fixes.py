from backend.services import csv_ops
from backend.services.chatbot import sdattach_qa

HEADERS = ["Status", "Fee"]
ROWS = [{"Status": "Approved", "Fee": "100"}, {"Status": "Pending", "Fee": "50"},
        {"Status": "Approved", "Fee": "200"}]


def test_attached_file_is_not_an_sd_attachment_question():
    assert not sdattach_qa.claims("In the attached file, how many applications are Approved?")
    assert not sdattach_qa.claims("what is the total in register.csv")
    assert sdattach_qa.claims("show the attached files for 2026/0154/02/015395")
    assert sdattach_qa.claims("how many sd attachments does the application have")


def test_execute_restrict_rows_keeps_original_numbering():
    op = csv_ops.parse_csv_question("total fee", HEADERS, ROWS)
    res = csv_ops.execute(op, HEADERS, ROWS, restrict_rows=[1, 3])
    assert res.value == 300 and res.rows == [1, 3]
    assert csv_ops.execute(op, HEADERS, ROWS).value == 350


import pytest
from types import SimpleNamespace
from backend.services.chatbot import attachment_qa


@pytest.mark.asyncio
async def test_pdf_status_channel_compared_with_register(db_session):
    from sqlalchemy import select
    from backend.models import ServiceRegisterEntry as R
    n, st, ch = (await db_session.execute(
        select(R.application_number, R.status, R.submission_channel).limit(1))).one()
    wrong = "approved" if st != "approved" else "rejected"
    ev = SimpleNamespace(content=f"{n} | Status: {wrong} | Channel: {ch}")
    out = await attachment_qa._field_compare([ev], db_session, [n])
    assert out[n]["status"] == (wrong, st) and out[n]["channel"][0] == out[n]["channel"][1]
    html = attachment_qa._crosscheck_card("t", [(n, "in_jurisdiction")], {n: 1}, out, False, "f.pdf")
    assert f"{wrong} → {st} ✘" in html and "1 mismatch(es)" in html


def test_db_cross_check_cue_covers_db_and_tamil():
    for m in ["compare the status of X in the pdf with the database",
              "does 2026/0154/02/999999 exist in the DB?",
              "pdf-இல் உள்ள விண்ணப்பங்களை DB உடன் ஒப்பிடு"]:
        assert attachment_qa._DB_CROSS_CHECK_RE.search(m), m


def test_show_rows_filter_has_no_projection_column():
    H = ["App No", "Status", "Visit Status"]
    R = [{"App No": "T1", "Status": "Approved", "Visit Status": "Done"}]
    for q in ["show all Approved rows in the attached file", "show rows where Status is Approved"]:
        op = csv_ops.parse_csv_question(q, H, R)
        assert op.op == "filter" and op.column is None and op.conditions[0].value == "Approved"
    assert csv_ops.parse_csv_question("show the Visit Status of Approved rows", H, R).column == "Visit Status"


def test_line_fact_cues_match_tanglish_and_tamil():
    assert attachment_qa._FACT_CUES["status"].search("PDF la irukkura X oda status enna?")
    assert attachment_qa._FACT_CUES["channel"].search("pdf-ல் உள்ள X வழி என்ன?")


def test_service_code_check_gate():
    ask = attachment_qa
    for m in ["compare the service codes in the attached csv with our database",
              "which service codes in the csv are not valid in our register?",
              "what is service code 0999 in the attached csv?"]:
        assert ask._SC_WORD_RE.search(m) and ask._SC_ASK_RE.search(m), m
    # a plain row filter on a code is not a validity question
    assert not ask._SC_ASK_RE.search("show rows where service code is 0154")
    assert ask._SC_TEXT_RE.search("Service code: 0999 was requested").group(1) == "0999"
