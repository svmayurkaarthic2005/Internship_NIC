# P3.6 — Deterministic full-document display: privacy-safe revalidation (2026-12-03)

Supersedes the earlier P3.6 report. No personal data appears here; every fixture is invented.

## 1. Privacy cleanup verification
`PRIVACY_CLEANUP_REPORT.md` and the baseline were read. A search of the working tree for the removed person's
surname returned 0 files. Remaining fixtures are synthetic; generic project-extraction tests exist. Items outside the
project (session transcripts, Ollama, browser profiles, `var/attachments` content) stay out of scope, as that report says.

## 2. Existing implementation reused
`plan_answer` → `KIND_DETERMINISTIC` → `render_content_dump` → `execute_plan[_stream]`; `document_chunks`,
`strip_overlap_prefix`; cursor in `chat_messages.structured_data.pagination`, saved after the stream completes.
No new store, embedding, vector DB, Redis or global state.

## 3. Defects found and fixed
| # | defect | fix |
|---|---|---|
| 1 | no Tamil / Tanglish full-content cue | new branch in `_CONTENT_REQUEST_RE` (substring match, no `\b`) |
| 2 | "show all extracted document contents" not recognised | adjectives allowed between "all" and the noun |
| 3 | a page larger than one part was emitted whole | `_split_oversized_groups`: line cuts, fixed offsets for one huge line, "(continued n/m)" |
| 4 | `build_chunks` cut pages mid-word, so the display showed one word as two bullets | cut at a line end or space; overlap starts on a word boundary; renderer rejoins a line cut at a space |
| 5 | `continue` fell back to any selected file if its file was gone | refuses ("no longer available", English / Tamil) |
| 6 | browser turned "4. Allocation table" into `<ol>` and showed "1." | `chat.js` makes a list only for runs numbered 1..k; `?v=` bumped to `20261203_001` |
Also: a `Total pages: N` line in the header; part budgets now count newlines.

## 4. Routing
Full content, outline, summary and targeted QA stay separate. Verified for the 11 spec phrases, 3 Tamil and 3 Tanglish
phrases (full content) and 12 outline / summary / QA phrases (not full content).

## 5. Source of truth and ordering
Stored extracted chunks, in page order, overlap removed; never top-k, never an earlier assistant message. OCR-failed
pages get an explicit placeholder (existing tests). Limits: DOCX keeps paragraph / table ranges as stored; TXT keeps
line order; bullets are normalised to "- " lines.

## 6. Pagination and cursor
Budget 20,000 chars / 15 pages a part; one page larger than that is split. Cursor lives in the last assistant message of
**this session**, so a new chat or another officer cannot inherit it; the document ids it names must still be selectable.
A new full-display request starts at Part 1. The message is saved only after the stream ends, so an interrupted stream
leaves the cursor unmoved (tested: abort mid-Part 2, retry returns Part 2).

## 7. SSE
Existing protocol; content pieces, then a `coverage` event; zero model calls. Streamed and non-streamed text identical
for the 40-page file (72,729 characters, 4 parts).

## 8–10. Coverage (live API, real extraction vs delivered words)
| fixture | pages | extracted chars | parts | word sequence equal | page order errors | missing / duplicate spans |
|---|---|---|---|---|---|---|
| A two-page | 2 | 511 | 1 | yes | 0 | 0 / 0 |
| B ten-page | 10 | 5,973 | 1 | yes (unit) | 0 | 0 / 0 |
| C forty-page | 40 | 68,699 | 4 (pages 1–11, 12–21, 22–31, 32–40) | yes, 6,160 words | 0 | 0 / 0 |
Every PAGE_nnn_MARKER and UNIQUE_FACT appears exactly once, in order. No page failed extraction. Coverage 100%.
The A sequence: Q2–Q4 identical full text; Q5 page 2 only; Q6 summary (LLM); Q7 headings only.

## 11. Browser DOM (real frontend, logged-in test officer, localhost)
Fixture A: full display and Page 2 correct (numbering preserved after fix 6). Fixture C: Parts 1–4 plus a final
"continue": headings 1–40 in order, markers in order, 0 cards, 0 tables, no horizontal overflow, no partial-response
warning, correct "Type continue…" / "All 4 part(s) displayed". Page reload restored the conversation. Tamil notes
(TXT) displayed whole in both Tamil and Tanglish phrasing. A mid-stream abort was **not** exercised in the browser
(unit-tested only).

## 12. Synthetic resume
"What projects are mentioned?" → 3 projects; "List all projects" → the three names with technologies; second project →
Bus Arrival Board: Go, Redis, React; "Show all extracted document contents" → verbatim, in order, late-page fact present.

## 13. Model calls (counted from the server log)
Full-display requests (A ×3, C ×5 streamed + 4 non-streamed, D, Tamil): **0**. Summary and project QA: 1 each.

## 14. Performance
Full display 460–660 ms (small), 540–660 ms per 40-page part (one part 2.6 s on first use); summary 47 s on this
CPU-only host; project QA 10–23 s.

## 15. Security and isolation
Foreign session: 403 on `/chat`, `/chat/stream`; attachment list 404. `continue` in another session of the same
officer shows nothing; other officer gets no text (unit); expired file → refusal; two files → cursor follows its own
file. File identity is separate from `FollowupContext`.

## 16. Tests
* `python -m pytest tests/unit -q`: **664 passed in 275.43 s** (616 before; +48 collected tests, all in `test_document_full_content_display.py`, counting each parametrized case).
* Document display + retrieval suites: 153 passed (104 before).
* Frontend sanitizer page: **PASS**, 21 checks (2 new).

## 17. Remaining limitations
* A Tamil summary request on a short file returns the opening lines (extractive), not a model summary.
* Bullet normalisation ("- " prefix) is a display convention, not source formatting.
* OCR / scanned pages were only covered by existing placeholder tests.
* The browser abort case and external copies of data were not tested.

## 18. Files and Git safety
Changed: `backend/services/chatbot/attachment_qa.py`, `backend/services/attachment_store.py`, `frontend/js/chat.js`,
`frontend/chatbot.html`, `tests/unit/test_document_full_content_display.py`, `tests/frontend/test_sanitize_bot_html.html`.
New: `tests/fixtures/docqa/make_p36_fixtures.py` and its 6 outputs, `P3_6_PRIVACY_SAFE_BASELINE.md`, this report.
Nothing committed, pushed, reset, cleaned or stashed; the staging area was never touched.
