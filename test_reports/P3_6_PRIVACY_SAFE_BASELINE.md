# P3.6 privacy-safe revalidation — baseline (2026-12-03)

No personal values appear in this report.

## 1. Privacy precondition
* `PRIVACY_CLEANUP_REPORT.md` read. It records: the original resume was never in the project; the person's name and
  filename were replaced in 7 untracked files and 10 local `chat_messages` rows (updated by id, nothing deleted);
  final search 0 matches.
* Re-verified before any work: a case-insensitive search of the whole working tree (excluding `.git`, `.venv`)
  for the person's surname returned **0 files** (count only; nothing printed).
* Fixtures present: `resume_kavya.{pdf,docx,txt}` (fictional, tracked, left alone), `sis_*` synthetic packs,
  `backend/test_fixtures/*`. No person-specific document exists. Generic project-extraction tests exist
  (`test_document_qa_retrieval.py`, section 22 added below).
* Not covered by that cleanup (unchanged, listed there): Claude session transcripts, Ollama state, browser
  profiles, OS temp, backups, content of `var/attachments`.

## 2. Repository state before editing
| item | value |
|---|---|
| branch / HEAD | `main` @ `9435dac` |
| staged | `backend/services/chatbot/negq.py` (M), `tests/unit/test_document_full_content_display.py` (M), `test_reports/P3_6_DOCUMENT_DISPLAY_BASELINE.md` (A), `test_reports/P3_6_DOCUMENT_FULL_CONTENT_DISPLAY_REPORT.md` (A) |
| unstaged tracked changes | none |
| untracked | `scratch/*`, earlier document-QA reports, `test_reports/qbank_artifacts/*`, the two privacy reports |
| tests (before) | `tests/unit`: 616 passed (privacy report); document display + retrieval suites: 104 passed |

Nothing was committed, pushed, reset, cleaned or stashed. The index was not touched (`git add` never run).

## 3. What the existing implementation already did (reused, not rebuilt)
`attachment_qa.plan_answer` → `KIND_DETERMINISTIC` → `render_content_dump` → `execute_plan[_stream]` (no prompt, no
model); stored chunks from `attachment_store.document_chunks` with `strip_overlap_prefix`; the cursor is
`pagination{part_index,total_parts,has_more}` in the assistant message's `structured_data`, saved by
`save_chat_messages` only **after** the stream finishes; `continue` handled by `_CONTINUATION_COMMAND_RE`.

## 4. Gaps found by inspection (all confirmed by a test or live run later)
1. `_CONTENT_REQUEST_RE` had no Tamil / Tanglish branch.
2. "Show all extracted document contents" was not recognised (an adjective between "all" and the noun).
3. A page larger than one part was emitted whole (never split by offset); a one-page document could not paginate.
4. `build_chunks` cut long pages at arbitrary offsets, splitting a word across two chunks; the display then showed
   the word as two bullets.
5. `continue` fell back to *any selected file* if the stored file was gone, instead of refusing.
6. In the browser, `formatBotMessage` turned a run such as "4. Allocation table" into `<ol><li>`, which the
   browser shows as "1." (source numbering altered).
