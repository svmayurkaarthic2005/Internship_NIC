"""
pgvector_store.py — Vector Store backed by PostgreSQL + pgvector
================================================================
Vector database for semantic search and RAG.

Tamil Nadu Survey Department — Sub Inspector Surveyor AI Assistant

All vector operations run inside the existing PostgreSQL ``sis_chatbot_db``
database using the ``pgvector`` extension.

Embedding model : nomic-embed-text via Ollama  (768 dimensions)
Index type      : HNSW cosine similarity  (vector_cosine_ops)
Sync transport  : psycopg2  (the RAG pipeline is synchronous)

Public API
----------
  init_pgvector()                                 — verify extension + table
  add_documents(docs)                             — bulk upsert with embeddings
  similarity_search(query, n_results, where_filter) — cosine ANN search
  delete_collection()                             — TRUNCATE knowledge_embeddings
  get_collection_stats()                          — row count + status dict
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
import psycopg2.extras
from pgvector.psycopg2 import register_vector

from backend.config import settings
from backend.services import embeddings as _emb
from backend.services.embeddings import batch_embed, generate_embedding
from backend.services.reranker import (
    format_citation,
    normalize_query_for_rag,
    reciprocal_rank_fusion,
    rerank_passages,
)
from backend.utils.logger import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Embedding dimension for nomic-embed-text
# ---------------------------------------------------------------------------
EMBED_DIM = 768


# ---------------------------------------------------------------------------
# Connection helper
# ---------------------------------------------------------------------------

def _get_sync_conn() -> psycopg2.extensions.connection:
    """
    Open a synchronous psycopg2 connection to the configured database.

    The DSN comes from SYNC_DATABASE_URL on every platform. It used to be
    hardcoded to sis_chatbot on Windows, which meant the RAG store silently
    stayed on one database while the rest of the app followed .env -- document
    answers then came from a different database than the record answers.
    Any '@' in the password must be %-encoded in .env for this to parse.
    """
    raw_url: str = settings.SYNC_DATABASE_URL
    sync_url = raw_url.replace("postgresql+asyncpg://", "postgresql://") \
                      .replace("postgresql+psycopg2://", "postgresql://")
    conn = psycopg2.connect(sync_url)
    # Register pgvector codec so numpy arrays round-trip correctly
    register_vector(conn)
    return conn


# ---------------------------------------------------------------------------
# init_pgvector
# ---------------------------------------------------------------------------

def init_pgvector() -> None:
    """
    Verify that the pgvector extension is enabled and the
    ``knowledge_embeddings`` table exists.

    Called once at application startup (from main.py lifespan).
    Raises if the extension is missing — the operator must run:
        CREATE EXTENSION IF NOT EXISTS vector;
    in the ``sis_chatbot_db`` database first.
    """
    conn = _get_sync_conn()
    try:
        with conn.cursor() as cur:
            # Check extension
            cur.execute(
                "SELECT 1 FROM pg_extension WHERE extname = 'vector';"
            )
            if not cur.fetchone():
                raise RuntimeError(
                    "pgvector extension is not installed in sis_chatbot_db. "
                    "Run: CREATE EXTENSION IF NOT EXISTS vector;"
                )

            # Ensure table exists (idempotent — SQLAlchemy create_all may
            # have already run, but we guard here too)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS knowledge_embeddings (
                    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
                    chunk_id    TEXT        UNIQUE NOT NULL,
                    content     TEXT        NOT NULL,
                    embedding   vector(768) NOT NULL,
                    source      TEXT,
                    category    TEXT,
                    section     TEXT,
                    language    TEXT DEFAULT 'en',
                    page        INTEGER DEFAULT 0,
                    created_at  TIMESTAMPTZ DEFAULT now(),
                    updated_at  TIMESTAMPTZ DEFAULT now()
                );
                """
            )
            conn.commit()
            # Ensure columns and indexes for hybrid retrieval and metadata filtering exist
            cur.execute("ALTER TABLE knowledge_embeddings ADD COLUMN IF NOT EXISTS service_code TEXT;")
            cur.execute("ALTER TABLE knowledge_embeddings ADD COLUMN IF NOT EXISTS document_type TEXT;")
            cur.execute("ALTER TABLE knowledge_embeddings ADD COLUMN IF NOT EXISTS effective_date TEXT;")
            cur.execute("ALTER TABLE knowledge_embeddings ADD COLUMN IF NOT EXISTS version TEXT;")
            cur.execute("ALTER TABLE knowledge_embeddings ADD COLUMN IF NOT EXISTS metadata_json JSONB DEFAULT '{}'::jsonb;")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_ke_service_code ON knowledge_embeddings (service_code);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_ke_document_type ON knowledge_embeddings (document_type);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_ke_tsv_english ON knowledge_embeddings USING gin(to_tsvector('english', content));")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_ke_tsv_simple ON knowledge_embeddings USING gin(to_tsvector('simple', content));")
            conn.commit()
            logger.info("pgvector store: extension verified, table ready")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Write guard
#   The corpus is reference data: built offline, read by every officer,
#   identical for all of them. Nothing in a conversation may change it.
# ---------------------------------------------------------------------------

def _refuse_during_chat(action: str) -> None:
    from backend.services.readonly_guard import ReadOnlyViolation, in_chat_turn
    if in_chat_turn():
        logger.error(f"pgvector_store: BLOCKED attempt to {action} during a chat turn")
        raise ReadOnlyViolation(
            f"The assistant may not {action}. The reference corpus is built "
            f"offline by 'python -m backend.ingest' and is read-only to chat."
        )


# ---------------------------------------------------------------------------
# add_documents
# ---------------------------------------------------------------------------

@dataclass
class IngestResult:
    """What an ingestion run actually did. `complete` is True only if nothing was skipped, failed or left over."""
    total: int = 0
    unchanged: int = 0                       # already stored with identical content + metadata: not re-embedded
    written: int = 0
    skipped_invalid: List[Tuple[str, str]] = field(default_factory=list)   # (chunk_id, reason)
    failed: List[Tuple[str, str]] = field(default_factory=list)            # (chunk_id, reason)
    pending: List[str] = field(default_factory=list)                       # never attempted: the run stopped first
    stopped_reason: Optional[str] = None
    batches: int = 0
    retries: int = 0
    backoff_seconds: float = 0.0

    @property
    def complete(self) -> bool:
        return not (self.skipped_invalid or self.failed or self.pending or self.stopped_reason)

    @property
    def state(self) -> str:
        return "complete" if self.complete else "incomplete"

    def summary(self) -> Dict[str, Any]:
        return {"state": self.state, "total": self.total, "unchanged": self.unchanged, "written": self.written,
                "skipped_invalid": len(self.skipped_invalid), "failed": len(self.failed),
                "pending": len(self.pending), "stopped_reason": self.stopped_reason, "batches": self.batches,
                "retries": self.retries, "backoff_seconds": round(self.backoff_seconds, 1)}


_LANG_NORMALISE = {"english": "en", "tamil": "ta"}


def _row_params(doc: Dict[str, Any], content: str, chunk_id: str) -> Dict[str, Any]:
    meta = doc.get("metadata") or {}
    raw_lang = meta.get("language", "en")
    return {
        "chunk_id": chunk_id, "content": content,
        "source": meta.get("source"), "category": meta.get("category"), "section": meta.get("section"),
        "language": _LANG_NORMALISE.get(raw_lang, raw_lang),
        "page": meta.get("page_number") or meta.get("page") or 0,
        "service_code": meta.get("service_code"),
        "document_type": meta.get("document_type") or meta.get("category"),
        "effective_date": meta.get("effective_date"), "version": meta.get("version"),
    }


_FINGERPRINT_COLS = ("content", "source", "category", "section", "language", "page", "service_code",
                     "document_type", "effective_date", "version")


def _fingerprint(p: Dict[str, Any]) -> tuple:
    return tuple(p.get(c) for c in _FINGERPRINT_COLS)


_UPSERT_SQL = """
    INSERT INTO knowledge_embeddings
        (id, chunk_id, content, embedding,
         source, category, section, language, page, service_code, document_type, effective_date, version, created_at, updated_at)
    VALUES
        (gen_random_uuid(), %(chunk_id)s, %(content)s, %(embedding)s,
         %(source)s,   %(category)s, %(section)s,
         %(language)s, %(page)s, %(service_code)s, %(document_type)s, %(effective_date)s, %(version)s, now(), now())
    ON CONFLICT (chunk_id) DO UPDATE SET
        content   = EXCLUDED.content,
        embedding = EXCLUDED.embedding,
        source    = EXCLUDED.source,
        category  = EXCLUDED.category,
        section   = EXCLUDED.section,
        language  = EXCLUDED.language,
        page      = EXCLUDED.page,
        service_code   = EXCLUDED.service_code,
        document_type  = EXCLUDED.document_type,
        effective_date = EXCLUDED.effective_date,
        version        = EXCLUDED.version,
        updated_at = now()
"""


def add_documents(docs: List[Dict[str, Any]], *, batch_size: Optional[int] = None, force: bool = False,
                  sleep=time.sleep) -> IngestResult:
    """
    Embed and upsert document chunks into ``knowledge_embeddings``, and say what happened.

    Refused outright during a chat turn. The reference corpus is built offline
    by ``python -m backend.ingest``; a conversation reads it and never writes
    it, so a call arriving from a chat turn is a bug, not a feature.

    Accepts the following dict shape per document (``content`` or its alias ``text``)::

        {"id": str, "content": str, "metadata": {"document_name", "source", "category", "section",
                                                 "language", "page_number", ...}}

    Write strategy (P3.6.4):

    * **Idempotent.** ``chunk_id`` is UNIQUE and the write is ``ON CONFLICT DO UPDATE``, so a retry or a second
      run can never duplicate a chunk or its vector. A chunk already stored with identical content + metadata is
      skipped without calling the embedding service (``force=True`` re-embeds everything) -- which is also the
      RESUME mechanism: re-running after a failure processes only what is missing or changed.
    * **Batched.** ``batch_size`` chunks per embedding call, each batch embedded and committed in its own
      transaction, so successful work survives a later failure or a killed process. A vector is never written
      without its text and the column is NOT NULL, so a half-indexed chunk cannot exist.
    * **Bounded recovery.** Transient embedding errors are retried with exponential backoff (see
      ``embeddings.embed_batch``); when the policy is exhausted the run STOPS (it does not keep hammering the
      service) and reports the untouched chunks as ``pending``. Permanent errors (bad input, wrong vector size) are
      not retried: the offending chunk is isolated and reported in ``failed``.
    * **Never silent.** Empty / id-less chunks are returned in ``skipped_invalid``; the return value's
      ``complete`` is True only when nothing was skipped, failed or left pending.
    """
    _refuse_during_chat("add documents to knowledge_embeddings")
    result = IngestResult()
    if not docs:
        logger.warning("add_documents called with empty list")
        return result
    bs = max(1, batch_size or settings.EMBED_BATCH_SIZE)
    before = _emb.stats()

    # ── 1. Validate ──────────────────────────────────────────────────────
    items: List[Tuple[str, Dict[str, Any]]] = []          # (chunk_id, params)
    for n, doc in enumerate(docs):
        content = (doc.get("content") or doc.get("text") or "").strip()
        chunk_id = doc.get("id") or doc.get("chunk_id") or ""
        if not chunk_id:
            result.skipped_invalid.append((f"#{n}", "missing id"))
        elif not content:
            result.skipped_invalid.append((chunk_id, "empty content"))
        else:
            items.append((chunk_id, _row_params(doc, content, chunk_id)))
    result.total = len(items) + len(result.skipped_invalid)
    for cid, why in result.skipped_invalid:
        logger.warning("ingest_chunk_skipped", chunk_id=cid, reason=why)
    if not items:
        return result

    conn = _get_sync_conn()
    try:
        # ── 2. What is already stored identically? (resume / idempotency) ───
        todo: List[Tuple[str, Dict[str, Any]]] = items
        if not force:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT chunk_id, " + ", ".join(_FINGERPRINT_COLS) + " FROM knowledge_embeddings "
                    "WHERE chunk_id = ANY(%s)", ([cid for cid, _ in items],))
                stored = {r[0]: tuple(r[1:]) for r in cur.fetchall()}
            conn.rollback()                                  # end the read-only transaction
            todo = [(cid, p) for cid, p in items if stored.get(cid) != _fingerprint(p)]
            result.unchanged = len(items) - len(todo)

        # ── 3. Embed + commit batch by batch ─────────────────────────────
        for start in range(0, len(todo), bs):
            batch = todo[start:start + bs]
            rest_ids = [cid for cid, _ in todo[start:]]
            try:
                vectors = _emb.embed_batch([p["content"] for _, p in batch], sleep=sleep)
                good = list(zip(batch, vectors))
            except _emb.EmbeddingRetriesExhausted as exc:
                result.stopped_reason = f"embedding service unavailable: {exc}"
                result.pending += rest_ids
                break
            except Exception as exc:
                # embed_batch turns every transient error into EmbeddingRetriesExhausted, so what reaches here is
                # permanent: isolate the offending chunk(s) instead of failing the whole batch.
                good, rejected, stop = _isolate_rejected(batch, sleep)
                result.failed += rejected
                if stop or (len(batch) > 1 and not good):
                    result.stopped_reason = stop or "every chunk of a batch was rejected (systemic input or model error)"
                    seen = {i[0][0] for i in good} | {cid for cid, _ in rejected}
                    result.pending += [cid for cid, _ in batch if cid not in seen]       # not reached, not lost
                    result.pending += [cid for cid, _ in todo[start + len(batch):]]
            try:
                with conn.cursor() as cur:
                    for (cid, p), vec in good:
                        cur.execute(_UPSERT_SQL, {**p, "embedding": vec})
                conn.commit()
                result.written += len(good)
                result.batches += 1
            except Exception as exc:
                conn.rollback()
                logger.error("ingest_batch_write_failed", error=type(exc).__name__)
                result.failed += [(cid, f"database write failed: {type(exc).__name__}") for (cid, _), _v in good]
                result.stopped_reason = f"database write failed: {type(exc).__name__}"
                result.pending += [cid for cid, _ in todo[start + len(batch):]]
                break
            if result.stopped_reason:
                break
    finally:
        conn.close()

    after = _emb.stats()
    result.retries = int(after["retries"] - before["retries"])
    result.backoff_seconds = after["backoff_seconds"] - before["backoff_seconds"]
    logger.info("ingest_finished", **result.summary())
    return result


def _isolate_rejected(batch, sleep):
    """A batch was rejected as a whole for a permanent reason: find the offending chunk(s) by embedding one at a
    time. Returns (good [(item, vector)], rejected [(chunk_id, reason)], stop_reason or None)."""
    good, rejected = [], []
    for item in batch:
        cid, p = item
        try:
            good.append((item, _emb.embed_batch([p["content"]], sleep=sleep)[0]))
        except _emb.EmbeddingRetriesExhausted as exc:
            return good, rejected, f"embedding service unavailable: {exc}"
        except Exception as exc:
            if _emb.is_transient(exc):
                return good, rejected, f"embedding service error: {type(exc).__name__}"
            rejected.append((cid, f"rejected by embedding service: {type(exc).__name__}: {str(exc)[:120]}"))
    return good, rejected, None


# ---------------------------------------------------------------------------
# _lexical_search — keyword fallback when the embedding endpoint is unavailable
# ---------------------------------------------------------------------------

_LANG_ACCEPT = {
    "en": ("en", "english", "bilingual", "tanglish"),
    "ta": ("ta", "tamil", "bilingual", "tanglish"),
}
_LANG_MAP = {"english": "en", "tamil": "ta"}


def _lexical_search(
    query: str,
    n_results: int,
    where_filter: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Postgres full-text ranking over ``knowledge_embeddings.content``.

    Used only when ``generate_embedding`` fails (Ollama's embed endpoint down).
    It keeps the RAG fallback answering field / concept questions from the
    corpus instead of handing the LLM nothing. A row is returned only if it
    actually matches the tsquery, so an off-domain query still yields ``[]`` --
    the "no evidence, no speculation" rule holds without the vector floor.

    ``distance`` is synthesised as ``1 - ts_rank`` purely so the dict shape and
    the "lower = better" ordering match the vector path; it is not a cosine
    distance and callers must not compare it against ``RAG_MAX_DISTANCE``.
    """
    params: Dict[str, Any] = {"q": query.strip(), "n": n_results}
    where_clauses = ["(tsv_en @@ websearch_to_tsquery('english', %(q)s) OR tsv_simp @@ plainto_tsquery('simple', %(q)s))"]

    if where_filter:
        for col, val in where_filter.items():
            if col == "language":
                normalised = _LANG_MAP.get(str(val), str(val))
                accept = _LANG_ACCEPT.get(normalised, (normalised,))
                keys = []
                for j, a in enumerate(accept):
                    pk = f"flang_{j}"
                    params[pk] = a
                    keys.append(f"%({pk})s")
                where_clauses.append(f"language IN ({', '.join(keys)})")
            elif col in ("category", "source", "section", "service_code", "document_type"):
                params[f"f_{col}"] = str(val)
                where_clauses.append(f"{col} = %(f_{col})s")

    sql = f"""
        WITH scored AS (
            SELECT content, source, category, section, language, page,
                   coalesce(service_code, '') as service_code,
                   coalesce(document_type, '') as document_type,
                   coalesce(effective_date, '') as effective_date,
                   coalesce(version, '') as version,
                   to_tsvector('english', content) AS tsv_en,
                   to_tsvector('simple', content) AS tsv_simp
            FROM knowledge_embeddings
        )
        SELECT content, source, category, section, language, page,
               service_code, document_type, effective_date, version,
               GREATEST(
                   ts_rank(tsv_en, websearch_to_tsquery('english', %(q)s)),
                   ts_rank(tsv_simp, plainto_tsquery('simple', %(q)s))
               ) AS rank
        FROM scored
        WHERE {' AND '.join(where_clauses)}
        ORDER BY rank DESC
        LIMIT %(n)s;
    """

    conn = _get_sync_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    except Exception as exc:
        logger.error(f"_lexical_search query error: {exc}")
        return []
    finally:
        conn.close()

    results = [
        {
            "content": r["content"],
            "metadata": {
                "document_name": r["source"] or "Unknown",
                "source":        r["source"],
                "category":      r["category"],
                "section":       r["section"],
                "language":      r["language"],
                "page_number":   r["page"],
                "service_code":  r.get("service_code") or None,
                "document_type": r.get("document_type") or None,
                "effective_date": r.get("effective_date") or None,
                "version":       r.get("version") or None,
            },
            "distance": max(0.0, 1.0 - float(r["rank"])),
            "retrieval": "lexical",
        }
        for r in rows
    ]
    logger.info(
        f"_lexical_search (embedding fallback) returned {len(results)} results "
        f"for query '{query[:60]}'"
    )
    return results


# ---------------------------------------------------------------------------
# similarity_search
# ---------------------------------------------------------------------------

def similarity_search(
    query: str,
    n_results: int = 5,
    where_filter: Optional[Dict[str, Any]] = None,
    max_distance: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Timed entry point (request telemetry `retrieval_duration_ms`); see `_similarity_search_impl`."""
    import time as _time
    from backend.services.observability import record_retrieval
    started = _time.perf_counter()
    try:
        return _similarity_search_impl(query, n_results, where_filter, max_distance)
    finally:
        record_retrieval((_time.perf_counter() - started) * 1000)


def _similarity_search_impl(
    query: str,
    n_results: int = 5,
    where_filter: Optional[Dict[str, Any]] = None,
    max_distance: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Returns a list of dicts:

    .. code-block:: python

        [
            {
                "content":  str,
                "metadata": {
                    "document_name": str,
                    "category":      str,
                    "source":        str,
                    "language":      str,
                    "page_number":   int,
                },
                "distance": float,   # cosine distance (lower = more similar)
            },
            …
        ]

    ``where_filter`` format:
        ``{"language": "english"}``   →  ``WHERE language = 'en'``
        ``{"language": "tamil"}``     →  ``WHERE language = 'ta'``
        ``{"category": "workflow"}``  →  ``WHERE category = 'workflow'``

    Tanglish / no-filter searches omit the WHERE clause entirely.

    ``max_distance`` caps how far a hit may be (cosine distance, lower = more
    similar) and still be returned. ``None`` uses ``settings.RAG_MAX_DISTANCE``.
    A query that matches nothing in the corpus then yields ``[]`` instead of
    the N least-irrelevant chunks — the caller must not present those as
    grounding.
    """
    if not query or not query.strip():
        logger.warning("similarity_search called with empty query")
        return []

    if max_distance is None:
        max_distance = getattr(settings, "RAG_MAX_DISTANCE", 2.0)

    # ── 1. Embed the query ───────────────────────────────────────────────
    try:
        query_vec = generate_embedding(query.strip())
    except Exception as exc:
        # Ollama's embed endpoint is down. Rather than lose every RAG answer,
        # fall back to Postgres full-text ranking over the same table so
        # concept / field questions still get grounded.
        logger.warning(f"Failed to embed query ({exc}); falling back to lexical search")
        return _lexical_search(query, n_results, where_filter)

    # ── 2. Language normalisation (full words → ISO codes) ──────
    _lang_map = {"english": "en", "tamil": "ta"}

    params: Dict[str, Any] = {"vec": str(query_vec), "n": n_results}
    where_clauses: List[str] = []

    # A document tagged 'bilingual' (Tamil + English in one file) must satisfy
    # both an English and a Tamil filter, so language matching is set-based.
    _lang_accept = {
        "en": ("en", "english", "bilingual", "tanglish"),
        "ta": ("ta", "tamil", "bilingual", "tanglish"),
    }

    if where_filter:
        for col, val in where_filter.items():
            if col == "language":
                normalised = _lang_map.get(str(val), str(val))
                accept = _lang_accept.get(normalised, (normalised,))
                keys = []
                for j, a in enumerate(accept):
                    pk = f"filter_language_{j}"
                    params[pk] = a
                    keys.append(f"%({pk})s")
                where_clauses.append(f"language IN ({', '.join(keys)})")
            elif col in ("category", "source", "section", "service_code", "document_type"):
                param_key = f"filter_{col}"
                where_clauses.append(f"{col} = %({param_key})s")
                params[param_key] = str(val)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    sql = f"""
        SELECT
            content,
            source,
            category,
            section,
            language,
            page,
            coalesce(service_code, '') as service_code,
            coalesce(document_type, '') as document_type,
            coalesce(effective_date, '') as effective_date,
            coalesce(version, '') as version,
            embedding <=> %(vec)s::vector  AS distance
        FROM knowledge_embeddings
        {where_sql}
        ORDER BY embedding <=> %(vec)s::vector
        LIMIT %(n)s;
    """

    # ── 4. Execute ───────────────────────────────────────────────────────
    conn = _get_sync_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    except Exception as exc:
        logger.error(f"similarity_search query error: {exc}")
        return []
    finally:
        conn.close()

    # ── 5. Format results, dropping anything past the relevance floor ──────────
    results: List[Dict[str, Any]] = []
    dropped = 0
    for row in rows:
        dist = float(row["distance"])
        if dist > max_distance:
            dropped += 1
            continue
        results.append(
            {
                "content": row["content"],
                "metadata": {
                    "document_name": row["source"] or "Unknown",
                    "source":        row["source"],
                    "category":      row["category"],
                    "section":       row["section"],
                    "language":      row["language"],
                    "page_number":   row["page"],
                    "service_code":  row.get("service_code") or None,
                    "document_type": row.get("document_type") or None,
                    "effective_date": row.get("effective_date") or None,
                    "version":       row.get("version") or None,
                },
                "distance": dist,
                "retrieval": "vector",
            }
        )

    if not results and rows:
        logger.info(
            f"similarity_search: all {len(rows)} candidates past the relevance "
            f"floor ({max_distance}); nearest was {float(rows[0]['distance']):.3f} "
            f"for query '{query[:60]}'"
        )
    else:
        logger.info(
            f"similarity_search returned {len(results)} results "
            f"({dropped} past floor {max_distance}, filter={where_filter})"
        )
    return results


# ---------------------------------------------------------------------------
# delete_collection
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# hybrid_search — Dense Vector + Sparse Full-Text + RRF + Reranker
# ---------------------------------------------------------------------------

def hybrid_search(
    query: str,
    n_results: int = 5,
    where_filter: Optional[Dict[str, Any]] = None,
    language: str = "en",
    candidate_limit: Optional[int] = None,
    min_score: Optional[float] = None,
    vector_weight: Optional[float] = None,
    lexical_weight: Optional[float] = None,
    rrf_k: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Advanced Hybrid Search combining vector similarity search and PostgreSQL full-text search.

    Pipeline:
      1. Query normalization & domain terminology preservation.
      2. Candidate retrieval:
         - Vector ANN search: fetches top `candidate_limit` dense hits.
         - Lexical full-text search: fetches top `candidate_limit` keyword hits.
      3. Reciprocal Rank Fusion (RRF):
         - Merges dense and sparse rankings using configurable smoothing parameter k and weights.
      4. Feature-based Reranking:
         - Exact service code matches (0154 / 0153).
         - Domain keyword coverage (patta, chitta, adangal, FMB, TSLR, field visit).
         - Section and document title matches.
         - Authoritative manual preference.
         - Deduplication of overlapping chunk boundaries.
         - Minimum relevance score thresholding to prevent hallucination.
      5. Standardized source citations.

    Returns:
      List of top deduplicated and reranked document passages with structured metadata,
      relevance_score, and formatted citation.
    """
    if not query or not query.strip():
        logger.warning("hybrid_search called with empty query")
        return []

    c_limit = candidate_limit or getattr(settings, "RAG_CANDIDATE_LIMIT", 15)
    v_weight = vector_weight if vector_weight is not None else getattr(settings, "RAG_VECTOR_WEIGHT", 1.0)
    l_weight = lexical_weight if lexical_weight is not None else getattr(settings, "RAG_LEXICAL_WEIGHT", 1.0)
    k_val = rrf_k or getattr(settings, "RAG_RRF_K", 60)
    threshold = min_score if min_score is not None else getattr(settings, "RAG_MIN_RELEVANCE_SCORE", 0.02)

    # 1. Query normalization & terminology preservation
    norm = normalize_query_for_rag(query, language=language)
    query_str = norm.get("normalized_query") or query.strip()

    # Expand where_filter if service code extracted and not explicitly filtered
    effective_filter = dict(where_filter) if where_filter else {}

    # 2. Vector ANN Candidate Retrieval
    vector_candidates: List[Dict[str, Any]] = []
    try:
        # We allow a larger distance limit (1.0 or 2.0) here to retrieve wide pool for RRF
        vector_candidates = similarity_search(
            query=query_str,
            n_results=c_limit,
            where_filter=effective_filter or None,
            max_distance=1.0,
        )
    except Exception as exc:
        logger.warning(f"hybrid_search: vector candidate retrieval error: {exc}")

    # 3. Lexical / Full-Text Candidate Retrieval
    lexical_candidates: List[Dict[str, Any]] = []
    try:
        lexical_candidates = _lexical_search(
            query=query_str,
            n_results=c_limit,
            where_filter=effective_filter or None,
        )
    except Exception as exc:
        logger.warning(f"hybrid_search: lexical candidate retrieval error: {exc}")

    if not vector_candidates and not lexical_candidates:
        logger.info(f"hybrid_search: 0 candidates from both retrievers for '{query[:60]}'")
        return []

    # 4. Reciprocal Rank Fusion (RRF)
    ranking_lists: List[List[Dict[str, Any]]] = []
    weights: List[float] = []
    if vector_candidates:
        ranking_lists.append(vector_candidates)
        weights.append(v_weight)
    if lexical_candidates:
        ranking_lists.append(lexical_candidates)
        weights.append(l_weight)

    fused = reciprocal_rank_fusion(
        ranking_lists=ranking_lists,
        k=k_val,
        weights=weights,
    )

    # 5. Reranking, Keyword Boosting, Deduplication & Relevance Thresholding
    reranked = rerank_passages(
        query=query,
        candidates=fused,
        language=language,
        top_k=n_results,
        min_score=threshold,
    )

    logger.info(
        f"hybrid_search returned {len(reranked)} top passages "
        f"({len(vector_candidates)} vec, {len(lexical_candidates)} lex candidates, "
        f"top score: {reranked[0]['relevance_score'] if reranked else 0.0:.4f})"
    )
    return reranked


# ---------------------------------------------------------------------------
# delete_collection
# ---------------------------------------------------------------------------

def delete_collection() -> None:
    """
    Remove all rows from ``knowledge_embeddings``.
    Use with caution — data is not recoverable.

    Refused outright during a chat turn; see ``add_documents``. Nothing in the
    application calls this -- it exists for a deliberate operator rebuild -- and
    the guard is here so that stays true however the module is imported.
    """
    _refuse_during_chat("truncate knowledge_embeddings")
    conn = _get_sync_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE knowledge_embeddings;")
        conn.commit()
        logger.warning("knowledge_embeddings table truncated (all vectors deleted)")
    except Exception as exc:
        conn.rollback()
        logger.error(f"delete_collection error: {exc}")
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# get_collection_stats
# ---------------------------------------------------------------------------

def get_collection_stats() -> Dict[str, Any]:
    """
    Return document count and status.

    .. code-block:: python

        {
            "collection_name":  "knowledge_embeddings",
            "document_count":   1234,
            "status":           "initialized",   # or "empty" / "error"
        }
    """
    conn = _get_sync_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM knowledge_embeddings;")
            count: int = cur.fetchone()[0]
        return {
            "collection_name": "knowledge_embeddings",
            "document_count":  count,
            "status":          "initialized" if count > 0 else "empty",
        }
    except Exception as exc:
        logger.error(f"get_collection_stats error: {exc}")
        return {
            "collection_name": "knowledge_embeddings",
            "document_count":  0,
            "status":          "error",
            "error":           str(exc),
        }
    finally:
        conn.close()
