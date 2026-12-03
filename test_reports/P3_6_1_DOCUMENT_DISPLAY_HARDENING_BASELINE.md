# P3.6.1 — baseline (2026-12-03)

No personal values appear here.

## Repository state found (not assumed)
`main` @ `9435dac`.
* **Staged (index, untouched):** `negq.py` (M), `P3_6_DOCUMENT_DISPLAY_BASELINE.md` (A), `P3_6_DOCUMENT_FULL_CONTENT_DISPLAY_REPORT.md` (A, plus later unstaged edits), `tests/unit/test_document_full_content_display.py` (M, plus unstaged additions).
* **Unstaged tracked (P3.6 revalidation work):** `attachment_qa.py`, `attachment_store.py`, `frontend/js/chat.js`, `frontend/chatbot.html`, `tests/frontend/test_sanitize_bot_html.html`, and the two files above.
* **Untracked:** scratch files, earlier document-QA reports, privacy reports, `P3_6_PRIVACY_SAFE_BASELINE.md`, `tests/fixtures/docqa/p36_*` and `make_p36_fixtures.py`.
* Unit suite at start: 664 passed. Frontend sanitizer page: PASS (21 checks).

## Privacy precondition
Fixtures are synthetic (`resume_kavya.*`, `p36_*`, `sis_*`). The earlier surname search returned 0 files and is repeated at the end.

## State of the six defects at the start (P3.6 work already in the tree)
| | defect | status at start |
|---|---|---|
| A | Tamil / Tanglish intent | Tamil: partly (quantifier + noun + verb); Tanglish: 2 narrow phrasings only |
| B | adjectives between "all" and noun | fixed for one adjective list; to be tested on the spec phrases |
| C | page larger than a part | split by line / fixed offset; no sentence or whitespace preference, no page + offset cursor |
| D | chunks split words | cut at newline or space; no paragraph / sentence preference |
| E | continuation fell back to another file | refusal added; not yet tested with a second file present, cursor carries no document / page / offset |
| F | frontend renumbering | numbering kept by falling back to text, not an `<ol start>`; nested / non-consecutive not tested |

No `git add`, commit, push, reset, clean or stash is run in this task.
