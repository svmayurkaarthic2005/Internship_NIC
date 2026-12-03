# P3.6.1 — Full-document display hardening: report (2026-12-03)

All documents are synthetic. No personal values appear here. No `git add`, commit, push, reset, clean or stash was run.

## 1. Baseline state
See `P3_6_1_DOCUMENT_DISPLAY_HARDENING_BASELINE.md` (unit suite 664 passed at start; sanitizer page 21 checks).

## 2. Privacy precondition
Fixtures are synthetic (`p36_*`, `p361_*`, `sis_*`, fictional resume). The earlier surname search (0 files) was **not repeated**: the surname is deliberately recorded nowhere. Substitute check: the files changed here contain 0 email / phone patterns.

## 3. Tamil / Tanglish (A)
`_CONTENT_REQUEST_RE` gained Tamil (quantifier + noun + show-verb) and Tanglish branches. The pipeline's Tanglish normaliser rewrites "ella"/"எல்லா" to `all` before the planner, so `all` is accepted as a quantifier in both branches (this was the cause of "ella pages um kaatu" and "எல்லா பக்கங்களையும் காட்டு" falling to a register listing / LLM).
Supported (live, .txt and .docx, 0 model calls): ஆவணத்தில் உள்ள அனைத்து உள்ளடக்கத்தையும் காட்டு · முழு ஆவணத்தையும் காட்டு · எல்லா பக்கங்களையும் காட்டு · அனைத்து தகவல்களையும் காட்டு · document la irukura ella content um kaatu · full document ah kaatu · ella pages um kaatu · extracted content ellame kudu.
Not caught (by design): summaries/outlines ("ஆவணத்தின் சுருக்கம் காட்டு", "document summary sollu") and SIS lists ("ella pending application details kaatu").

## 4. Adjective variants (B)
"show all extracted / available document contents", "display all extracted text", "display complete extracted contents", "show all the extracted information", "list all information present in the document" all select full display. "Summarize" is still not rewritten by `negq.explain_rewrite`.

## 5. Large-page pagination (C)
Pages over the part budget (20,000 chars / 15 pages) are split by stable character offsets (paragraph → newline → sentence → whitespace); an unbroken token longer than the budget stays whole. Cursor carries document id, page, offset, part index/total, completion; `Total pages` header added.
Live: one-page PDF (~42k chars) → 3 parts (20006 / 20018 / 3754 chars), starts at offsets 0 / 19771 / 39552, words identical to source. 40-page PDF with three long pages → 10 parts, pages in order, each marker exactly once, words identical.

## 6. Chunking (D)
`_safe_cut` in `attachment_store.build_chunks`: paragraph, line, sentence, whitespace; next chunk starts on a word boundary inside the overlap. No split words; exact reconstruction tested.

## 7. Cursor security (E)
Continuation uses only the document ids in the cursor (no fallback), revalidated each turn for officer, session and availability. Removed/expired A with B present → "The document I was displaying is no longer available…", never B. Another officer/session, stale client ids and a tampered cursor are refused without revealing existence; an explicit request for B resets cleanly. Live API and Files-panel UI both confirmed (DELETE 200, refusal, no B content).

## 8. Frontend numbering (F)
`chat.js`: runs starting at N → `<ol start=N>`; runs with gaps → `<li value=N>`; ordinary 1-based list unchanged. Sanitizer keeps `start`/`value` only when digits. **Bug found in the browser:** the bullet-list step trimmed the newline after `</ul>`, so a numbered run directly after a bullet lost its first item to the bullet. Fixed (`'</ul>\n'`). `chat.js?v=20261203_003`.
DOM in the real chat: `4./5./6.` → `ol[start=4]` 3 items; `1./3./4.` → values 1,3,4; ordinary list plain.

## 9. Completeness
Every extracted character is shown in order: word-for-word equality checked live on the one-page and 40-page PDFs and the Tamil files.

## 10. Long-document live results
| doc | parts | model calls | per-part time |
|---|---|---|---|
| one large page | 3 | 0 | 574 / 580 / 592 ms |
| 40 pages, 3 long | 10 | 0 | 578–686 ms (one cold 2.6 s) |
| memo (2 pages) | 1 | 0 | 520–700 ms |

## 11. Browser DOM evidence
Memo: full content, "List all data", Tamil and Tanglish → no cards/tables, no overflow; outline → headings answer. Large page: Part 1–3 of 3 ending "All 3 part(s) displayed." 40-page: Part 1 of 10 then removal refusal. Console: no errors on the final page load (earlier errors came from my own stuck driver clicking Stop and a stopped static server).

## 12. Isolation tests
Cross-officer, cross-session, removed-A-with-B, expired-A-with-B, tampered cursor, stale history: all in `test_p361_display_hardening.py`.

## 13. Summary / outline regression
Summary still uses the LLM (4 calls in the live memo run, ~88 s on this CPU host); outline and full display use none.

## 14. Test counts
* `tests/unit/test_p361_display_hardening.py`: 58 passed.
* Full `tests/unit`: **726 passed** in 283 s (664 at start).
* Sanitizer page `tests/frontend/test_sanitize_bot_html.html`: **PASS, 26 / 26**.

## 15. Performance
Deterministic display ≈ 0.5–0.7 s per part, zero Ollama calls. Only summary/other LLM paths are slow (CPU-only Ollama).

## 16. Files changed
`backend/services/chatbot/attachment_qa.py`, `backend/services/attachment_store.py`, `frontend/js/chat.js`, `frontend/chatbot.html`, `tests/frontend/test_sanitize_bot_html.html`, `tests/unit/test_document_full_content_display.py`, new `tests/unit/test_p361_display_hardening.py`, `tests/fixtures/docqa/make_p36_fixtures.py` + `p361_*` PDFs, this report and the baseline.

## 17. Limitations
* The Tamil summary is extractive and can contain the last source line.
* A second "Continue." after completion/refusal returns the grounded "could not find" reply.
* An unbroken token longer than the budget produces an oversized part (documented).
* Surname privacy search not repeated (see §2).

## 18. Git preservation
Index untouched; staged and unstaged changes, untracked reports and fixtures preserved. Temporary `frontend/_p361_tmp` and `tests/unit/test_zz_dbg.py` deleted.
