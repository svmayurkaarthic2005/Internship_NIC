# P3.6 baseline — how an uploaded document is stored and read back

Inspected 2026-12-03 against the live `sis_chatbot_db`.

## Storage (no second extraction store was added)

| Concern | Authoritative location |
|---|---|
| File metadata, status, OCR status | `chat_attachments` (`filename`, `file_ext`, `status`, `status_detail`, `content_hash`, `expires_at`; failed OCR pages are recorded in `status_detail`) |
| Session / officer association | `chat_attachments.session_id` / `officer_id`; every chunk and row query filters on both (`attachment_store`) |
| Extracted text with page numbers | `attachment_chunks` — one row per retrievable segment with its location (PDF page, DOCX range / table, TXT lines) and a rendered citation; the page text is **not** a separate table |
| CSV rows | `attachment_rows` (verbatim) |
| Embeddings | `attachment_chunks.embedding` (pgvector), used only to *order* retrieval, never to decide what a full-display shows |

Page-level text is therefore persisted in `attachment_chunks` independently of the vector index: the
full-display path reads `attachment_store.document_chunks()` (every chunk, in page/chunk order, no top-k,
no score floor) and removes chunk overlap with `strip_overlap_prefix()` before rendering
(`attachment_qa._dedupe_ordered_chunks`). It never uses similarity ranking.

## Request flow

`orchestrator` → `attachment_qa.plan_answer()` → `AttachmentPlan` → `execute_plan[_stream]()`.
A `KIND_DETERMINISTIC` plan with no prompt is emitted as-is (no Ollama call); the same text goes out through
SSE in `process_chat_stream` and as a single body in `process_chat`.

## Defect found by the live run

`negq.explain_rewrite()` treats *summarise/summarize* as a brief/explain word, so "summarize the entire
document" became "explain entire document" before the document layer saw it. That is a verbatim content
request, so the officer got a page dump instead of a summary (and "summarize this document" became
"explain this document" and was refused). Fixed in `negq.py` (document words are never an
"explain <subject>" glossary rewrite); regression test `test_summarize_document_is_not_rewritten_to_explain`.
