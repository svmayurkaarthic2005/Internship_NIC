"""
Deterministic conversation reference context for implicit follow-ups.

The problem
-----------
An officer rarely repeats themselves. After "show my pending ISD applications"
they ask "which one is oldest?"; after "give details for 2026/0154/28/001280"
they ask "what is the applicant name?". Neither follow-up contains a pronoun,
an application number, or a scope -- and both are meaningless without the turn
before them.

Until now every one of those was resolved by scraping the *rendered* previous
answer: regexes over the HTML table for application numbers, prose matching for
survey numbers, and string concatenation of the previous user message to carry
a filter forward. That works for the shapes somebody thought to code, and fails
silently otherwise -- "show the field visit for X" followed by "when was it
scheduled?" answered with X's *submission* date, because the word "field visit"
was in the previous turn and the field map sends every "when" to
`submission_date`.

The fix
-------
Record what each deterministic answer was *about*, as data, at the moment it is
produced; then resolve the next turn against that record instead of against
prose. `ChatMessage.structured_data` already existed for this and was never
written to.

Everything in this module is pure: it decides *what* the follow-up refers to.
It never reads the database, and resolving a reference is never a grant --
`chatbot.py` re-fetches through the ordinary officer-scoped query functions, so
a number carried forward is re-checked against the officer's jurisdiction
before a single field of it is shown.

The rule that keeps it honest: **never infer a reference when more than one
referent fits.** A guessed referent produces a confident answer about the wrong
record, which is worse than a question. `Resolution.ambiguous` carries a short
bilingual clarification instead.
"""

from __future__ import annotations

import re
import time
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from functools import lru_cache

from backend.utils.fuzzy import (
    damerau_levenshtein_distance,
    is_token_typo_match,
)

# ─────────────────────────────────────────────────────────────────────────────
# The context record
# ─────────────────────────────────────────────────────────────────────────────
ENTITY_APPLICATION = "application"
ENTITY_APPLICATION_LIST = "application_list"
ENTITY_FIELD_VISIT = "field_visit"
ENTITY_SURVEY = "survey"
# "what is ISD?" -> "explain more" / "explain briefly" -- a chain of definition
# follow-ups about the same service code. Carries the code in `filters`
# ("service_code") rather than a new field, the same way every other scalar
# scope (status, type, ward...) is already carried.
ENTITY_SERVICE_CODE = "service_code"
FOLLOWUP_COMPARISON = "comparison"

# Version tag on the stored JSON. A context written by an older build that no
# longer parses is ignored rather than half-read -- a stale reference is the
# one thing this module exists to prevent.
# Phase 5: bumped to 2. from_json supports both 1 and 2 for backward compatibility.
CONTEXT_VERSION = 2

_APP_NUMBER_PATTERN_RE = re.compile(
    r"\d{4}/\d{3,4}/\d{1,3}/\d+|\bAPP-\d+-\d+\b", re.IGNORECASE
)

_COMPARISON_TRIGGER_RE = re.compile(
    r"\b(?:compare|comparison|versus|vs\.?|oppidu|differ(?:ence)?)\b"
    r"|ஒப்பிடு|வித்தியாசம்|rendaiyum|இரண்டையும்",
    re.IGNORECASE,
)


@dataclass
class FollowupContext:
    """What the previous deterministic answer was about.

    Stored as JSON on the assistant `ChatMessage`, read back on the next turn.
    Only ever built from values a database query returned -- never from the
    text of an answer, and never from anything the LLM wrote.
    """

    entity: str
    application_numbers: List[str] = field(default_factory=list)
    survey_numbers: List[str] = field(default_factory=list)
    filters: Dict[str, Any] = field(default_factory=dict)
    query_type: Optional[str] = None
    intent: Optional[str] = None
    version: int = CONTEXT_VERSION

    # Phase 5: Structured conversational memory
    current_application: Optional[str] = None
    active_applications: List[str] = field(default_factory=list)
    current_survey: Optional[str] = None
    current_field_visit: Optional[Dict[str, Any]] = None
    current_service_code: Optional[str] = None
    current_document_context: Optional[Dict[str, Any]] = None
    active_filters: Dict[str, Any] = field(default_factory=dict)
    previous_operations: List[Dict[str, Any]] = field(default_factory=list)
    previous_result: Optional[Dict[str, Any]] = None
    created_at: float = field(default_factory=time.time)
    ttl_seconds: int = 1800
    officer_id: Optional[str] = None
    session_id: Optional[str] = None

    def __post_init__(self):
        # Synchronization between current/active and legacy fields
        if not self.active_applications and self.application_numbers:
            self.active_applications = list(self.application_numbers)
        elif self.active_applications and not self.application_numbers:
            self.application_numbers = list(self.active_applications)

        if not self.current_application and len(self.application_numbers) == 1 and self.entity in (ENTITY_APPLICATION, ENTITY_FIELD_VISIT):
            self.current_application = self.application_numbers[0]
        elif self.current_application and not self.application_numbers and self.entity == ENTITY_APPLICATION:
            self.application_numbers = [self.current_application]

        if not self.current_survey and self.survey_numbers:
            self.current_survey = self.survey_numbers[0]
        elif self.current_survey and not self.survey_numbers:
            self.survey_numbers = [self.current_survey]

        if not self.active_filters and self.filters:
            self.active_filters = dict(self.filters)
        elif self.active_filters and not self.filters:
            self.filters = dict(self.active_filters)

        if not self.current_service_code and self.filters:
            self.current_service_code = self.filters.get("service_code")

    def is_expired(self, now: Optional[float] = None) -> bool:
        """Check if this context has exceeded its TTL (default 1800s / 30m)."""
        if self.ttl_seconds <= 0:
            return False
        ts = time.time() if now is None else now
        return (ts - self.created_at) > self.ttl_seconds

    def validate_officer(self, officer_id: Optional[str]) -> bool:
        """Validate that the context belongs to the requesting officer.
        
        Zero-grant rule: if officer_id is provided and does not match, return False.
        """
        if not self.officer_id or not officer_id:
            return True
        return str(self.officer_id).strip() == str(officer_id).strip()

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, raw: Any, officer_id: Optional[str] = None) -> Optional["FollowupContext"]:
        if not isinstance(raw, dict):
            return None
        ver = raw.get("version")
        # Accept version 1 and version 2
        if ver not in (1, 2):
            return None
        entity = raw.get("entity")
        if entity not in (ENTITY_APPLICATION, ENTITY_APPLICATION_LIST,
                          ENTITY_FIELD_VISIT, ENTITY_SURVEY, ENTITY_SERVICE_CODE):
            return None
        try:
            app_nums = [str(n) for n in (raw.get("application_numbers") or [])]
            act_apps = [str(n) for n in (raw.get("active_applications") or [])] or list(app_nums)
            surv_nums = [str(n) for n in (raw.get("survey_numbers") or [])]
            filts = dict(raw.get("filters") or {})
            act_filts = dict(raw.get("active_filters") or {}) or dict(filts)
            cur_app = raw.get("current_application")
            if not cur_app and len(app_nums) == 1 and entity in (ENTITY_APPLICATION, ENTITY_FIELD_VISIT):
                cur_app = app_nums[0]

            ctx = cls(
                entity=entity,
                application_numbers=app_nums,
                survey_numbers=surv_nums,
                filters=filts,
                query_type=raw.get("query_type"),
                intent=raw.get("intent"),
                version=ver,
                current_application=cur_app,
                active_applications=act_apps,
                current_survey=raw.get("current_survey") or (surv_nums[0] if surv_nums else None),
                current_field_visit=raw.get("current_field_visit"),
                current_service_code=raw.get("current_service_code") or filts.get("service_code"),
                current_document_context=raw.get("current_document_context"),
                active_filters=act_filts,
                previous_operations=list(raw.get("previous_operations") or []),
                previous_result=raw.get("previous_result"),
                created_at=float(raw.get("created_at", time.time())),
                ttl_seconds=int(raw.get("ttl_seconds", 1800)),
                officer_id=raw.get("officer_id"),
                session_id=raw.get("session_id"),
            )
            if ctx.is_expired():
                return None
            if officer_id and not ctx.validate_officer(officer_id):
                return None
            return ctx
        except Exception:  # pragma: no cover - a malformed record is simply unusable
            return None

    @property
    def single_application(self) -> Optional[str]:
        if self.current_application:
            return self.current_application
        if self.entity in (ENTITY_APPLICATION, ENTITY_FIELD_VISIT) and \
                len(self.application_numbers) == 1:
            return self.application_numbers[0]
        return None


class FollowupContextStore:
    """Thread-safe in-memory store for active conversational contexts.

    Indexed by (session_id, officer_id) to ensure cross-officer isolation.
    Enforces TTL expiration.
    """
    _instance: Optional["FollowupContextStore"] = None
    _lock = threading.Lock()

    def __init__(self):
        self._store: Dict[str, FollowupContext] = {}
        self._mutex = threading.Lock()

    @classmethod
    def get_instance(cls) -> "FollowupContextStore":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @staticmethod
    def _make_key(session_id: str, officer_id: Optional[str] = None) -> str:
        s_id = str(session_id or "").strip()
        o_id = str(officer_id or "").strip()
        return f"{s_id}:{o_id}"

    def get(self, session_id: str, officer_id: Optional[str] = None) -> Optional[FollowupContext]:
        if not session_id:
            return None
        key = self._make_key(session_id, officer_id)
        with self._mutex:
            ctx = self._store.get(key)
            if ctx is None and officer_id:
                ctx = self._store.get(self._make_key(session_id, None))
            if ctx is not None:
                if ctx.is_expired():
                    self._store.pop(key, None)
                    return None
                if officer_id and not ctx.validate_officer(officer_id):
                    return None
                return ctx
        return None

    def put(self, session_id: str, context: FollowupContext, officer_id: Optional[str] = None) -> None:
        if not session_id or not context:
            return
        effective_officer = officer_id or context.officer_id
        if effective_officer:
            context.officer_id = str(effective_officer)
        context.session_id = str(session_id)
        key = self._make_key(session_id, effective_officer)
        with self._mutex:
            self._store[key] = context

    def clear(self, session_id: str, officer_id: Optional[str] = None) -> None:
        with self._mutex:
            if officer_id:
                key = self._make_key(session_id, officer_id)
                self._store.pop(key, None)
            else:
                prefix = f"{session_id}:"
                keys_to_del = [k for k in self._store if k.startswith(prefix)]
                for k in keys_to_del:
                    self._store.pop(k, None)

    def purge_expired(self) -> int:
        now = time.time()
        purged = 0
        with self._mutex:
            expired_keys = [k for k, ctx in self._store.items() if ctx.is_expired(now)]
            for k in expired_keys:
                self._store.pop(k, None)
                purged += 1
        return purged


# How many application numbers are worth carrying. A listing of 34 is still a
# usable scope for "how many of them are approved"; beyond this the follow-up
# is re-answered by re-running the question instead, and the row cap keeps the
# JSONB record small.
MAX_CARRIED = 200


def build_context(intent: Optional[str],
                  structured_data: Optional[Dict[str, Any]],
                  fallback_app_number: Optional[str] = None,
                  previous_context: Optional[FollowupContext] = None,
                  officer_id: Optional[str] = None,
                  session_id: Optional[str] = None) -> Optional[FollowupContext]:
    """Derive the context from a deterministic answer's structured data (see `_build_context`),
    carrying the earlier comparison pair along as `filters["prior_pair"]` (P3.3 / P3.4)."""
    return _carry_prior_pair(
        _build_context(intent, structured_data, fallback_app_number, previous_context, officer_id, session_id),
        previous_context)


def _is_app_pair(nums) -> bool:
    return (isinstance(nums, list) and len(nums) == 2 and len(set(nums)) == 2
            and all(_APP_NUMBER_PATTERN_RE.fullmatch(str(n) or "") for n in nums))


def _carry_prior_pair(ctx: Optional[FollowupContext], prev: Optional[FollowupContext]) -> Optional[FollowupContext]:
    """`prior_pair` is the last comparison pair the officer established, kept beside the active set.

    * Leaving a two-application pair for anything else (a new application, a new comparison, a listing)
      records that pair as `prior_pair`.
    * A comparison DERIVED from the prior pair ("compare C with the first one from our earlier
      comparison" -> C/A shares A) does not replace it: "our earlier comparison" still means A/B.
    * Otherwise the previous `prior_pair` carries forward, and it is dropped once it is active again.
    Pair membership is never re-activated silently: only an explicit reference reads `prior_pair`."""
    if ctx is None or prev is None:
        return ctx
    prev_active = list(prev.active_applications or [])
    prev_prior = list((prev.filters or {}).get("prior_pair") or [])
    new_active = list(ctx.active_applications or [])
    prior = prev_prior if _is_app_pair(prev_prior) else []
    if _is_app_pair(prev_active) and set(prev_active) != set(new_active):
        derived = bool(prior) and set(prev_active) != set(prior) and bool(set(prev_active) & set(prior))
        if not derived:
            prior = prev_active
    if not prior or set(prior) == set(new_active):
        return ctx
    ctx.filters = {**(ctx.filters or {}), "prior_pair": prior}
    ctx.active_filters = {**(ctx.active_filters or {}), "prior_pair": prior}
    return ctx


def _build_context(intent: Optional[str],
                   structured_data: Optional[Dict[str, Any]],
                   fallback_app_number: Optional[str] = None,
                   previous_context: Optional[FollowupContext] = None,
                   officer_id: Optional[str] = None,
                   session_id: Optional[str] = None) -> Optional[FollowupContext]:
    """Derive the context from a deterministic answer's structured data.

    Returns None when the answer had no referent worth carrying -- a greeting,
    a document/RAG answer, an access denial. Refusals deliberately carry
    nothing: "that application is outside your jurisdiction" must not leave the
    number behind for the next turn to pick up.
    """
    sd = structured_data or {}
    if not isinstance(sd, dict):
        return None

    # An answer that found nothing, or refused, leaves no referent.
    if sd.get("found") is False or sd.get("accessible") is False:
        return None

    eff_officer = officer_id or (previous_context.officer_id if previous_context else None)
    eff_session = session_id or (previous_context.session_id if previous_context else None)
    prev_ops = list(previous_context.previous_operations if previous_context else [])
    if intent:
        prev_ops.append({"intent": intent, "timestamp": time.time()})
    prev_result = sd.get("result") or sd
    carried_active_apps = list(previous_context.active_applications) if previous_context and previous_context.active_applications else []

    filters = {k: sd[k] for k in (
        # `submission_channels` is the list a multi-channel listing was scoped
        # to ("CSC and Sub-Registrar"); `submission_channel` stays the scalar a
        # single-channel one recorded, so every existing reader is unchanged.
        "status", "type", "application_type", "submission_channel",
        "submission_channels",
        "submission_year", "submission_month", "ward_number", "block_number",
        "start_date", "end_date", "month_label", "sort_by", "sort_dir",
        "transfer_party",
        # "applicant details" then a bare "both" -- the second turn names no
        # field of its own, so without this the answer reverted to the
        # application card (type/status/stage) instead of staying on the
        # applicants (name/mobile/address) the officer had just pivoted to.
        "detail_focus",
        # what a negated listing left out ("not pending" ... "not rejected either")
        "excluded", "excluded_base",
        # the columns a field-visit table has been given / stripped of, so the next request builds on them
        "fv_columns",
        # the scope a register-wide listing CHAIN started from, so "restore
        # the original filter" has something stable to go back to -- see
        # `chatbot._register_listing`'s own comment on where this is set.
        "base_query_filters",
    ) if sd.get(k) not in (None, "", [])}

    if intent in ("clarification_required", "outside_jurisdiction") or sd.get("found") is False:
        return FollowupContext(
            entity=ENTITY_APPLICATION_LIST,
            application_numbers=[],
            active_applications=[],
            filters=filters,
            query_type=sd.get("query_type"),
            intent=intent,
            officer_id=eff_officer,
            session_id=eff_session,
            previous_operations=prev_ops,
            previous_result=prev_result,
        )

    # "what is ISD?" -> "explain briefly" -> "explain in detail" -- a chain of
    # definition follow-ups. service_code_lookup names no application/survey,
    # so without this a second "explain" in a row found no context of its own
    # here and fell back to whatever application the officer had looked at
    # earlier in the session -- answering a request to re-explain a service
    # code with an unrelated application's detail card.
    #
    # Gated on the "applications" KEY being absent, not just falsy: a register
    # listing scoped to one service code (all_service_code_applications) always
    # carries that key, even as [] when nothing matched (e.g. "code 0172
    # applications" -- the code exists but nothing in this officer's
    # jurisdiction uses it yet). Checking truthiness alone could not tell that
    # apart from a bare "what is 0172?" definition lookup, which never sets the
    # key at all -- so a zero-row listing's own follow-up ("how many of them
    # are approved?") fell all the way through to the officer's whole
    # jurisdiction total instead of correctly answering "0 of 0".
    if (sd.get("service_code_filter") or sd.get("service_codes")) and "applications" not in sd:
        sc_list = [str(c) for c in sd.get("service_codes", [])] if sd.get("service_codes") else [str(sd["service_code_filter"])]
        return FollowupContext(
            entity=ENTITY_SERVICE_CODE,
            application_numbers=sc_list,
            active_applications=sc_list,
            current_service_code=sc_list[0],
            filters={**filters, "service_code": sc_list[0], "service_codes": sc_list},
            query_type=sd.get("query_type"),
            intent=intent,
            officer_id=eff_officer,
            session_id=eff_session,
            previous_operations=prev_ops,
            previous_result=prev_result,
        )

    # "show me details for <A> and <B>" answers with several NAMED
    # applications in one turn (`multi_applications` -- chatbot.py's own name
    # for this shape, distinct from `applications`, a filtered listing). A
    # follow-up naming none of them ("which one is older?", "what is the fee
    # for the second one?") found no context at all here and fell to
    # `general_query`, where the LLM answered from the rendered text instead
    # of a deterministic comparison/lookup -- exactly the failure this module
    # exists to prevent, even on the turns the LLM happens to get right.
    multi = sd.get("multi_applications")
    if isinstance(multi, list) and multi:
        numbers = []
        for d in multi[:MAX_CARRIED]:
            if isinstance(d, dict) and d.get("found", True):
                n = d.get("application_number")
                if n and str(n).upper() not in numbers:
                    numbers.append(str(n).upper())
        if numbers:
            return FollowupContext(
                entity=ENTITY_APPLICATION_LIST,
                application_numbers=numbers,
                active_applications=numbers,
                filters=filters,
                query_type=sd.get("query_type") or "Named Applications",
                intent=intent,
                officer_id=eff_officer,
                session_id=eff_session,
                previous_operations=prev_ops,
                previous_result=prev_result,
            )

    # fv_unassigned_awaiting stores its list under a different key ("which
    # applications are unscheduled?" -> unassigned_applications, not
    # applications) -- unrecognised here, so no context was ever saved for it
    # and a follow-up ("which application number is that?") fell through to
    # whatever listing came before it in the conversation instead.
    #
    # `or` between the two reads is wrong here: an explicit EMPTY list
    # (`{"applications": []}`, the deliberate barrier a few lines down) is
    # falsy, so `[] or sd.get("unassigned_applications")` silently fell
    # through to whichever key held something -- or to None, erasing the
    # barrier and letting the walk-back reach straight past it again.
    if sd.get("service_code_filter"):
        filters = {**filters, "service_code": sd["service_code_filter"]}  # a listing under one code keeps it
    elif sd.get("service_code_excluded"):
        # "show applications that are not service code 0158" -> a follow-up
        # continuation ("exclude rejected too") must stay excluding 0158, not
        # silently drop back to every code (the same chain-boundary rule the
        # INCLUDE case just above already gets).
        filters = {**filters, "service_code_excluded": sd["service_code_excluded"]}
    rows = sd["applications"] if isinstance(sd.get("applications"), list) \
        else sd.get("unassigned_applications")
    if isinstance(rows, list) and rows:
        numbers: List[str] = []
        for r in rows[:MAX_CARRIED]:
            if isinstance(r, dict):
                n = r.get("application_number")
                if n and str(n).upper() not in numbers:
                    numbers.append(str(n).upper())
        if numbers:
            return FollowupContext(
                entity=ENTITY_APPLICATION_LIST,
                application_numbers=numbers,
                active_applications=numbers,
                filters=filters,
                query_type=sd.get("query_type"),
                intent=intent,
                officer_id=eff_officer,
                session_id=eff_session,
                previous_operations=prev_ops,
                previous_result=prev_result,
            )

    # A listing that matched nothing still says what the officer just asked
    # about, and it must be recorded -- as an EMPTY list. Without this record
    # the loader walks back past this turn to the last answer that had rows,
    # and the next follow-up is answered over a set the officer has already
    # moved on from: "how many NISD applications do I have?" -> "none", then
    # "how many are approved?" -> "None of those 1 application(s)", counted
    # over the ISD list from two turns earlier. An empty record is a barrier:
    # `resolve()` stands aside on it, which sends the follow-up down the
    # ordinary re-scoping path and gets it answered from a fresh query.
    if isinstance(rows, list) and not rows:
        return FollowupContext(
            entity=ENTITY_APPLICATION_LIST,
            application_numbers=[],
            active_applications=[],
            filters=filters,
            query_type=sd.get("query_type"),
            intent=intent,
            officer_id=eff_officer,
            session_id=eff_session,
            previous_operations=prev_ops,
            previous_result=prev_result,
        )

    # The field-visit PRIORITIZATION queue ("which application should I visit
    # next?") carries its rows under "overdue" / "awaiting" / "scheduled",
    # not the flat "field_visits" list the plain visit-table intents use.
    # Recorded the same way -- a list, so "the second overdue visit", "show
    # the next one" and a bare field follow-up resolve against the rows the
    # officer was just shown -- but overdue numbers are stored FIRST, in
    # their displayed order, so an ordinal naming "overdue" lands on the
    # right section via the existing ordinal_pick() machinery with no
    # further change there; `fv_overdue_count` records where the awaiting
    # section starts, for any caller that needs to offset into it.
    if intent == "fv_visit_plan":
        _fv_overdue = [str(e.get("application_number")).upper() for e in (sd.get("overdue") or [])
                       if e.get("application_number")]
        _fv_awaiting = [str(e.get("application_number")).upper() for e in (sd.get("awaiting") or [])
                        if e.get("application_number")]
        _fv_scheduled = [str(e.get("application_number")).upper() for e in (sd.get("scheduled") or [])
                         if e.get("application_number")]
        _fv_numbers = list(dict.fromkeys(_fv_overdue + _fv_awaiting + _fv_scheduled))[:MAX_CARRIED]
        if _fv_numbers:
            return FollowupContext(
                entity=ENTITY_APPLICATION_LIST,
                application_numbers=_fv_numbers,
                filters={**filters, "about_visit": True, "fv_overdue_count": len(_fv_overdue),
                         "fv_awaiting_count": len(_fv_awaiting)},
                query_type=sd.get("query_type") or "Field Visit Plan",
                intent=intent,
            )

    # A field-visit summary carries its rows under "field_visits". Recorded as a
    # list (about visits) so "the 2nd one", "when is that scheduled?" and "what
    # about the third" resolve against the rows on screen, not "nothing shown".
    fv_rows = sd.get("field_visits")
    if isinstance(fv_rows, list) and not fv_rows and intent in ("field_visits", "fv_between_dates"):
        # an empty visit table is still what the officer was just looking at
        return FollowupContext(entity=ENTITY_APPLICATION_LIST, application_numbers=[],
                               filters={**filters, "about_visit": True},
                               query_type=sd.get("query_type") or "Field Visits", intent=intent)
    if isinstance(fv_rows, list) and fv_rows:
        # Overdue-first, same convention `fv_visit_plan` above already uses --
        # a plain "Show the field-visit queue" lists every visit in table
        # (chronological) order, so "the second OVERDUE visit" picked
        # whatever row happened to sit second in that order, including a
        # COMPLETED one from months ago. Each row already carries its own
        # `is_overdue` flag (`get_field_visits()` computes it per visit), so
        # the same reordering `fv_visit_plan`'s rows get can be applied here
        # too, with no change needed to the ordinal-picking code itself.
        _od, _rest = [], []
        for r in fv_rows[:MAX_CARRIED]:
            n = r.get("application_number") if isinstance(r, dict) else None
            if not n or n == "N/A":
                continue
            n = str(n).upper()
            if n in _od or n in _rest:
                continue
            (_od if isinstance(r, dict) and r.get("is_overdue") else _rest).append(n)
        numbers = _od + _rest
        if numbers:
            return FollowupContext(
                entity=ENTITY_APPLICATION_LIST,
                application_numbers=numbers,
                filters={**filters, "about_visit": True, "fv_overdue_count": len(_od)},
                query_type=sd.get("query_type") or "Field Visits",
                intent=intent,
            )

    number = sd.get("application_number") or fallback_app_number
    if number:
        # A field-visit answer is about the visit, not only about the file. The
        # distinction is what makes "when was it scheduled?" resolvable.
        is_fv = _is_field_visit_payload(intent, sd)
        entity = ENTITY_FIELD_VISIT if is_fv else ENTITY_APPLICATION
        single_num = str(number).upper()
        # Still inside the carried pair ("what about the other one?" -> "what
        # is its status?") -> keep the WHOLE pair active, so "show both
        # again" has both members to restore. A genuinely new, unrelated
        # single application (a fresh explicit number, no relation to the
        # old pair) starts its own active set of just itself, rather than
        # the stale pair incorrectly bleeding into a fresh question -- the
        # `carried_active_apps or [single_num]` form this replaced returned
        # the OLD pair whenever one existed at all, `or` never reaching
        # `[single_num]` while `carried_active_apps` was truthy.
        active_apps = carried_active_apps if (carried_active_apps and single_num in carried_active_apps) else [single_num]
        # (the earlier pair, when this application leaves it, is kept by `_carry_prior_pair`)
        fv_dict = sd.get("field_visit") or ({"application_number": single_num} if is_fv else None)
        return FollowupContext(
            entity=entity,
            current_application=single_num,
            application_numbers=[single_num],
            active_applications=active_apps,
            current_field_visit=fv_dict,
            filters=filters,
            query_type=sd.get("query_type"),
            intent=intent,
            officer_id=eff_officer,
            session_id=eff_session,
            previous_operations=prev_ops,
            previous_result=prev_result,
        )

    survey = sd.get("survey_no") or sd.get("base_survey_no") or sd.get("survey_number")
    if survey:
        return FollowupContext(
            entity=ENTITY_SURVEY,
            current_survey=str(survey),
            survey_numbers=[str(survey)],
            filters=filters,
            query_type=sd.get("query_type"),
            intent=intent,
            officer_id=eff_officer,
            session_id=eff_session,
            previous_operations=prev_ops,
            previous_result=prev_result,
        )
    return None


def _is_field_visit_payload(intent: Optional[str], sd: Dict[str, Any]) -> bool:
    if (intent or "").startswith("fv_") or sd.get("_asked_field_visit"):
        return True
    if sd.get("query_type") and "field visit" in str(sd["query_type"]).lower():
        return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Classifying the follow-up
# ─────────────────────────────────────────────────────────────────────────────
# A follow-up is a fragment: it asks something, and names nothing to ask it of.
# The three shapes below are the ones a stored context can answer.

FOLLOWUP_NONE = "none"
FOLLOWUP_SINGULAR = "singular"        # "what is the applicant name?", "which ward?"
FOLLOWUP_LIST_AGGREGATE = "aggregate" # "how many are approved?", "which is oldest?"
FOLLOWUP_LIST_REFINE = "refine"       # "show only NISD", "just the overdue ones"
FOLLOWUP_LIST_FIELD = "list_field"    # "what is the applicant name?" over a list

# A message that names its own subject is a fresh question, never a follow-up.
# The application number is first: a message carrying one needs no context.
_OWN_SUBJECT_RE = re.compile(
    r"\d{4}/\d{3,4}/\d{1,3}/\d+"
    r"|\bapp-\d+-\d+\b"
    r"|\bmy\b|\ball\s+(?:my|the)\b|\bshow\s+me\s+all\b"
    # Naming the noun is naming the subject: "how many ISD applications do I
    # have" is a question, not a continuation of one. A back-reference in the
    # same breath ("how many of them are applications") overrides this below.
    #
    # The SINGULAR "application" is exempted when it is immediately followed
    # by "no"/"number" -- that shape names the ROW-KEY COLUMN of a table
    # already on screen ("show only application number and subdivision
    # number"), not a fresh subject, the same way "survey number" / "ward
    # number" never trip this gate on their own. Without the exemption, a
    # bare column-list follow-up naming "application number" was read as
    # FOLLOWUP_NONE and fell through to a FRESH `pending_applications` query
    # (no ward, no filter at all) -- a 129-row register-wide listing silently
    # became the officer's whole unscoped ISD/NISD queue. "applications"
    # (plural) and "apps"/"files" are untouched: a genuine fresh question
    # ("how many applications do I have") almost always uses the plural.
    r"|\bapplications\b|\bapplication\b(?!\s*(?:no\.?|number)\b)|\bapps?\b|\bfiles?\b"
    r"|\bdo\s+i\b|\bi\s+have\b"
    r"|\bsurvey\s+(?:no|number)?\s*\d"
    r"|\bjurisdiction\b|\bworkload\b|\bward\s+\d|\bblock\s+\d"
    # A PLURAL "field visits" / "inspections" is a subject of its own, the same
    # way "applications" is. Without this, "how many field visits are
    # completed" -- a complete question -- was claimed as an aggregate over
    # whatever application list happened to be on screen and answered
    # "2 of those 2 application(s) are pending": the wrong collection, and the
    # wrong status to a question that said "completed".
    #
    # Deliberately plural only. The SINGULAR "is the field visit scheduled?" is
    # a real follow-up about the application already in view, and is the case
    # test_field_visit_followups.py exists to protect.
    r"|\bfield\s+visits\b|\bvisits\b|\binspections\b"
    # "who/what is SIS?" / "who is the Tahsildar?" asks what that role IS,
    # not a follow-up about a row on screen. Without this, "who" is itself a
    # singular-field cue (the same word that resolves "who is the
    # applicant?"), so every one of these was read as pointing back at
    # whatever list was last shown -- "who is SIS?" right after a 70-row
    # listing came back "Which one do you mean? Give the application number,
    # or say 'the first one'", a clarification for a question that named its
    # own subject outright.
    #
    # Scoped to the "who/what is" shape specifically, not a bare mention of
    # the acronym: "how many are ISD?" / "only nisd" are real refine/
    # aggregate follow-ups over the carried list and must stay that way --
    # broadening this to any bare "isd"/"nisd" anywhere in the
    # message broke exactly those.
    r"|\b(?:who|what)\s+(?:is|are)\s+(?:a\s+|an\s+|the\s+)?"
    r"(?:sis|tahsildar|dis|isd|nisd)\b"
    # "who am I" / "what is my name" -- the officer asking about THEMSELVES,
    # not about a row in the carried list. Bare "who" is itself a
    # singular-field cue (it resolves "who is the applicant?"), so without
    # this "who am i" after a listing was read the same way "who is SIS?" was
    # before the fix just above it -- a clarification for a question that
    # already names its own subject. `chatbot._is_officer_identity_question`
    # is the deterministic handler this exemption clears the way for.
    r"|\bwho\s+am\s+i\b|\bwho\s+i\s+am\b|\bwhoami\b|\bam\s+i\s+(?:a|an|the)\s+sis\b"
    r"|நான்\s*யார்"
    # "what is today's date" / "current date" -- the calendar date, not a
    # field of the application in view. Bare "date" is itself a singular-
    # field cue (it resolves "submission date?"), so without this the
    # question was read as pointing at the carried row and either asked
    # which one was meant or, worse, answered with that row's submission
    # date as if it were today's.
    r"|\btoday'?s?\s+date\b|\bcurrent\s+date\b|\bdate\s+today\b"
    r"|\bdate\s+is\s+it\b|\bwhat\s+date\s+is\b"
    r"|இன்றைய\s*தேதி"
    # Tanglish "my / I have"
    r"|\benaku\b|\benakku\b|\bennoda\b"
    # Tamil is matched as SUBSTRINGS, never with \b: the virama (்) is not a
    # word character, so "என்\b" matched inside "என்ன" ("what") and turned
    # every Tamil question ending in "…என்ன?" into a fresh question. Same trap
    # CLAUDE.md documents for the comparison parser.
    r"|எனது|என்னுடைய|எனக்கு"
    # "applications" (plural). Deliberately NOT the bare stem "விண்ணப்ப",
    # which also starts "விண்ணப்பதாரர்" (applicant) -- that would make
    # "விண்ணப்பதாரர் பெயர் என்ன?" a fresh question instead of a follow-up.
    r"|விண்ணப்பங்க"
    # A calendar date names a fresh period ("from 2026-07-01 to 2026-07-29").
    r"|\b(?:19|20)\d{2}-\d{2}-\d{2}\b"
    # Field-visit POLICY and desk questions carry their own subject: they ask how
    # the process works, not about the row on screen ("can I postpone the field
    # visit?" -- a pronoun still makes it a follow-up, handled by the gate).
    r"|\b(?:postpone|reschedule|prepone)\b|\bscheduling\s+conflicts?\b|\bwho\s+approves\b"
    r"|\bchange\s+of\s+(?:field\s+visit\s+)?date\b|\bassigned\b"
    # Tamil: a plural "field visits", a survey / sub-division number, and a
    # service code + fee are subjects of their own. Matched as substrings.
    r"|கள\s*ஆய்வுகள்|கள\s*ஆய்வுகளை|(?:சர்வே|புல\s*எண்|உட்பிரிவு)\s*\d"
    r"|(?:tslr|csc|isd|nisd)\b.*கட்டண|கட்டண.*\b(?:tslr|csc|isd|nisd)\b"
    # a NAMED district / taluk in a code question ("திருவள்ளூர் மாவட்ட குறியீடு");
    # a bare "மாவட்ட குறியீடு" or "அந்த மாவட்ட ..." still points back.
    r"|(?<!அந்த\s)(?<!இந்த\s)(?<!அதன்\s)\S{3,}\s+(?:மாவட்ட|வட்ட)\S*\s+(?:குறியீடு|taluk_code|district_code)"
    r"|\b(?:taluk|district|ward|block)_code\b"
    # a survey / sub-division number, plural surveys, the department, a TSLR service
    r"|\bsub[\s-]?divisions?\s+\d|\bsurveys\b|\bdepartment(?:_code)?\b|\btslr\b|துறை"
    r"|(?:சர்வே|புல)\s*(?:எண்)?\s*\d",
    re.IGNORECASE,
)

# "என்" ("my") is the commonest way an officer writes "my <noun>" in Tamil --
# at least as common as "எனது" above -- but it cannot go in _OWN_SUBJECT_RE as
# a plain substring the way the other Tamil cues do: "என்" is also the first
# two characters of "என்ன" ("what"), so every Tamil question ending "...என்ன?"
# would match it, the exact virama-substring trap the other Tamil cues already
# had to be built to avoid. Splitting the message into contiguous Tamil-script
# runs (the same technique chatbot._tokens() uses) and requiring "என்" to be a
# whole run sidesteps that: "என்ன" and "என்று" stay one run each and never
# equal "என்", while "என் விண்ணப்பம்" splits on the space and does.
_TAMIL_RUN_RE = re.compile(r"[஀-௿]+")
_OWN_SUBJECT_EXACT_TA = {"என்"}


# Subject nouns worth recognising through a typo, and the real words that must
# never be mistaken for one. The rest of the pipeline matches keywords with
# `is_token_typo_match`; this gate did not, and it is the gate that decides
# whether a message is a question of its own. So "applciaiton from csc" -- a
# plain listing request with two letters transposed -- failed the gate, was
# taken for a bare follow-up (the word "csc" is a field cue), and came back as
# *"That answer covered 24 applications. Which one do you mean?"*: a
# clarification in place of the list, for a question that named its own subject
# perfectly clearly.
#
# `applicant` is the trap. It sits close enough to `application` to fall inside
# the edit budget, and it means something else entirely -- "what is the
# applicant name?" is the canonical singular follow-up this module exists to
# resolve. Words that are themselves real vocabulary are therefore never
# treated as a typo of anything.
_FUZZY_SUBJECT_NOUNS = ("application", "applications")
_NEVER_A_SUBJECT_TYPO = frozenset({
    "applicant", "applicants", "applicable", "applied", "applying", "appliance",
})
_WORD_RE = re.compile(r"[a-z]{6,}")


def _has_own_subject(lowered: str) -> bool:
    if _OWN_SUBJECT_RE.search(lowered):
        return True
    
    tamil_words = _TAMIL_RUN_RE.findall(lowered)
    if any(w in _OWN_SUBJECT_EXACT_TA for w in tamil_words):
        return True
    # A bare startswith("விண்ணப்ப") check used to sit here, and it reintroduced
    # exactly the bug CLAUDE.md documents as fixed: "விண்ணப்பதாரர்" (applicant)
    # starts with the same stem as "விண்ணப்பம்" (application), so "applicant
    # name what?" was taken for a fresh question naming its own subject, the
    # same collision `_NEVER_A_SUBJECT_TYPO` exists to block on the English
    # side. `_OWN_SUBJECT_RE`'s own விண்ணப்பங்க literal already covers the
    # cases that check was for ("show my applications" in Tamil); nothing
    # here needs to re-derive it with a prefix match.
    # Plain whitespace split here, not `_WORD_RE.findall` -- the "no"/"number"
    # adjacency check just below needs "no" kept as its own token, and
    # `_WORD_RE` (6+ letters only) would silently drop it.
    all_tokens = [t.strip(" ,.;:?!\"'()") for t in lowered.split()]
    for i, token in enumerate(all_tokens):
        if len(token) < 6 or token in _NEVER_A_SUBJECT_TYPO:
            continue
        if any(is_token_typo_match(token, noun) for noun in _FUZZY_SUBJECT_NOUNS):
            # Same column-name exemption as `_OWN_SUBJECT_RE`'s own regex:
            # a typo'd/exact SINGULAR "application" immediately followed by
            # "no"/"number" names the row-key column, not a fresh subject.
            if token == "application" and i + 1 < len(all_tokens) and all_tokens[i + 1] in ("no", "number"):
                continue
            return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Spelling: one correction pass, so every cue table below can stay exact
# ─────────────────────────────────────────────────────────────────────────────
# Officers type fast and misspell constantly, and a follow-up is the worst place
# to be brittle about it: the message is a fragment, so a single wrong letter is
# the whole signal gone. Measured against a ten-row listing, only 9 of 29
# ordinary follow-up shapes survived one typo -- "what is the wrad", "the secnd
# one", "thier wards" and "the staus of each" all stopped being follow-ups at
# all and fell through to the LLM.
#
# Every cue table in this module matches exactly, and there are nine of them.
# Rather than make each one fuzzy -- nine chances to get the precision guards
# wrong -- the message is corrected ONCE, here, against the vocabulary those
# tables already define. The tables stay exact and unchanged; they simply see a
# correctly-spelled message.
#
# Three guards keep it from inventing meaning that was not there:
#   1. A word already in the vocabulary is never touched. This is what keeps
#      `applicant` from being "corrected" into `application` -- both are real
#      cues, and the difference between them decides whether a message is a
#      follow-up at all.
#   2. A tie corrects nothing. If two vocabulary words sit equally close, the
#      token is left exactly as typed rather than guessed between.
#   3. Common words that are nobody's cue are never corrected, so ordinary
#      English cannot drift into the vocabulary.
# `is_token_typo_match` supplies the rest: a length-based edit budget (nothing
# under four letters is correctable at all), first-character survival, and an
# exact-match requirement for Tamil, whose single glyphs carry too much meaning
# for an edit budget. Only ASCII letter runs are rewritten, so Tamil and
# Tanglish text passes through untouched.
# Three letters, not four: a dropped letter turns "them" into "thm" and "ward"
# into "wrd", and those are among the commonest slips there are. The edit budget
# still comes from the TARGET word's length (`_max_edits_for`), so nothing
# three letters or shorter -- "isd", "csc", "fee" -- can be reached by a typo at
# all, which is what protects the short codes.
_ASCII_WORD_RE = re.compile(r"[a-zA-Z]{3,}")

# Words that must never be rewritten: ordinary English that happens to sit near
# a cue. "want" is two edits from "ward", "sent" from "send"/"seen".
_NEVER_CORRECT = frozenset({
    # Tanglish "do it" -- one edit from "pangu" (share), which would turn "delete pannu" into a share question
    "older", "newer", "oldest", "newest", "earlier", "latest", "higher", "lower", "bigger", "larger", "smaller",
    "faster", "slower", "longer", "shorter", "fewer", "fewest",
    "ratio", "ratios", "percent", "percentage", "fraction", "proportion",
    "pannu", "pannunga", "pannidu", "pannren", "panren", "pannuga", "pannungo", "pannitu",
    "wipe", "wiped", "wiping", "expunge", "purge", "erase", "discard", "conversation", "convo", "history",
    "want", "wants", "wanted", "need", "needs", "needed", "give", "gives",
    "send", "sent", "take", "takes", "make", "makes", "have", "has", "had",
    "does", "done", "did", "from", "with", "that", "this", "than", "then",
    "there", "here", "were", "was", "will", "would", "could", "should",
    "your", "yours", "mine", "ours", "also", "some", "much", "very", "well",
    "good", "back", "over", "into", "about", "after", "before", "please",
    "thanks", "thank", "right", "wrong", "other", "another", "again",
    "still", "even", "ever", "never", "always", "like", "want", "know",
    "tell", "said", "say", "says", "get", "got", "put", "see", "saw",
    "now", "new", "old", "one", "two", "ten", "and", "the", "for", "are",
    "can", "may", "any", "all", "not", "but", "out", "off", "its", "his",
    "her", "our", "you", "who", "why", "how", "was", "use", "used",
    # Words the document corpus happens not to contain, each of which edit
    # distance turns into a DIFFERENT real word. Found by running every question
    # in the repo's corpora through the corrector, not by guesswork.
    "mode", "wise", "decision", "clarification", "given", "govern", "governs",
    "none", "named", "camps", "cmp", "thandhai", "items", "core", "court",
    # "bot" is one edit from "both" (an _AGGREGATE_RE cue): "are you a bot"
    # corrected to "are you a both" and was read as an aggregate follow-up
    # over whatever list was on screen, instead of the self-identity question
    # it is -- the same collision class as "field"/"filed" and "state"/"stage"
    # documented above, just for a word this domain never had reason to type
    # until officers started asking the assistant what it is.
    "bot", "bots",
    # Tanglish "naan" ("I") is one edit from "naal" ("day"): "naan yaaru"
    # ("who am I") was corrected to "naal yaaru" before
    # `_is_officer_identity_question` ever saw it, so the identity regex
    # (`\bnaan\s*yaaru\b`) no longer matched and the question fell through to
    # the greeting/small-talk classifier instead of answering the officer's
    # own name and post.
    "naan",
    # "least" is one edit from "last" (insert one letter) -- the same trap
    # CLAUDE.md documents for rag.py's comparison parser, just reached here
    # via the generic typo-fixer instead. "which service has the LEAST
    # applications?" was silently rewritten to "...the LAST applications?",
    # which then matched the follow-up cue vocabulary's recency word and the
    # whole question was answered as "my most recent application" --  a
    # ranking question about the fewest count, answered as if it named no
    # ranking at all.
    "least",
    # "words" (as in "explain in simple words") is one substitution from
    # "wards" -- a domain cue word -- so "explain in simple words" was
    # silently rewritten to "explain in simple wards" before the
    # plain-language brevity phrase ("simple words") ever got a chance to
    # match, and the officer got the full bulleted answer instead of a
    # sentence.
    "words",
})


def _is_inflection(token: str, candidate: str) -> bool:
    """True when the two differ only by a plural 's' / 'es'.

    A plural is not a misspelling of its singular. Without this, "pattas" was
    rewritten to "patta" and "recommendations" to "recommendation" -- harmless
    for matching, since the cue tables use substrings, but it is still the
    corrector editing a word the officer spelled correctly, and every such edit
    is one more thing that can go wrong later.
    """
    a, b = sorted((token, candidate), key=len)
    return b in (a + "s", a + "es") or (b.endswith("ies") and a.endswith("y")
                                        and b[:-3] == a[:-1])

# ── The dictionary: words that are real, and so are never "corrected" ───────
# A typo and a real word are not distinguishable by edit distance alone, and
# English is dense enough that most short words have a neighbour. Measured over
# the 7,116 questions in this repo's own test corpora, correcting on distance
# alone rewrote 121 real words: `field` -> `filed` (it is one transposition from
# a submission-channel cue, and it broke "show field visit" outright), `bank` ->
# `back`, `state` -> `stage`, `change` -> `charge`, `data` -> `date`.
#
# The only thing that separates the two cases is knowing which strings are
# words, so this consults the department's own document corpus -- the same
# `backend/documents/*.txt` that `backend/ingest.py` embeds. A token that
# appears anywhere in it is a word the domain actually uses, whatever it happens
# to sit close to, and it is left exactly as typed.
#
# The corpus is read once and cached. If it cannot be read the set is empty and
# correction simply falls back to the curated list above -- a degraded guard,
# never a crash, because this is a convenience layer and not an authority.
_DOCS_DIR = Path(__file__).resolve().parents[1] / "documents"
_KNOWN_CACHE: Optional[frozenset] = None


def _known_words() -> frozenset:
    global _KNOWN_CACHE
    if _KNOWN_CACHE is None:
        words: set = set()
        try:
            for path in sorted(_DOCS_DIR.glob("*.txt")):
                text = path.read_text(encoding="utf-8", errors="replace").lower()
                words.update(re.findall(r"[a-z]{3,}", text))
        except Exception:  # pragma: no cover - a missing corpus must not break chat
            words = set()
        _KNOWN_CACHE = frozenset(words)
    return _KNOWN_CACHE


_VOCAB_CACHE: Optional[frozenset] = None


def _build_vocab() -> frozenset:
    """Every word the cue tables in this module actually match on.

    Assembled from the tables themselves so there is no second list to keep in
    step -- adding a cue above automatically makes its spelling correctable.
    """
    words: set = set()

    def add(text: Any) -> None:
        if not isinstance(text, str):
            return
        for w in re.findall(r"[a-z]{3,}", text.lower()):
            words.add(w)

    for cue in _SINGULAR_FIELD_CUES:
        add(cue)
    for table in (_WORD_ORDINALS_EN, _WORD_ORDINALS_TANGLISH, _SLICE_COUNTS,
                  _STATUS_WORDS, _TYPE_WORDS):
        for key in table:
            add(key)
    for _key, needles in _PROJECT_FIELDS:
        for n in needles:
            add(n)
    for phrase, _v in _CHANNEL_PHRASES:
        add(phrase)
    # Words that live inside this module's regexes rather than in a table.
    for extra in (
        "oldest", "newest", "latest", "earliest", "recent", "longest",
        "shortest", "quickest", "fastest", "slowest", "highest", "lowest",
        "largest", "biggest", "smallest", "maximum", "minimum", "total",
        "count", "many", "much", "average", "mean", "both", "each", "every",
        "only", "just", "filter", "keep", "show", "list", "display", "give",
        "details", "detail", "record", "full", "complete", "everything",
        "expand", "elaborate", "more", "info", "information",
        "first", "second", "third", "last", "final", "bottom", "top",
        "initial", "alternate", "even", "odd", "rows", "row", "column",
        "columns", "them", "they", "their", "these", "those", "item",
        "entry", "line", "number", "schedule", "scheduled", "scheduling",
        "visit", "visits", "inspection", "inspections", "site",
        "application", "applications", "approved", "rejected", "pending",
        "escalated", "progress", "overdue",
        # The "is that all?" confirmation cues (`_AGGREGATE_RE`) -- without
        # these, "tahts it" / "thats al" (a transposed or dropped letter, the
        # kind an officer types fast) corrected to nothing, `classify()`
        # returned NONE for the same reason the untransposed spelling used
        # to, and the message fell to the LLM with no grounding again.
        # "that" itself (not just its contraction "thats") for the same
        # reason: "is tht al" -- "that" spelled long-form but fast-typed --
        # left "tht" uncorrected, `_AGGREGATE_RE` never matched, and the turn
        # reached the LLM, which invented an unrelated jurisdiction answer
        # with no table on screen to ground it.
        "thats", "that", "anything", "nothing", "else",
        # The column-exclusion trigger words ("not along ward", "without the
        # status column", "exclude taluk", "remove stage", "hide the ward
        # column") plus their inclusion counterpart "along" -- an officer
        # typing fast drops or transposes a letter here as often as anywhere
        # else in this module, and unlike every other cue table these two
        # words were matched with a plain, non-fuzzy regex, so "alng ward" /
        # "witout ward" / "exclde taluk" corrected to nothing and fell
        # through uncorrected.
        "along", "without", "exclude", "remove", "hide", "skip", "drop", "delete",
        "applicant", "applicants", "unscheduled", "which", "wards", "blocks", "mobile", "status",
        # negation, sort order, deictics and the visit table: a slip in any of these used to
        # leave the fragment unrecognised, and it fell to the model
        "this", "about", "what", "except", "excluding", "excluded", "besides", "dont", "reverse",
        "descending", "ascending", "none", "neither", "completed", "order", "original", "sorting",
        "sorted", "sort", "wrong", "other", "field", "district", "taluk", "town", "minus", "apart",
        # "how do you know these are from SRO" -- the question about how a channel was decided
        "know", "decide", "decided", "determine", "basis", "channel", "source", "registrar", "classify",
        "identify", "proof", "evidence", "reason", "makes", "these", "those", "there", "citizen", "how",
        # the nouns the deterministic handlers key on: a slip in one of them used to reroute the question
        "action", "immediate", "proposed", "received", "total", "challan", "treasury",
        "returned", "clarification", "camp", "deed", "patta", "encroachment", "litigation", "overdue",
        "priority", "remarks", "recommendation", "workflow", "jurisdiction", "documents", "surveyor",
        "application", "applications", "applicant", "submitted", "submission", "registered", "signature",
        "certificate", "transfer", "extent", "owner", "owners", "district", "taluk", "village",
        "remark", "remarks", "comment", "comments", "reason", "reasons", "there", "any",
        "survey", "surveys", "today", "tomorrow", "yesterday", "verified", "verify", "office", "approval",
        "flagged", "review", "block", "stand", "conflicts", "conflict", "scheduling", "updated", "completion",
        "required", "requirement", "requirements", "joint", "deadline", "message", "messages", "additional",
        "absent", "draughtsman", "senior", "request", "requested", "stage", "rejection", "approve", "reject",
        "pending", "history", "sketch", "boundary", "measurement", "payment", "receipt", "duration", "delay",
        # Tanglish follow-up words
        "sollu", "kaatu", "kaattu", "enna", "edhu", "evlo", "mattum", "avatroda", "avatrin",
        "modhal", "mudhal", "kadaisi", "irukku", "venuma", "sollunga", "avangaloda",
    ):
        add(extra)
    return frozenset(words)


def _vocab() -> frozenset:
    global _VOCAB_CACHE
    if _VOCAB_CACHE is None:
        _VOCAB_CACHE = _build_vocab()
    return _VOCAB_CACHE


_TAMIL_CUE_WORDS = (
    "அவற்றின்", "அவற்றை", "அவை", "இவை", "பெயர்களை", "பெயர்கள்", "மொபைல்", "எண்கள்", "வார்டு", "பிளாக்",
    "மாவட்டம்", "தாலுகா", "நிலையை", "கட்டணம்", "கட்டணங்களை", "கட்டணங்கள்", "விண்ணப்பம்", "விண்ணப்பங்கள்",
    "விண்ணப்பங்களை", "விண்ணப்பதாரர்", "பழையது", "புதியது", "முதல்", "கடைசி", "இரண்டு", "இரண்டும்",
    "காட்டு", "காட்டுங்கள்", "சொல்லு", "சொல்லுங்கள்", "மட்டும்", "எத்தனை", "மொத்தம்", "அனைத்தும்",
    "முதலாவது", "இரண்டாவது", "மூன்றாவது", "விவரங்கள்", "முகவரி", "தொலைபேசி", "கள ஆய்வுகள்",
    "உரிமையாளர்", "சர்வே", "பட்டா", "வகை", "நிலுவை", "அங்கீகரிக்கப்பட்ட", "நிராகரிக்கப்பட்ட",
)


@lru_cache(maxsize=1024)
def _correct_tamil(message: str) -> str:
    """Tamil tokens one edit (a slipped letter or a dropped vowel sign) away from
    exactly one known cue word are rewritten to it. Only tokens of four or more
    code points, and never a token that is already a cue word."""
    if not message or not re.search(r"[\u0B80-\u0BFF]", message):
        return message
    known = set(_TAMIL_CUE_WORDS)

    def fix(m):
        tok = m.group(0)
        if tok in known or len(tok) < 4:
            return tok
        best = []
        for cand in _TAMIL_CUE_WORDS:
            if " " in cand or abs(len(cand) - len(tok)) > 1:
                continue
            d = damerau_levenshtein_distance(tok, cand)
            if d == 1:
                best.append(cand)
        return best[0] if len(set(best)) == 1 else tok
    return re.sub(r"[\u0B80-\u0BFF]+", fix, message)


# Slips too short for the length-based edit budget, plus "how may" (a real word --
# the month -- so it is only a slip in front of "of them" / "are" / a noun).
_COMMON_SLIPS = {
    "lst": "last", "frist": "first", "fisrt": "first", "secnd": "second", "ther": "their",
    "thier": "their", "thm": "them", "tehm": "them", "thse": "these", "blocs": "blocks",
    "fie": "file", "fiel": "file", "sotr": "sort", "srot": "sort", "onl": "only", "onyl": "only", "oly": "only",
    "ths": "this", "thsi": "this", "thiss": "this", "u": "you", "ur": "your", "aref": "are", "arre": "are",
    "hw": "how", "wad": "ward", "wrd": "ward", "wrad": "ward", "thid": "third", "thrid": "third", "thirdd": "third", "fourh": "fourth", "forth": "fourth", "blck": "block", "blcok": "block", "hwo": "how", "theese": "these", "thes": "these", "thoose": "those", "sya": "say", "sey": "say",
    "knw": "know", "kno": "know", "knwo": "know", "decied": "decide", "decdie": "decide", "basiss": "basis", "bassis": "basis", "nne": "none", "nome": "none", "npne": "none", "lsst": "last", "dnt": "dont", "dnot": "dont", "srt": "sort", "noe": "none", "nnoe": "none",
    "exept": "except", "excpet": "except", "ecept": "except", "excet": "except", "abot": "about", "aobut": "about",
    "laest": "latest", "latst": "latest", "latset": "latest", "lates": "latest", "decending": "descending", "desending": "descending", "acending": "ascending", "thir": "their", "wat": "what", "waht": "what", "whta": "what", "aplications": "applications", "aplication": "application",
}
_HOW_MAY_RE = re.compile(r"\bhow\s+may\b(?!\s+(?:i|we)\b)", re.IGNORECASE)


_FILE_MASK_RE = re.compile(
    r"(?<![\w.-])[\w][\w.()-]{0,80}\.(?:txt|csv|pdf|docx|doc|xlsx|xls)\b",
    re.IGNORECASE)


@lru_cache(maxsize=2048)
def _correct_typos(message: str) -> str:
    """The message with near-miss words rewritten to this module's vocabulary.

    Idempotent and cached, so the many predicates that each call it on the same
    turn cost one pass between them.
    """
    if not message:
        return message

    # Literal filenames must never be altered by dictionary spell-correction
    # (FNAME-001: sis_svccode_fileA.csv was corrupted to sis_svccode_filed.csv).
    file_matches = list(_FILE_MASK_RE.finditer(message))
    file_placeholders = {}
    if file_matches:
        masked = []
        last_idx = 0
        for i, m in enumerate(file_matches):
            masked.append(message[last_idx:m.start()])
            ph = f"XFILEMASK_{i}_X"
            file_placeholders[ph] = m.group(0)
            masked.append(ph)
            last_idx = m.end()
        masked.append(message[last_idx:])
        message = "".join(masked)

    message = _correct_tamil(message)
    # a slip in "field" in front of "visit(s)": "filed"/"fild"/"fied" are also words or ties, so the distance rule leaves them
    message = re.sub(r"\b(?:filed|fild|fied|feld|feild|fiel|fleid|fiedl)(?=\s+(?:visits?|inspections?)\b)", "field", message, flags=re.IGNORECASE)
    message = _HOW_MAY_RE.sub("how many", message)
    message = re.sub(r"[A-Za-z]+", lambda m: _COMMON_SLIPS.get(m.group(0).lower(), m.group(0)), message)
    vocab = _vocab()

    known = _known_words()

    def fix(m: "re.Match") -> str:
        token = m.group(0)
        low = token.lower()
        if "xfilemask" in low:
            return token
        if re.match(r"'[a-z]", m.string[m.end():m.end() + 2], re.IGNORECASE):
            return token   # "don't" / "isn't": the stem before the apostrophe is not a typo of "dont"
        # Already a cue, a protected common word, or a word the department's own
        # corpus uses: it is not a typo of anything, whatever it sits close to.
        if low in vocab or low in _NEVER_CORRECT or low in known:
            return token
        # a doubled key ("visitt", "whaat", "soort"): collapsing ONE repeated letter gives a cue word
        for _i in range(1, len(low)):
            if low[_i] == low[_i - 1] and low[:_i] + low[_i + 1:] in vocab:
                return low[:_i] + low[_i + 1:]
        hits = []
        for candidate in vocab:
            if abs(len(candidate) - len(low)) > 2:
                continue
            # A candidate this token is a genuine plural/singular OF is not a
            # typo target -- but that only rules out THIS candidate, not
            # every candidate. "typ" happens to be "types" minus its suffix,
            # which used to abort the whole search here before "type" (edit
            # distance 1, the far better explanation) was ever tried, so
            # "application no with typ and status" silently lost the Type
            # column. A genuine plural like "pattas" still ends up
            # unchanged: nothing else in the vocabulary is a closer match to
            # a real, correctly-spelled word, so `hits` stays empty below.
            if _is_inflection(low, candidate):
                continue
            if is_token_typo_match(low, candidate):
                hits.append((damerau_levenshtein_distance(low, candidate),
                             candidate))
        if not hits:
            return token
        hits.sort()
        # Two vocabulary words equally close is not a correction, it is a
        # guess between two meanings. Leave the token exactly as typed.
        if len(hits) > 1 and hits[0][0] == hits[1][0]:
            # A tie is only broken by length: "detaisl" is a transposition of
            # "details" (same length) and a dropped letter of "detail" -- the
            # transposition is the far commoner slip.
            same_len = [h for h in hits if h[0] == hits[0][0] and len(h[1]) == len(low)]
            if len(same_len) == 1:
                return same_len[0][1]
            return token
        return hits[0][1]

    res = _ASCII_WORD_RE.sub(fix, message)
    if file_placeholders:
        for ph, orig in file_placeholders.items():
            res = res.replace(ph, orig)
    return res


# Public name. `chatbot.py` keeps its own copy of the follow-up cues for the
# no-stored-context fallback path, and needs the same correction pass -- but
# only to DECIDE with. It must never substitute the corrected text for the
# officer's own words, which travel on to handlers with vocabularies of their
# own.
correct_spelling = _correct_typos

# Words that make a fragment a question about one record's field.
_SINGULAR_FIELD_CUES = (
    "name", "applicant", "mobile", "phone", "address", "status", "stage",
    "ward", "block", "district", "taluk", "town", "survey", "patta", "can",
    "area", "extent", "fee",
    "amount", "channel", "deed", "reason", "type", "date", "when", "who",
    "owner", "subdivision", "sub-division", "document", "scheduled",
    "workflow", "history", "litigation", "encroachment", "subdiv",
    "how long", "since when", "how many days", "why",
    "approved", "rejected", "overdue", "igrs", "schedul",
    # "and the ip?" / "is that ip internal?" -- the submitting IP of the file in view
    " ip", "ip address", "ip முகவரி",
    # submission channel / camp: "how was it submitted?", "was it a revenue
    # camp?", "which channel was it filed through?" -- all follow-ups about the
    # file in view, answered from applications.submission_* by chatbot's
    # _asked_submission_channel_field branch.
    "submitted", "submission", "filed", "camp", "csc", "sub registrar",
    "sub-registrar", "sro",
    # Source-extract field nouns. A bare "what is the tax rate?" / "the plot
    # number?" / "its land use?" follow-up carried none of the cues above, so it
    # classified as NONE, lost the application reference, and fell to the LLM --
    # which then invented a value. With the reference kept, the deterministic
    # "not in your SIS register" handler answers it instead.
    "tax", "soil", "plot", "adopted", "land use", "waste", "govern",
    "classification", "group",
    # Parcel-register (uareg) columns the survey projection
    # drops. A bare "what is the irrigation source?" / "is it double crop?" /
    # "the form 6 number?" / "is it cultivable?" follow-up after a survey
    # answer carried none of the cues above, classified as NONE, lost the
    # survey reference, and fell to the LLM. With the reference kept, the
    # deterministic "not in your SIS register" parcel handler answers it.
    "irrigation", "crop", "partition", "priority", "form 6", "form 7",
    "form 8", "form6", "form7", "form8", "relinquish", "alienat", "acquisit",
    "assess", "cultivab", "door", "street", "assign",
    # Patta-transfer / registration detail: "why was it transferred?", "where
    # was the deed registered?", "what were the order remarks?", "what was the
    # SIS recommendation?" -- bare follow-ups that carried none of the cues
    # above and fell to the LLM.
    # "was it returned?" / "has it been sent back?" -- a bare follow-up about
    # the file in view. It carried no cue, classified as NONE, lost the
    # reference and fell to the LLM, which answered *"Yes, it was returned."*
    # about a record that says no such thing. With the reference kept, the
    # `_UNTRACKED_APPINFO_FIELDS` return_status handler answers it.
    "returned", "return status", "sent back", "திருப்பி", "திரும்ப",
    "transfer", "transferred", "registered", "registration", "deed",
    "remarks", "remark", "recommendation", "recommended", "order",
    "மாற்ற", "பதிவு", "பரிந்துரை", "குறிப்பு", "ஆணை",
    # Owner (uchitta_natham) sub-fields. A bare "what is the gender?"
    # / "the relationship?" / "the aadhaar number?" / "the ownership share?"
    # follow-up after a joint-owner or survey-ownership answer carried none of
    # the cues above -- it classified as NONE, lost the survey/application
    # reference, and fell to the LLM, which invented a value. "name" and "owner"
    # already covered "the owner's name" / "who is the owner"; these cover the
    # rest of the register's owner columns.
    "gender", "sex", "relationship", "relation", "relative", "father", "husband", "wife",
    "spouse", "aadhaar", "aadhar", "share", "ownership",
    # Owner columns the register does NOT project (ration card, voter ID/EPIC,
    # PIN, occupation code, CIN, assignment number, owner/relation serial,
    # user number). A bare "what is the ration card number?" / "the occupation
    # code?" follow-up carried none of the cues above, lost the reference, and
    # fell to the LLM. Kept, the deterministic "not in your SIS register" owner
    # handler answers it. "door" / "assign" are already in the list above.
    "ration", "voter", "epic", "election id", "pin code", "pincode",
    "occupation", "cin ", "cin_", "citizen identification",
    "ரேஷன்", "குடும்ப அட்டை", "வாக்காளர்", "பின் கோடு", "பின்கோடு", "தொழில்",
    # Tamil. Substrings, for the reason given on _OWN_SUBJECT_RE; inflection
    # makes token equality unreliable, so these are the stems that carry the
    # meaning.
    "பெயர்", "நிலை", "வார்டு", "மாவட்ட", "தாலுக", "நகர",
    "தேதி", "கட்டணம்", "முகவரி", "எப்போது",
    "அங்கீகரி", "நிராகரி", "திட்டமிட", "ஆய்வு", "யார்", "எங்கே", "கணக்கெண்",
    "பட்டா", "உரிமையாளர்", "தொகை", "வகை",
    # Tamil field nouns that were missing, so a bare Tamil follow-up
    # ("பரப்பளவு என்ன?", "சர்வே எண் என்ன?") classified as NONE and lost the
    # application reference the English form ("what is the area?") kept.
    "பரப்பளவு", "பரப்பு", "விஸ்தீரண", "சர்வே", "குறியீடு", "கிரய", "பத்திர",
    "தொலைபேசி", "கைபேசி",
    # Tamil owner sub-field stems: gender, relationship, husband, wife, father,
    # aadhaar, ownership share -- the Tamil forms of the English owner cues
    # added above, so "பாலினம் என்ன?" / "பங்கு என்ன?" keep the reference too.
    "பாலின", "உறவு", "கணவ", "மனைவி", "தந்தை", "ஆதார", "பங்கு",
    # Tamil parcel-register stems: irrigation, crop, partition, form, door,
    # street, tax-rate -- the Tamil forms of the parcel cues added above.
    "நீர்ப்பாச", "பாசன", "பயிர்", "பிரிவினை", "படிவம்", "கதவு", "தெரு",
    "வரி விகித", "மொத்த வரி",
    # Tanglish, as officers type it
    "enna", "eppo", "eppothu", "yaaru", "yaar", "engay", "yenga", "naal",
    # Tamil "how long / how many days": "இதற்கு எவ்வளவு நாள் ஆகும்?"
    "நாள்", "காலம்", "எவ்வளவு நேரம்",
    "peru", "parappu", "parappalavu", "vistheeranam",
    "paalinam", "uravu", "uravumurai", "kanavan", "manaivi", "thanthai", "pangu",
)

# Short, plain-English cues above that are whole field names, not truncated
# stems -- unlike "schedul" (scheduled/schedule), "cultivab" (cultivable),
# "alienat" (alienation/alienated) etc., which must stay substrings to catch
# their own inflections. A bare substring match let these six collide with
# an unrelated longer word: "can" inside "cancel"/"candidate"/"scan", "date"
# inside "candidate"/"mandate", "tax" inside "syntax", "door" inside
# "outdoor", "order" inside "border", "govern" inside "government" with no
# sentence context at all asking about a government-land flag. Matched as
# whole words instead (optional trailing "s" for the plural) -- "the CAN
# number", "door number", "the order remarks", "the dates" still match;
# "cancel", "outdoor", "government", "candidate" alone do not.
_EXACT_WORD_CUES = frozenset({"can", "tax", "door", "order", "govern", "date"})


def _cue_present(cue: str, lowered: str) -> bool:
    # "can" as a whole word is still ambiguous even after the exact-word fix
    # above: it is also the ordinary English modal verb ("can you help me",
    # "I can see it", "you can check it"), which carries no field meaning at
    # all -- "can you help me" used to be read as a bare CAN-number
    # follow-up and answered "Which one do you mean?" to a sentence that
    # named no field. `_strip_can_modal` (below) already exists for exactly
    # this collision in `field_projection`'s needle matching; reused here
    # rather than duplicated. A genuine CAN-number question phrased with a
    # modal opener ("can you tell me the CAN number") still matches, because
    # stripping "can you" leaves "tell me the CAN number" behind, which
    # still contains the word "can".
    if cue == "can":
        lowered = _strip_can_modal(lowered)
    if cue in _EXACT_WORD_CUES:
        return bool(re.search(r"\b" + re.escape(cue) + r"s?\b", lowered))
    return cue in lowered


_AGGREGATE_RE = re.compile(
    r"\bhow\s+many\b|\bcount\b|\btotal\b|\bsum\b|\baverage\b|\bmean\b|\bcompar\w*\b"
    r"|\bwhich\s+(?:one|ones|is|are|of)\b|\boldest\b|\bnewest\b|\blatest\b"
    r"|\bearliest\b|\bmost\s+recent\b|\bany\s+of\b|\bboth\b|\ball\s+of\s+them\b"
    # Superlatives over the rows on screen. "which took the longest?" after a
    # listing carried none of these cues -- "which took" does not match
    # "which (one|ones|is|are|of)" -- so it classified as NONE, lost the list,
    # and reached llama3.1:8b, which spent 78-98 SECONDS naming the wrong
    # application (the deterministic comparison handler puts the longest at 63
    # days; the model answered 14, and for the other officer named a file
    # while saying nothing about duration at all).
    r"|\blongest\b|\bshortest\b|\bquickest\b|\bfastest\b|\bslowest\b"
    r"|\bhighest\b|\blowest\b|\blargest\b|\bbiggest\b|\bsmallest\b"
    r"|\bmaximum\b|\bminimum\b|\btook\s+the\s+most\b"
    r"|நீண்ட|அதிக|குறைந்த"
    # Tanglish. "evlo"/"evvalavu" belong here rather than in the singular
    # cues: "evlo approved?" is a count over the list, and "approved" alone
    # would otherwise make it a one-record question.
    r"|\bevlo\b|\bevvalavu\b|\bethanai\b|\bethana\b|\bmottham\b"
    r"|\bpazhusu\b|\bpazha(?:i)?y(?:a|adhu|athu)\b|\bputhusu\b|\bpudhusu\b|\bpu(?:th|dh)iy(?:a|adhu|athu)\b"
    r"|எத்தனை|மொத்த|பழைய|சமீபத்திய|புதிய"
    # "that's all?", "is that all?", "anything else?", "nothing else?" -- a
    # confirmation-seeking follow-up about the COMPLETENESS of the list just
    # shown, not a fresh question. Unrecognised, this reached llama3.1:8b with
    # no grounding at all and it invented an application number, a type and a
    # date wholesale -- a table already on screen contradicted every word of
    # it. Landing here reuses the same count-confirmation the generic
    # aggregate branch already renders ("1 of those 30 CSC application(s) is
    # pending"), carrying forward whatever status/type/channel scoped the
    # PREVIOUS turn, so the answer restates the true count instead of
    # guessing at a new one.
    # "al" alongside "all" -- a dropped trailing letter ("is that al?") is
    # the same fast-typing shape "thats al" was already fixed for, just with
    # "that" spelled long-form so it reaches this regex uncontracted.
    r"|\bthat'?s\s+al{1,2}\b|\bis\s+that\s+al{1,2}\b|\banything\s+else\b"
    r"|\bnothing\s+else\b|\bthat'?s\s+it\b|\bis\s+that\s+it\b",
    re.IGNORECASE,
)

_REFINE_RE = re.compile(
    r"\b(?:show|list|give|filter|keep)\s+(?:me\s+)?(?:only|just)\b"
    r"|^\s*filter\s+(?:the\s+|these\s+|those\s+)?(?:isd|nisd|approved|rejected|pending|overdue|completed)\b"
    r"|\bonly\s+(?:the\s+)?(?:isd|nisd|approved|rejected|pending|overdue)\b"
    r"|\bjust\s+(?:the\s+)?(?:isd|nisd|approved|rejected|pending|overdue)\b"
    # "from isd?" right after "from sro" continues the same "from <scope>"
    # idiom the officer just used for the channel -- without this it matched
    # nothing here, `classify()` returned NONE, and the fragment was routed as
    # a FRESH question (the officer's whole jurisdiction-wide ISD count),
    # silently dropping the SRO scope the officer was narrowing from.
    r"|\bfrom\s+(?:the\s+)?(?:isd|nisd|approved|rejected|pending|overdue)\b"
    r"|\bwhat\s+about\s+(?:the\s+)?(?:isd|nisd)\b"
    # "show the pending one(s)" -- no "only"/"just", but "the <status>
    # one(s)" is the same request: filter the list just shown to that
    # status. Without this it matched nothing here, `_has_own_subject`
    # didn't claim it either, and it fell through to intent routing, which
    # read "pending" on its own as a complete, self-contained request and
    # re-ran the officer's WHOLE unscoped queue -- silently dropping the
    # channel/type scope of the list the officer was actually pointing at.
    r"|\b(?:show|list|give|find)\s+(?:me\s+)?the\s+"
    r"(?:isd|nisd|approved|rejected|pending|overdue)\s+one(?:s)?\b"
    r"|\bmattum\b|\bmattuma\b"
    r"|மட்டும்",
    re.IGNORECASE,
)

# ── Picking a row of the table by position ──────────────────────────────────
# "the second one", "what abt the 2nd one", "row 7", "number 12", "the last
# one", and the Tamil / Tanglish equivalents. `classify` used to return NONE
# for all of these, so the fragment fell through to the agent layer, which
# spent the whole LLM budget on a question it could not ground and timed the
# stream out (the reported crash). ANY position is understood, not only 1-5:
# `ordinal_index()` returns the number named, `ordinal_pick()` maps it onto the
# carried list, and `resolve()` asks when it points past the end.
#
# Bare "last" / "final" is deliberately NOT an ordinal cue -- it collides with
# "last month" / "last application" (the "last" trap CLAUDE.md documents for the
# comparison parser); only "last one" / "the last?" is. Tamil keeps the
# unambiguous compound ordinals (`முதலாவது`, `இரண்டாவது`, …), never bare
# `முதல்` / `கடைசி`, which are ordinary words.
_WORD_ORDINALS_EN = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11,
    "twelfth": 12,
}
_WORD_ORDINALS_TANGLISH = {
    "mudhalaavadhu": 1, "mudhalavathu": 1, "rendaavadhu": 2, "rendavathu": 2,
    "moonraavadhu": 3, "moondravathu": 3, "naalaavadhu": 4, "naangaavadhu": 4,
    "anjaavadhu": 5, "aaraavadhu": 6, "ezhaavadhu": 7,
    # "modhal file", "mudhal application" -- "first file" as officers type it.
    "modhal file": 1, "mudhal file": 1, "mudal file": 1, "muthal file": 1,
    "modhal application": 1, "mudhal application": 1, "modhal one": 1,
    "mudhal one": 1, "muthal one": 1,
}
# Tamil ordinals, matched as substrings (virama: see _OWN_SUBJECT_RE).
_WORD_ORDINALS_TA = {
    "முதலாவது": 1, "இரண்டாவது": 2, "மூன்றாவது": 3, "நான்காவது": 4,
    "ஐந்தாவது": 5, "ஆறாவது": 6, "ஏழாவது": 7, "எட்டாவது": 8,
    "ஒன்பதாவது": 9, "பத்தாவது": 10,
    # "the first application / file / one" as a phrase; a bare "முதல்" is also
    # "from", so it is only an ordinal next to its noun.
    "முதல் விண்ணப்பம்": 1, "முதல் கோப்பு": 1, "முதல் ஒன்று": 1,
}
# digit + ordinal suffix ("7th", "2nd"); a positional noun + number ("row 7",
# "number 12", "entry 3", "line 5", "sl no 6"); or the Tamil / Tanglish
# "<n>வது" / "<n>vadhu".
_NUM_ORDINAL_RE = re.compile(
    r"\b(\d{1,3})\s*(?:st|nd|rd|th)\b"
    r"|(?<!survey )(?<!patta )(?<!application )(?<!ward )(?<!block )(?<!door )(?<!street )(?<!town )"
    r"(?<!can )(?<!mobile )(?<!phone )(?<!contact )(?<!district )(?<!taluk )(?<!code )(?<!sub-division )"
    r"\b(?:row|number|no|num|entry|item|record|line|sl\.?\s*no\.?)\s*[:#]?\s*(\d{1,3})\b"
    r"|\b(\d{1,3})\s*-?\s*(?:வது|vadhu|vathu)",  # no trailing \b: Tamil ு is not a word char
    re.IGNORECASE,
)
# "the last one", "what about the last?", the Tamil / Tanglish "last one".
_LAST_ONE_RE = re.compile(
    r"\b(?:last|latest|final)\s+one\b"
    r"|\bthe\s+(?:last|final)\b\s*[?.!]*$"
    r"|கடைசியது|கடைசி\s*ஒன்(?:று|னு)"
    r"|\bkadaisi\s+one\b",
    re.IGNORECASE,
)


def _all_ordinal_indices(message: str) -> List[int]:
    """Every distinct 1-based position named as a word ordinal, in the order
    they appear ("the first, second and third" -> [1, 2, 3]; "the first and
    fourth" -> [1, 4]). Digit ordinals ("2nd", "row 7") are deliberately not
    folded in here -- they are rare enough combined with a word ordinal in
    the same breath that the extra false-positive risk is not worth it."""
    if not message:
        return []
    message = _correct_typos(message)
    lowered = message.lower()
    hits: List[Tuple[int, int]] = []  # (position in text, ordinal value)
    for word, idx in _WORD_ORDINALS_EN.items():
        for m in re.finditer(rf"\b{word}\b", lowered):
            hits.append((m.start(), idx))
    for word, idx in _WORD_ORDINALS_TANGLISH.items():
        for m in re.finditer(rf"\b{re.escape(word)}\b", lowered):
            hits.append((m.start(), idx))
    for word, idx in _WORD_ORDINALS_TA.items():
        pos = message.find(word)
        if pos != -1:
            hits.append((pos, idx))
    hits.sort()
    seen = set()
    out = []
    for _pos, idx in hits:
        if idx not in seen:
            seen.add(idx)
            out.append(idx)
    return out


def mentions_multi_ordinal(message: str) -> bool:
    """True when the message names TWO OR MORE distinct ordinal positions
    explicitly ("the first, second and third overdue visits", "the first and
    fourth pending visits") -- as opposed to one position (`mentions_ordinal`)
    or a contiguous run named by count (`mentions_slice`, "the first two").

    Without this, `ordinal_index()` -- built for the single-position case --
    returned only the FIRST ordinal word it found, so "the first and fourth
    pending visits" silently answered about row 1 alone and never mentioned
    that "fourth" had been dropped.
    """
    return len(_all_ordinal_indices(message)) >= 2


def multi_ordinal_pick(message: str, numbers: List[str]) -> Optional[Tuple[List[str], List[int]]]:
    """The rows named by an explicit list of positions, in the order the
    positions were named, plus the full list of positions asked for.

    Returns None when the message does not name 2+ distinct positions at
    all. When it does, the caller compares `len(picked) == len(indices)`:
    equal means every named position was in range; otherwise at least one
    was not, and `indices` (not `picked`) has the complete, honest list of
    what was actually asked for, for the clarification message.
    """
    indices = _all_ordinal_indices(message)
    if len(indices) < 2:
        return None
    picked = [numbers[i - 1] for i in indices if 1 <= i <= len(numbers)]
    return picked, indices


def ordinal_index(message: str) -> Optional[int]:
    """The 1-based row position the officer named ("the 7th one" -> 7), or None.

    Any N is understood. "last" has no fixed index and is handled separately by
    `ordinal_pick` / `_LAST_ONE_RE`.
    """
    if not message:
        return None
    message = _correct_typos(message)
    lowered = message.lower()
    for word, idx in _WORD_ORDINALS_EN.items():
        if re.search(rf"\b{word}\b", lowered):
            return idx
    for word, idx in _WORD_ORDINALS_TANGLISH.items():
        if re.search(rf"\b{re.escape(word)}\b", lowered):
            return idx
    for word, idx in _WORD_ORDINALS_TA.items():
        if word in message:
            return idx
    m = _NUM_ORDINAL_RE.search(lowered)
    if m:
        for g in m.groups():
            if g:
                n = int(g)
                return n if 1 <= n <= MAX_CARRIED else None
    return None


# ── Picking a RUN of rows: "the first two", "last three", "both" ────────────
# `ordinal_pick` above answers "the 2nd one" -- one row. An officer looking at a
# ten-row table just as often wants the top of it ("show the first two"), and
# looking at a two-row one says "show both". Neither was understood: "first
# two" matched the word "first" and answered about row 1 alone, and "show both
# applications" was not treated as a follow-up at all, so both questions were
# answered by re-running the officer's whole open queue.
_SLICE_COUNTS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "couple": 2, "few": 3,
    "rendu": 2, "moonu": 3, "moondru": 3, "naalu": 4, "anju": 5,
    "இரண்டு": 2, "மூன்று": 3, "நான்கு": 4, "ஐந்து": 5,
}
_HEAD_WORDS = ("first", "top", "initial", "earliest", "mudhal", "முதல்")
_RELATIVE_NEXT_WORDS = ("next", "following", "subsequent", "adutha", "அடுத்த")
_TAIL_WORDS = ("last", "final", "bottom", "latest", "kadaisi", "கடைசி")
_SLICE_RE = re.compile(
    r"\b(first|top|initial|earliest|last|final|bottom|latest|next|following|subsequent)\s+(?:the\s+)?"
    r"(\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|couple|few)\b"
    # "last 7 days" / "last two weeks" / "first 3 months" name a period of time.
    r"(?!\s*(?:days?|weeks?|months?|years?|yrs?|hours?|minutes?|quarters?)\b)",
    re.IGNORECASE,
)
# Tamil / Tanglish put the count after the head word too, but Tamil is matched
# as a substring (virama -- see _OWN_SUBJECT_RE).
_SLICE_TA_RE = re.compile(
    r"(முதல்|கடைசி|அடுத்த)\s*(இரண்டு|மூன்று|நான்கு|ஐந்து|\d{1,3}(?![\d-]))"
    r"|\b(mudhal|kadaisi|adutha)\s+(rendu|moonu|moondru|naalu|anju|\d{1,3})\b",
    re.IGNORECASE,
)
_REMAINING_ROWS_RE = re.compile(
    r"\b(?:show\s+|give\s+|display\s+|list\s+)?(?:the\s+)?(?:remaining|rest)\s*(?:of\s+(?:the\s+)?(?:records|rows|applications|apps|them|these))?\b"
    r"|\bshow\s+the\s+rest\b"
    r"|\bmeethi\s*(?:rows?|records?|apps?)?\s*(?:kaatu|kudu)?\b"
    r"|மீதமுள்ள(?:வற்றை|வற்றைக்\s*காட்டு|வை)?|மீதி\s*(?:வரிசைகள்|விவரங்கள்)?",
    re.IGNORECASE,
)
_BOTH_RE = re.compile(r"\bboth\b|இரண்டும்|\brendume\b", re.IGNORECASE)

# "show me all of them", "list them all" -- the whole table again, as records.
# It has to point BACK ("them" / "these"): a bare "show all applications" is a
# request for the register, and `_OWN_SUBJECT_RE` deliberately keeps it one.
_ALL_ROWS_RE = re.compile(
    r"\ball\s+of\s+(?:them|these|those)\b|\bthem\s+all\b"
    r"|\bevery\s*one\s+of\s+(?:them|these|those)\b|\beach\s+of\s+(?:them|these|those)\b"
    r"|அனைத்தையும்|எல்லாவற்றையும்",
    re.IGNORECASE,
)
# Alternate rows. "even" is positions 2, 4, 6…, "odd" is 1, 3, 5… -- the rows as
# they were NUMBERED on screen, which is the only reading that survives the
# officer counting down the table with a finger.
_EVEN_ROWS_RE = re.compile(r"\beven\s+(?:rows?|ones?|numbers?)\b|\beven\b(?=\s|$)",
                           re.IGNORECASE)
_ODD_ROWS_RE = re.compile(r"\bodd\s+(?:rows?|ones?|numbers?)\b|\bodd\b(?=\s|$)",
                          re.IGNORECASE)
_ALTERNATE_RE = re.compile(r"\balternate\s+(?:rows?|ones?)\b|\bevery\s+second\s+(?:row|one)\b",
                           re.IGNORECASE)
# A request to SEE the records, as opposed to ask something about them. "are all
# of them approved?" names the same rows and wants a yes/no, so a show verb is
# required and an interrogative disqualifies.
_SHOW_VERB_RE = re.compile(
    # "i need all" / "i want all of them" ask for the records just as plainly as
    # "show" does -- and it is what an officer types when the assistant has just
    # asked them "which one do you mean?". Without these it fell to the LLM and
    # came back with a COUNT ("There are 30 applications from CSC.") in place of
    # the list, and a count that disagreed with the 24 rows the clarification
    # had just named.
    r"\b(?:show|list|display|give|open|expand|view|see|print|need|want|send)\b"
    r"|காட்டு|பட்டியல்|வேண்டும்",
    re.IGNORECASE,
)
# A BARE "all" -- no noun of its own. "i need all", "all please", "all of
# them". It can only mean the rows in view, which is what separates it from
# "show all applications": that one names the register and `_OWN_SUBJECT_RE`
# deliberately keeps it a fresh question.
_BARE_ALL_RE = re.compile(
    r"^(?:i\s+)?(?:need|want|give\s+me|show\s+me|send)?\s*(?:the\s+)?all"
    r"(?:\s+of\s+(?:them|these|those))?\s*(?:please|pls)?\s*[.!?]*$",
    re.IGNORECASE,
)
_INTERROGATIVE_RE = re.compile(
    r"\bhow\s+many\b|\bcount\b|\btotal\b|\bwhich\b|\bwhat\b|\bany\b"
    r"|\bare\s+(?:they|all|both)\b|\bis\s+it\b|எத்தனை|மொத்த",
    re.IGNORECASE,
)


def _wants_the_records(lowered: str) -> bool:
    return bool(_SHOW_VERB_RE.search(lowered)
                and not _INTERROGATIVE_RE.search(lowered))


def _slice_count(token: str) -> Optional[int]:
    t = (token or "").strip().lower()
    if t.isdigit():
        return int(t)
    return _SLICE_COUNTS.get(t)


def _alternate_row_pick(lowered: str, numbers: List[str]) -> Optional[List[str]]:
    """Every other row the message names ("even rows", "odd rows", "alternate
    rows"), by position, or None when it names none of those.

    Split from `slice_pick` so `resolve()` can also reach it directly: on a
    short list "even rows" only ever picks ONE row (index 1 of a 2-row
    list), which `slice_pick`'s own size floor correctly refuses to call a
    "run" -- but nothing else picked that one row up either, and "show
    applications in even rows" over a 2-row list answered the ambiguous
    "which one do you mean?" clarification for a request that named exactly
    one row all along.
    """
    if _ALTERNATE_RE.search(lowered) or _EVEN_ROWS_RE.search(lowered) \
            or _ODD_ROWS_RE.search(lowered):
        return (list(numbers[1::2])
                if _EVEN_ROWS_RE.search(lowered) and not _ODD_ROWS_RE.search(lowered)
                else list(numbers[::2]))
    return None


def slice_pick(message: str, numbers: List[str], offset: int = 0) -> Optional[List[str]]:
    """The contiguous run of listed rows the officer named, in the order shown.

    "the first two" -> rows 1-2, "last three" -> the final three, "both" -> the
    whole list when it holds exactly two. "next five" -> rows following current offset.
    Returns None when no run was named, or when the count is 1 -- a single row is
    `ordinal_pick`'s job, and answering it here would turn "the first one" into a list.
    Returns [] when a relative slice advances past the end of the list.
    """
    if not numbers or not message:
        return None
    message = _correct_typos(message)
    lowered = message.lower()

    # "both" says how many there are as well as which: against a list that does
    # not hold exactly two it is not a slice, and is left to the aggregate
    # branch rather than guessed at.
    if _BOTH_RE.search(lowered) or _BOTH_RE.search(message):
        return list(numbers) if len(numbers) == 2 else None

    # "show me all of them" / "list them all" -- every row, as records. Only
    # when the officer asked to SEE them: "are all of them approved?" points at
    # the same rows and wants a yes/no, which the aggregate branch answers.
    if ((_ALL_ROWS_RE.search(lowered) or _ALL_ROWS_RE.search(message))
            and _wants_the_records(lowered)) or _BARE_ALL_RE.match(lowered.strip()):
        # Past the per-row ceiling, a wall of records is worse than the count
        # the aggregate branch gives -- and truncating to the first ten while
        # the officer asked for ALL would be a silently wrong answer.
        return list(numbers) if len(numbers) <= MAX_PER_ROW_ANSWER else None

    # Remaining rows: "show the rest", "remaining records", "meethi rows kaatu", "show the remaining records"
    if _REMAINING_ROWS_RE.search(lowered) or _REMAINING_ROWS_RE.search(message):
        start = offset if offset > 0 else min(5, len(numbers))
        if start >= len(numbers):
            return []
        rem = numbers[start:]
        return list(rem[:MAX_PER_ROW_ANSWER])

    # Alternate rows, by the position each row was shown at.
    _alt = _alternate_row_pick(lowered, numbers)
    if _alt is not None:
        if len(_alt) < 2 or len(_alt) > MAX_PER_ROW_ANSWER:
            return None
        return _alt

    head = count = None
    m = _SLICE_RE.search(lowered)
    if m:
        head, count = m.group(1).lower(), _slice_count(m.group(2))
    else:
        m = _SLICE_TA_RE.search(message) or _SLICE_TA_RE.search(lowered)
        if m:
            groups = [g for g in m.groups() if g]
            if len(groups) == 2:
                head, count = groups[0].lower(), _slice_count(groups[1])

    if head is None or count is None or count < 2:
        return None
    count = min(count, len(numbers), MAX_PER_ROW_ANSWER)
    if count < 2:
        return None

    if head in _HEAD_WORDS:
        return list(numbers[:count])
    elif head in _TAIL_WORDS:
        return list(numbers[-count:])
    elif head in _RELATIVE_NEXT_WORDS:
        start = offset
        if start == 0:
            start = count
        if start >= len(numbers):
            return []
        end = min(len(numbers), start + count)
        return list(numbers[start:end])
    return None


def mentions_slice(message: str) -> bool:
    """True when the message names a RUN of rows ("the first two", "last three", "next five").

    Needed separately from `slice_pick` because `classify` runs before any list
    is in hand. "first two" already reached `resolve` on the strength of the
    ordinal "first"; "last two" carries no ordinal at all, so without this it
    tripped the own-subject gate on "applications" and was routed as a fresh
    question.
    """
    if not message:
        return False
    message = _correct_typos(message)
    lowered = message.lower()
    return bool(_SLICE_RE.search(lowered)
                or _SLICE_TA_RE.search(message) or _SLICE_TA_RE.search(lowered)
                or _REMAINING_ROWS_RE.search(lowered) or _REMAINING_ROWS_RE.search(message)
                or _ALTERNATE_RE.search(lowered)
                or _EVEN_ROWS_RE.search(lowered) or _ODD_ROWS_RE.search(lowered)
                or ((_ALL_ROWS_RE.search(lowered) or _ALL_ROWS_RE.search(message))
                    and _wants_the_records(lowered))
                or _BARE_ALL_RE.match(lowered.strip()))


def mentions_ordinal(message: str) -> bool:
    """True when the message picks a row by position ("the 2nd one", "row 7").

    `_load_followup_context` uses this to prefer a stored *list* context over a
    more recent single-application one: after "show details for <A>" the officer
    who types "what about the 2nd one?" means the second row of the list they
    saw, not the file they just opened.
    """
    # `_correct_typos` first, to match `ordinal_pick`'s own check -- without
    # it, "remove the las one" (a dropped letter) passed `ordinal_pick`
    # (which does correct first) but failed `mentions_ordinal` (which did
    # not), so `classify()` and `resolve()` disagreed on the very same
    # message: classify() called it NONE and resolve() was never reached.
    return (ordinal_index(message) is not None
            or bool(_LAST_ONE_RE.search(_correct_typos(message or "").lower())))


def names_a_field(message: str) -> bool:
    """True when the follow-up names a record field / event it wants.

    "what is the area of the 2nd one?" does; a bare "what abt the 2nd one?"
    does not. `_apply_followup_resolution` in chatbot.py uses this to decide
    whether a positional follow-up should be rewritten into a plain
    "details of <num>" request or keep its field word for the field map.

    A bare cue-word substring match alone is not enough: "csc" is a genuine
    field cue (a row's submission channel is a real per-row field, "what is
    the channel of the 2nd one" should keep it) but it is ALSO how a channel
    is named in an ordinary listing IMPERATIVE -- "show applications from
    csc" carried no question at all, yet matched "csc" and was treated as if
    IT were the field question to re-ask for a different row. Same fragment/
    question-shape test `classify()`'s own cue branch uses for the identical
    failure mode.
    """
    if not message:
        return False
    message = _correct_typos(message)
    lowered = message.lower()
    if not any(_cue_present(cue, lowered) or _cue_present(cue, message) for cue in _SINGULAR_FIELD_CUES):
        return False
    words = message.split()
    # "show"/"list"/"give"/"display" are LISTING verbs, not field-lookup
    # ones -- "show applications from csc" is the imperative that names the
    # scope the classify()-side `_FRAGMENT_OPENERS` set exists to admit for
    # a genuine short field fragment ("show me the ward"), and admitting it
    # here too let this exact sentence back in through the opener clause
    # even after the length check correctly rejected its 4 words.
    _question_openers = _FRAGMENT_OPENERS - {"show", "give", "list", "and", "also"}
    return (len(words) <= _MAX_FRAGMENT_WORDS
            or (words and words[0].strip(".,!").lower() in _question_openers and len(words) <= 6))


def _looks_like_bare_field_followup(message: str) -> bool:
    """A short fragment that asks for a field / points back, without naming a
    subject of its own. Used only when a transfer-party context is in view, to
    rescue "what is their gender?" / "and the father's name?" -- which
    `classify` calls NONE because "their" is a plural pointer."""
    text = _correct_typos((message or "").strip())
    if not text or len(text.split()) > _MAX_FOLLOWUP_WORDS:
        return False
    if _has_own_subject(text.lower()):
        return False
    return (names_a_field(text)
            or bool(_BACKREF_RE.search(text.lower()))
            or bool(_PLURAL_BACKREF_RE.search(text.lower())))


# ── Reading one field down a listed column ──────────────────────────────────
# "their wards", "the status of each", "the CAN number column", "list the
# survey numbers" -- after a listing, a request to see ONE field for every row
# shown. Rendered by `_project_field_answer` in chatbot.py over exactly the
# carried rows, re-read under the officer's jurisdiction like every other list
# follow-up.
_PROJECT_FIELDS = (
    # Plural forms are listed explicitly, not relied on via substring
    # containment: `_needle_hit` matches ASCII needles on a real word
    # boundary (see its own docstring -- "applicant" contains "can", so a
    # bare substring match on "can" mistook every applicant-name question
    # for a CAN-number one), and a word boundary does not fall inside a
    # plural "wards"/"blocks" the way a substring check silently did.
    # The row's own identity column. Asking for it explicitly is unusual --
    # the row is normally already named by its own number -- but it is a
    # real field like any other ("the application number, survey number and
    # subdivision number of the second overdue visit" names it alongside two
    # ordinary data columns). Without an entry here, this one field alone
    # fell through every per-row projection path below and reached generic
    # intent routing instead, where the literal words "field visit" appended
    # by `_apply_followup_resolution` (see chatbot.py) matched the bare
    # `field_visits` LISTING intent and answered with the officer's whole
    # year of visits -- ignoring the picked row entirely.
    ("application_number", ("application number", "application no", "application numbers",
                            "app number", "app no", "விண்ணப்ப எண்", "விண்ணப்ப எண்கள்")),
    ("ward", ("ward", "wards", "வார்டு")),
    ("block", ("block", "blocks", "பிளாக்")),
    ("district", ("district", "districts", "மாவட்டம்")),
    ("taluk", ("taluk", "taluks", "தாலுகா")),
    ("town", ("town", "towns", "நகரம்")),
    ("status", ("status", "statuses", "நிலை")),
    ("stage", ("stage", "stages", "கட்டம்")),
    ("application_type", ("isd or nisd", "type", "types", "வகை")),
    ("survey_no", ("survey number", "survey no", "survey numbers", "survey",
                   "புல எண்", "சர்வே")),
    ("can_number", ("can number", "can numbers", "can no", "can", "கணக்கெண்")),
    ("submission_channel", ("submission channel", "channel", "channels", "வழி")),
    ("applicant_name", ("applicant name", "applicant", "applicants", "owner",
                        "owners", "names", "பெயர்கள்", "பெயர்களை", "விண்ணப்பதாரர்")),
    ("applicant_mobile", ("mobile", "phone", "contact number", "மொபைல்")),
    ("fee_amount", ("fee", "fees", "amount", "charge", "கட்டணம்", "கட்டணங்கள்",
                    "கட்டணங்களை", "கட்டணத்தை")),
    # Checked ahead of submission_date -- "last updated dates" contains the
    # generic "dates" needle below, which used to claim it for submission_date
    # instead (wrong field, silently) or, worse, let a bare "last updated
    # dates" (no "when") fall through to the single-application field lookup
    # and answer for just one of several rows on screen.
    ("last_updated_date", ("last updated", "last update", "last modified",
                           "modified date", "modified on", "updated on",
                           "last updated date", "last updated dates",
                           "update date", "update time",
                           "கடைசியாக புதுப்பிக்கப்பட்ட", "புதுப்பிக்கப்பட்ட தேதி")),
    ("submission_date", ("submission date", "submitted date", "filed date",
                         "applied date", "date filed", "date submitted",
                         "date", "dates", "submitted", "submission",
                         "சமர்ப்பித்த தேதி", "தேதி", "தேதிகள்", "தேதியை")),
    ("igrs_form6_number", ("igrs number", "igrs", "form 6", "form6")),
    ("subdivisions", ("sub-divisions", "sub divisions", "subdivisions",
                      "subdivision number", "sub division number", "sub-division number",
                      "subdivision", "sub division", "sub-division",
                      "உட்பிரிவுகள்", "உட்பிரிவு")),
)

# "along" ("along with district") -- see `field_projections`'s own use of
# this for why it gets the standard listing columns prepended instead of
# narrowing to just the named field(s), unlike every other trigger.
_ALONG_RE = re.compile(
    r"\balong\b|\badd(?:ing)?\b|\binclude\b|\bserth\w*\b|\bsethu\w*\b|\bcherthu\w*\b|சேர்|\badhuvodu\b|\badhu\s*udan\b"
    # "with district" / "with taluk too" (no "along") -- `_PROJECT_TRIGGER_RE`
    # already documents this as "the same column-add shorthand" as "along",
    # but only the trigger check read it that way; this branch, which decides
    # ADD-to-what's-shown vs NARROW-to-just-this-field, did not, so "with
    # taluk" after a listing replaced the whole table with a lone Taluk
    # column instead of adding one.
    r"|\bwith\s+(?:the\s+)?(?:district|taluk|town|ward|block)s?\b",
    re.IGNORECASE)

# The opposite request -- "not along ward", "without the status column",
# "exclude taluk", "hide the ward column", "remove stage" -- drop a column
# from what is on screen rather than add one. Checked as a WHOLE-message
# prefix pattern for "not along" (so "not along ward" isn't first read as an
# ordinary "along" inclusion, which is what "along" alone would match), and
# as bare trigger words otherwise. "remove"/"without" carry other meanings
# in an unrelated sentence, but `field_projections` only ever runs once
# `classify()` has already decided the turn is a follow-up over a carried
# list, so the blast radius is a listing already on screen, not a fresh
# question.
_EXCLUDE_TRIGGER_RE = re.compile(
    r"\bnot\s+along\b|\bnot\s+with\b|\bwithout\b|\bexclude\b|\bremove\b|\bhide\b|\bskip\b"
    r"|\bdrop\b|\bdelete\b"
    r"|\bexcept\b|\bapart\s+from\b|\bother\s+than\b|\bbut\s+not\b|\beverything\s+(?:but|except)\b|\ball\s+(?:but|except)\b"
    r"|\bnot\s+(?:the\s+)?(?=(?:first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th)?)\b)"
    r"|\bdon'?t\s+show\b|\bdo\s+not\s+show\b|\bno\s+need\s+(?:of|for)\b"
    # "no ward", "no status column", "not stage" -- a bare column name after no / not takes that column away
    r"|^\s*(?:no|not)\s+(?:the\s+)?(?=(?:ward|block|district|taluk|town|status|stage|type|survey|fee|name|applicant|"
    r"mobile|date|channel|can|patta|sub[\s-]?divisions?)s?\b)"
    # "display" is the same verb as "show" for this purpose -- "don't
    # display the second application" is exactly "don't show" it. Scoped to
    # the negated form specifically, not bare "display", which elsewhere
    # (`_PROJECT_TRIGGER_RE`'s absence of it, and every listing trigger that
    # already treats "display" as a synonym of "show") means the opposite:
    # an inclusion request.
    r"|\bdon'?t\s+display\b|\bdo\s+not\s+display\b"
    # Tanglish, as officers type it: "ward illama" (space) AND "wardilama" /
    # "adhuilama" (fused into one word, which is at least as common a way to
    # type it) -- \billama\w*\b needs a word boundary right before "illama",
    # which a fused compound never has ("adhuilama" has no boundary between
    # "adhu" and "illama"), so \w*illama\w*\b -- no leading boundary
    # required -- catches both shapes. "adhu illama" (space) is also spelled
    # out for "not along/without THAT [column]" specifically, the Tanglish
    # counterpart of "not with"/"without" rather than a per-field word.
    r"|\w*illama\w*\b|\bvenda\w*\b|\badhu\s*illama\b"
    r"|இல்லாமல்|வேண்டாம்",
    re.IGNORECASE,
)

# "show more applications" / "less kami" / "more kami" -- a bare, numberless
# request for a bigger or smaller result set. Scoped to a SHORT fragment
# (optionally with "show"/"applications"/"apps"/"kami"/"kaami"/"please"
# around the bare "more"/"less") so a real sentence that happens to contain
# either word ("show applications that took more than 30 days") is untouched
# -- that already has its own meaning and its own handler.
_VAGUE_COUNT_RE = re.compile(
    r"^(?:show\s+)?(?:me\s+)?(?:some\s+)?(?:more|less|fewer)"
    r"(?:\s+(?:applications?|apps?|files?|kami|kaami|please))*\s*\??$",
    re.IGNORECASE,
)

# Application number, survey number and sub-division number identify the ROW
# itself -- there is no other way to tell which application a line in the
# table is about. Asked to drop one of these, the honest answer is that it
# cannot be done, not a table that silently forgets to say which application
# is which.
_MANDATORY_FIELD_LABELS = (
    ("application number", ("application no", "app no", "application number",
                            "app number", "விண்ணப்ப எண்")),
    ("survey number", ("survey no", "survey number", "survey numbers",
                       "சர்வே எண்", "புல எண்")),
    ("sub-division number", ("sub division", "sub-division", "subdivision",
                             "sub divisions", "subdivisions", "உட்பிரிவு")),
)


def excluded_mandatory_field(message: str) -> Optional[str]:
    """The mandatory row-identity column the officer asked to drop, or None.

    Checked by the caller BEFORE `field_projections()` -- a refusal, not a
    silently-complied-with or silently-ignored request. See
    `_MANDATORY_FIELD_LABELS`.
    """
    if not message:
        return None
    message = _correct_typos(message)
    lowered = message.lower()
    if not _EXCLUDE_TRIGGER_RE.search(lowered):
        return None
    for label, needles in _MANDATORY_FIELD_LABELS:
        for n in needles:
            if _needle_hit(n, lowered, message):
                return label
    return None

# The columns `table_renderer.js` shows for an ordinary application listing
# (frontend/js/table_renderer.js's `engCols` for this shape), in that same
# order. "along with X" means "what I already had, plus X" -- reproducing
# this order on the backend's own field-projection table is what keeps that
# promise instead of replacing the wide table with a bare two-column one.
_STANDARD_LISTING_COLUMNS = (
    "application_type", "survey_no", "subdivisions", "status", "stage",
    "submission_date", "ward", "block",
)
# "show the full table again" / "show all columns" / "reset the columns" --
# back to this default set, with no field of its own to act as a trigger.
_COLUMN_RESET_RE = re.compile(
    r"\b(?:full|whole|complete|entire|original)\s+(?:table|format)\b"
    r"|\ball\s+columns?\b|\bevery\s+column\b|\breset\s+(?:the\s+)?columns?\b"
    r"|\bdefault\s+columns?\b|\ball\s+(?:the\s+)?fields?\b"
    # "restore the original format" right after a narrowed column view --
    # same shape as "show the full table again", just said with the word
    # "format" and a "restore" verb instead of "show"/"table". The trailing
    # noun is mandatory (unlike the optional qualifier before it): a bare
    # "restore" with no format/table/view/columns word must not match --
    # "restore the application to pending" is a (refused) mutation request,
    # not a display reset.
    r"|\brestore\b.{0,20}\b(?:original|previous|default\s+)?(?:format|table|view|columns?)\b",
    re.IGNORECASE)
_PROJECT_TRIGGER_RE = re.compile(
    r"\bcolumn\b|\bof each\b|\bfor each\b|\beach\s+(?:one|application|file|row)\b"
    r"|\bone by one\b|\btheir\b|\bevery\s+(?:one|application)\b"
    # "when were THEY last updated" / "when were they submitted" -- the subject
    # pronoun, not just the possessive "their". Missing this, "when were they
    # last updated" carried no recognized trigger at all and fell straight
    # through to the plain re-listing, the same table again, no date in sight.
    r"|\bthey\s+(?:last\s+)?(?:updated|submitted|filed|approved|rejected)\b"
    r"|\bwhen\s+(?:was|were|is|are)\s+(?:it|they|these|those)\b"
    r"|\blist\s+(?:out\s+|down\s+|me\s+)?(?:the\s+|all\s+)?(?:\w+\s+){0,2}\w+s\b"
    # "the CAN number of ALL the above application" / "of all of them" -- the
    # same per-row request as "their CAN numbers", just spelled with "all"
    # instead of a plural pronoun. Missing this, `field_projection()` found
    # the field ("can_number") but not the per-row trigger, so the message
    # fell to the generic aggregate branch, which cannot list a value per
    # application -- exactly the redundant-table / no-answer shape this
    # module exists to fix for the plainer phrasings.
    r"|\ball\s+of\s+them\b|\ball\s+(?:of\s+)?(?:the\s+)?above\b"
    # "application no with type" / "application number and status" -- naming
    # the row key explicitly alongside another field is the same per-row
    # request as "their type", just phrased as a column list instead of a
    # pronoun.
    r"|\b(?:application|app)\s*(?:no\.?|number)\s+(?:with|and)\b"
    # "show applications along district" -- Indian-English "along" for "along
    # with"/"including". Officer-typed shorthand for adding a column, not
    # naming a broader scope; see the ward/taluk/district access guard in
    # chatbot.py, which used to read the same word as a cross-jurisdiction
    # request and refuse it outright.
    # "adhuvodu" / "adhu udan" -- Tanglish for "along with that", the same
    # inclusion request as "along" in a different script. "add"/"include" are
    # the same ask in plainer English ("add the taluk", "include taluk") --
    # safe as a broad trigger for the same reason "only"/"just" are: it only
    # produces a result once an actual field needle is ALSO found below.
    r"|\balong\b|\badhuvodu\b|\badhu\s*udan\b|\badd(?:ing)?\b|\binclude\b|\balso\b"
    # "with district" (no "along") after a listing -- the same column-add
    # shorthand, just without the word "along" in front of it. Scoped to the
    # geography columns only: "with" alone is too common a word to trust as a
    # trigger ("application with status pending" is a filter, not a column
    # request), but "with district/taluk/town/ward/block" has no other
    # reading. Without this, "with district" over a 70-row list fell past
    # `field_for_each`'s MAX_PER_ROW_ANSWER cap and asked "which one do you
    # mean?" of a question that named no single application at all.
    r"|\bwith\s+(?:the\s+)?(?:district|taluk|town|ward|block)s?\b"
    # "only submitted date" / "submitted date only" / "just the status" --
    # `_APP_NO_ONLY_RE` below only ever covered this shape for the row key
    # itself ("application no only"); a bare "only <field>" for any OTHER
    # field matched no trigger at all here, so it never reached the
    # needle-matching loop and fell through to a fresh, generic listing
    # instead of narrowing to the one field asked for. Safe as a broad
    # trigger: it only produces a result once an actual field needle is
    # ALSO found below, same as every other trigger here.
    r"|\bonly\b|\bjust\b|\bmattum\b|\bmattuma\b"
    r"|ஒவ்வொன்றின்|அவற்றின்|மட்டும்"
    # "which district are these in?" / "what ward are they in?" -- a column of
    # the rows on screen asked as a question about "these".
    r"|\b(?:which|what)\s+\w+\s+(?:is|are)\s+(?:these|those|they|them)\b"
    r"|(?:இவை|அவை)\s+எந்த"
    # "ward details" / "block details" (+ Tanglish "sollu"): the column, not the
    # application card.
    r"|\b(?:ward|block|district|taluk|town)\s+details?\b"
    # Tanglish "their": "avatroda can number kaatu", "avangaloda names".
    r"|\bavatroda\b|\bavatrin\b|\bavaiyoda\b|\bavangaloda\b"
    # A plural field noun followed by the verb that asks for it: "blocks enna?",
    # "names kaatu", "பெயர்களை காட்டு".
    r"|\b(?:wards|blocks|districts|taluks|towns|statuses|applicants|names|mobiles|"
    r"channels|types|fees|dates|numbers)\s+(?:enna|sollu|sollunga|kaatu|kaattu|kaamii?)\b"
    r"|(?:பெயர்களை|எண்களை|வார்டுகளை|தொகுதிகளை)\s*(?:காட்டு|சொல்லு|சொல்லுங்கள்)"
    # "change the column order to district, taluk, ward" / "reorder to ..." /
    # "put district before ward" / "in that order" -- naming several fields
    # is itself the signal here, so a bare "reorder" trigger alone (with no
    # field named) is left to fall through same as any other trigger.
    r"|\breorder\b|\bre-order\b|\brearrange\b|\bchange\s+the\s+order\b|\bcolumn\s+order\b"
    r"|\bin\s+(?:that|this)\s+order\b|\bput\s+\w+\s+(?:before|after)\s+\w+\b",
    re.IGNORECASE,
)
# "reorder to district, taluk, ward" -- an explicit request to change which
# order the named columns appear in, not just add one. Distinguished from
# "along" (which only ever APPENDS) by these verbs.
_REORDER_RE = re.compile(
    r"\breorder\b|\bre-order\b|\brearrange\b|\bchange\s+the\s+order\b|\bcolumn\s+order\b"
    r"|\bin\s+(?:that|this)\s+order\b|\bput\s+\w+\s+(?:before|after)\s+\w+\b",
    re.IGNORECASE,
)

# "application no only" / "only the application number" -- explicitly asks
# for JUST the row key, no other column. A distinct signal from naming a
# field: `field_projections()` returns [] for this (not None, which means
# "not a projection follow-up at all"), so the answer is a one-column table
# instead of falling through to the generic aggregate/count branch.
_APP_NO_ONLY_RE = re.compile(
    r"\b(?:application|app)\s*(?:no\.?|number)\s+only\b"
    r"|\bonly\s+(?:the\s+)?(?:application|app)\s*(?:no\.?|number)\b",
    re.IGNORECASE,
)


# ── Several rows in view, and a question about one field of them ────────────
# "what is the applicant name?" after a two-row listing named a field, not a
# row, so `resolve()` refused it as ambiguous and asked which one was meant.
# Asking was right while the only alternative was PICKING one -- but picking is
# not the only alternative. The officer was shown N rows and the field is on
# record for each of them, so answering it for EVERY row invents no referent:
# it covers all of them. The clarification stays for a list too long to answer
# down (`MAX_PER_ROW_ANSWER`), where a wall of rows is worse than a question.
# Ten was too tight, and inconsistent with the sibling path: "their wards" goes
# through `field_projection`, which renders a column for every carried row with
# no ceiling at all, while the same question without the trigger word ("what is
# the applicant name?") came here and asked "which one do you mean?" over the
# same 20 rows. One officer, one list, two different answers depending on
# whether they said "their". A real queue runs to a couple of dozen files, so
# the ceiling is now above that rather than under it.
MAX_PER_ROW_ANSWER = 25

# "can you add district too" -- the bare "can" needle (for can_number) is a
# real word-boundary match on the MODAL verb here, not the Citizen Access
# Number. Stripped before the needle loop runs so a polite "can you ..." /
# "could you ..." opener never gets read as a CAN-number request.
_CAN_MODAL_RE = re.compile(r"\b(?:can|could)\s+(?:you|i|we)\b|\b(?:you|we|i)\s+can\b", re.IGNORECASE)


def _strip_can_modal(text: str) -> str:
    return _CAN_MODAL_RE.sub(" ", text)


def _needle_hit(needle: str, lowered: str, message: str) -> bool:
    """An ASCII needle matches on token boundaries, a Tamil one as a substring.

    `field_projection` can afford plain substrings because a trigger phrase has
    already claimed the turn; `field_for_each` has no such gate, and "can" sits
    inside "can you", "type" inside "typed". Tamil keeps the substring rule for
    the reason documented on _OWN_SUBJECT_RE: the virama is not a word
    character, so \b finds boundaries in the middle of words.
    """
    if needle.isascii():
        return bool(re.search(rf"\b{re.escape(needle)}\b", lowered))
    return needle in lowered or needle in message


def field_for_each(message: str) -> Optional[str]:
    """The row field a bare field question names, with no per-row trigger.

    The same field table `field_projection` reads, without its "of each" /
    "their" requirement -- used only once the context is known to hold SEVERAL
    rows, where a field question is per-row by definition.
    """
    if not message:
        return None
    message = _correct_typos(message)
    lowered = _strip_can_modal(message.lower())
    for key, needles in _PROJECT_FIELDS:
        for n in needles:
            if _needle_hit(n, lowered, message):
                return key
    return None


def fields_for_each(message: str) -> Optional[List[str]]:
    """Every row field a message names, with no per-row trigger required --
    the multi-field counterpart of `field_for_each` above, same no-trigger
    rule, same caller precondition (several/one SPECIFIC rows already in
    hand, so any field name left in the message is per-row by definition).

    Needed alongside the single-field `field_for_each`: "the survey number
    and subdivision number of the third row" names TWO fields of the one row
    an ordinal already picked, and `field_for_each` only ever returns the
    first field it finds -- it would have silently dropped "subdivision
    number" the same way `field_projection()` (the single-field sibling of
    `field_projections()`) used to for a carried list.
    """
    if not message:
        return None
    message = _correct_typos(message)
    lowered = _strip_can_modal(message.lower())
    hits: List[Tuple[int, str]] = []
    seen = set()
    for key, needles in _PROJECT_FIELDS:
        if key in seen:
            continue
        best = None
        for n in needles:
            if not _needle_hit(n, lowered, message):
                continue
            idx = lowered.find(n) if n.isascii() else (
                lowered.find(n) if n in lowered else message.find(n))
            if idx != -1 and (best is None or idx < best):
                best = idx
        if best is not None:
            hits.append((best, key))
            seen.add(key)
    if not hits:
        return None
    hits.sort()
    result = [key for _pos, key in hits]
    if "survey_no" in result and "subdivisions" not in result:
        result.insert(result.index("survey_no") + 1, "subdivisions")
    return result


# "details of both", "full record for each", "expand them". A details word asks
# for the RECORD, so it outranks a field word in the same breath: "applicant
# details like name" is answered with both files' details, which contain the
# name, rather than with the name alone.
_FULL_DETAILS_RE = re.compile(
    r"\bdetails?\b|\bfull\s+record\b|\bfull\s+info\w*\b"
    r"|\bmore\s+info\w*\b|\bcomplete\s+info\w*\b|\beverything\b"
    r"|\bexpand\b|\belaborate\b|\bvivaram\w*\b"
    r"|விவர",
    re.IGNORECASE,
)


_GEO_DETAILS_RE = re.compile(r"\b(?:ward|block|district|taluk|town)\s+details?\b", re.IGNORECASE)


def wants_full_details(message: str) -> bool:
    # "ward details" names a column of the listing, not the full record.
    text = _GEO_DETAILS_RE.sub(" ", _correct_typos(message or ""))
    return bool(_FULL_DETAILS_RE.search(text))


def field_projection(message: str) -> Optional[str]:
    """The single row field a 'show me X for each of them' follow-up asks for.

    Returns a canonical row key (see `_PROJECT_FIELDS`) or None. Needs BOTH a
    projection trigger ("of each", "their", "column", "list the …s") and a
    named field, so an ordinary listing request is not swept in.

    Matched on word boundaries via `_needle_hit()`, not a bare substring --
    "their applicant name" used to return `can_number`, because "applicant"
    contains "can" (ap-pli-CAN-t). A trigger phrase having already claimed
    the turn narrows WHETHER this fires, but does nothing to stop it picking
    the wrong field out of a message that legitimately names a different one.
    """
    if not message:
        return None
    message = _correct_typos(message)
    lowered = _strip_can_modal(message.lower())
    if not _PROJECT_TRIGGER_RE.search(lowered):
        return None
    for key, needles in _PROJECT_FIELDS:
        for n in needles:
            if _needle_hit(n, lowered, message):
                return key
    return None


def field_projections(message: str, along_base: Optional[List[str]] = None) -> Optional[List[str]]:
    """Every row field a per-row follow-up names, in the order named.

    "application no with type and status" asks for more than one column at
    once -- `field_projection()` above only ever returns the first field it
    finds, which was fine while every projection follow-up named exactly
    one. Returns:
      * None    -- this is not a per-row projection follow-up at all
      * []      -- it is one, but names no field beyond the row key itself
                   ("application no only" / "only the application number")
      * [k, …]  -- the fields named, in the order the officer typed them

    `along_base` is the column set an "along" trigger builds on -- the
    caller's own last answer, when it has one, instead of always the plain
    listing's columns. Without it, "along district" then "along taluk" each
    started fresh from the plain table and answered with district OR taluk,
    never both, even though "along" means "in addition to" and the officer
    had just been shown district a breath earlier.
    """
    if not message:
        return None
    message = _correct_typos(message)
    lowered = _strip_can_modal(message.lower())
    # "show the full table again" / "show all columns" / "reset the columns"
    # -- back to the plain listing's own column set, after a narrower
    # projection ("only application number", "along with ward") changed what
    # was on screen. Named no field of its own, so it matched no trigger
    # below at all and fell through every follow-up layer, all the way to
    # the LLM/agent fallback -- which, having nothing to look a "full table"
    # up in, improvised a jurisdiction refusal from unrelated ward numbers
    # still sitting in chat_history. Checked first since it needs no field
    # needle to recognise.
    if _COLUMN_RESET_RE.search(lowered):
        return list(_STANDARD_LISTING_COLUMNS)
    # Checked AFTER the field-needle scan below, not before: "only" is a
    # substring match with no look-ahead, so "show only application no AND
    # STATUS with SUBMITTED DATE" matched "only application no" on its own
    # and returned [] before the rest of the sentence was ever read --
    # dropping two fields the officer explicitly named. The shortcut only
    # applies when nothing else in the message named a field either.
    _app_no_only = bool(_APP_NO_ONLY_RE.search(lowered))
    _is_exclude = bool(_EXCLUDE_TRIGGER_RE.search(lowered))
    if _app_no_only and not _PROJECT_TRIGGER_RE.search(lowered):
        return []
    if not (_is_exclude or _PROJECT_TRIGGER_RE.search(lowered)):
        return None
    hits: List[Tuple[int, str]] = []
    seen = set()
    for key, needles in _PROJECT_FIELDS:
        if key in seen:
            continue
        best = None
        for n in needles:
            # Word-boundary, not a bare substring -- "applicant" contains
            # "can" (ap-pli-CAN-t), so "their applicant name and status"
            # used to also report a CAN number nobody asked for. `.find()`
            # here still needs a real index for ordering, so this locates
            # the SAME match `_needle_hit` just confirmed exists, rather
            # than re-deciding with a looser rule.
            if not _needle_hit(n, lowered, message):
                continue
            idx = lowered.find(n) if n.isascii() else (
                lowered.find(n) if n in lowered else message.find(n))
            if idx != -1 and (best is None or idx < best):
                best = idx
        if best is not None:
            hits.append((best, key))
            seen.add(key)
    hits.sort()
    if not hits:
        if _app_no_only:
            return []
        # The trigger matched ("their share") but no field this table knows
        # was named -- not the deliberate "app no only" case, just a field
        # this module has no answer for. None, so the caller moves on to
        # whatever else "their share" might be (an owner question, for
        # instance), instead of this claiming the turn and answering an
        # empty table.
        return None
    result = [key for _pos, key in hits]
    # The row key itself is always the listing's own anchor column, shown
    # whether or not it is named -- `_STANDARD_LISTING_COLUMNS` excludes it
    # for the same reason. Naming it explicitly ("application number and
    # subdivision number") narrows to the fields named BESIDE it, not to a
    # projection that would need it added. Stripped here rather than left out
    # of `_PROJECT_FIELDS` entirely: `fields_for_each()` (the per-ROW-pick
    # sibling of this function, used once an ordinal/slice has already
    # chosen ONE row) reads the same table and needs the recognised field, or
    # "the application number ... of the second overdue visit" matches no
    # field at all and falls through to generic intent routing instead of
    # picking that one row's own number.
    if "application_number" in result:
        result = [k for k in result if k != "application_number"]
    # A survey number on its own is ambiguous in this domain -- an ISD
    # application splits ONE survey number into several sub-divisions, so
    # "show application no with survey no" without also saying which
    # sub-division leaves out the part that actually identifies the row.
    # Paired automatically, right after survey_no, whenever survey_no is
    # named at all (alone, or combined with any other field) -- other
    # fields (mobile, fee, status, ...) are untouched, they stay exactly
    # what was asked for.
    if "survey_no" in result and "subdivisions" not in result:
        result.insert(result.index("survey_no") + 1, "subdivisions")
    # "not along ward" / "without the status column" / "exclude taluk" --
    # the opposite of "along": drop the named field(s) from what is already
    # on screen (or the plain listing, with no prior projection to build on)
    # instead of narrowing down to them. Caller checks `excluded_mandatory_
    # field()` first, so a mandatory column never reaches here to be dropped.
    if _is_exclude:
        base = along_base if along_base else _STANDARD_LISTING_COLUMNS
        return [k for k in base if k not in result]
    # "reorder to district, taluk, ward" / "put district before ward" --
    # changes the ORDER of columns already on screen, rather than adding one
    # ("along") or narrowing to just the named field(s) (every other
    # trigger). The named fields take the order they were typed in; any
    # other column already on screen that was not named keeps its old
    # relative position, appended after.
    if result and _REORDER_RE.search(lowered):
        base = along_base if along_base else _STANDARD_LISTING_COLUMNS
        return result + [k for k in base if k not in result]
    # "along with district" / "show all applications along district" --
    # Indian-English "along" means "in addition to", not "only". Every other
    # trigger phrasing ("their district", "district only") narrows the
    # answer to just the named field(s); "along" was answered the same way,
    # so a full listing followed by "along with district" replaced the
    # eight-column table the officer already had with a two-column one
    # (App No + District) instead of adding a column to what was there.
    if _ALONG_RE.search(lowered):
        base = along_base if along_base else _STANDARD_LISTING_COLUMNS
        # Only a field genuinely NOT already on screen is appended. A column
        # restated in a later "along" ("along with taluk" then "along with
        # ward too", and ward was already a standard column) used to be
        # stripped out of `base` and re-appended at the end just because it
        # also appeared in `result` -- so every earlier "along" addition
        # visibly shuffled position on the next one, even though nothing
        # about it had actually changed.
        result = list(base) + [k for k in result if k not in base]
    return result

# An explicit pointer back at ONE record. Present or not, the fragment still
# has to be a fragment -- this only raises confidence.
_BACKREF_RE = re.compile(
    r"\b(?:it|its|it's|the\s+same|that\s+one|this\s+one|the\s+same\s+application)\b"
    # "this week / this month / this year" is a period; "that is / that are" is a
    # relative clause ("applications that are overdue"). Neither points back.
    r"|\bthis\b(?!\s+(?:week|month|year|quarter|time|day|morning|afternoon|evening|weekend|fortnight))"
    r"|\bthat\b(?!\s+(?:is|are|was|were|has|have|had|will|can|could|should|would|need|needs)\b)"
    r"|\b(?:adhu|idhu|athu|ithu|adhan|adhoda|adha|indha|andha|antha|adhey)\b"
    r"|அது|அதன்|அதை|இந்த|அந்த|அதே",
    re.IGNORECASE,
)

_PLURAL_BACKREF_RE = re.compile(
    r"\b(?:they|them|their|these|those|both|those\s+applications|these\s+applications)\b|\ball\s+of\s+them\b"
    r"|\ball\s+(?:of\s+)?(?:the\s+)?above\b"
    r"|\b(?:application|app)\s*(?:no\.?|number)\s+only\b"
    r"|\bonly\s+(?:the\s+)?(?:application|app)\s*(?:no\.?|number)\b"
    r"|\b(?:application|app)\s*(?:no\.?|number)\s+(?:with|and)\b"
    r"|\b(?:avai|avatrai|avatrin|rendum|rendaiyum|adhunga)\b"
    r"|அவை|அவற்றை|அவற்றின்|அவற்றில்|அவற்றுள்|இரண்டும்|இரண்டையும்",
    re.IGNORECASE,
)

# "what is the CAN number of all the above application" is 10 words and is
# still entirely follow-up scaffolding ("what is the ... of all the above")
# wrapped around one field cue ("can number") and one back-reference ("all
# the above") -- an officer spelling the reference out in words rather than
# with a pronoun is not the "long sentence that happens to contain a cue"
# case this cap exists to catch. Raised from 9 to 12 for exactly that room;
# left well short of "no cap at all" so a genuinely long, self-contained
# question is still routed as one.
_MAX_FOLLOWUP_WORDS = 12
# How long a field-cue fragment can be before it needs a question shape too
# (see `classify`'s cue-word branch). "survey number please" (3 words) is
# still almost certainly about the file in view; "the survey team is on the
# mainland" (7 words, no question mark, no interrogative) is an unrelated
# sentence that happens to contain the word "survey". 5 words was still wide
# enough to swallow plenty of ordinary declarative sentences of that length
# -- "the taluk office called me" (5), "block party this weekend" (4), "the
# channel keeps buffering" (4), "district collector visited today" (4),
# "status update meeting at 5pm" (5) all read as a follow-up about a row in
# view and none of them are. Tightened to 3: every genuine bare fragment in
# this file's own test suite is 2 words or carries a "?", so nothing real is
# lost, and a 4+ word sentence almost always has a subject and a verb of its
# own by then.
_MAX_FRAGMENT_WORDS = 3
_FRAGMENT_OPENERS = frozenset({
    "what", "whats", "who", "whos", "when", "where", "how", "which", "why",
    "is", "was", "are", "does", "do", "did", "has", "have", "had",
    "can", "could", "would", "should", "will",
    "show", "give", "tell", "list", "and", "also", "its", "their",
})


_SORT_CUE_RE = re.compile(
    r"\b(?:sort(?:ed|ing)?|sotr|srot|order(?:ed)?|arrange(?:d)?|reverse)\b"
    r"|\b(?:newest|oldest|latest|earliest|recent|old|new)\s+(?:ones?\s+)?first\b"
    r"|\b(?:ascending|descending)\b|\bdate\s*wise\b|வரிசை|varisai",
    re.IGNORECASE)
_SORT_QUESTION_RE = re.compile(r"\b(?:which|what|how|when|who|is|are|does|do|why)\b", re.IGNORECASE)
_APP_NUMBER_WORD_RE = re.compile(r"\bapp(?:lication)?s?\s*(?:number|no\.?|id)\b", re.IGNORECASE)


_NAV_RE = re.compile(
    r"^(?:and\s+|then\s+|now\s+|ok\s+)*(?:the\s+)?(?P<d>next|following|previous|prev)"
    r"(?:\s+(?:one|application|app|row|file))?\s*[?.!]*$"
    r"|^(?P<ta>அடுத்த(?:து|\s+விண்ணப்பம்)|முந்தைய(?:து|\s+விண்ணப்பம்))\s*[?.!]*$"
    r"|^(?:and\s+)?adutha\s+(?:one|application|file)\b|^(?:and\s+)?munnadi\s+(?:one|application)\b",
    re.IGNORECASE)


def nav_direction(message: str) -> Optional[str]:
    """"the next one" / "previous one" / "அடுத்தது" -> "next" | "prev": a step along the
    list a row was just picked from."""
    m = _NAV_RE.match(_correct_typos((message or "").strip()))
    if not m:
        return None
    word = (m.group("d") or m.group("ta") or m.group(0)).lower()
    return "prev" if re.search(r"prev|munnadi|முந்தை", word) else "next"


def is_sort_fragment(message: str) -> bool:
    """"sort by date", "newest first", "date wise sort pannu" -- a request to
    re-order the list on screen, naming no subject of its own."""
    from backend.services.rag import extract_sort_order
    text = _correct_typos((message or "").strip())
    if not text or len(text.split()) > 9 or not _SORT_CUE_RE.search(text):
        return False
    if _SORT_QUESTION_RE.search(text) or re.search(r"\d{4}/\d{3,4}/\d{1,3}/\d+", text):
        return False
    if _OWN_SUBJECT_RE.search(_APP_NUMBER_WORD_RE.sub(" ", text)):
        return False
    return extract_sort_order(text) is not None


# "order columns as district, taluk, ward, block" / "show district first" /
# "put block before ward" -- a request to re-render the list on screen with a
# different column order, not a new question. `chatbot.py`'s
# `_requested_loc_column_order()` reads the actual order out of the message;
# this only needs to recognise the SHAPE so `classify()` treats it as a list
# follow-up instead of routing it as a fresh, number-less question (which
# asked for the application number the message never named).
_COLUMN_REORDER_TRIGGER_RE = re.compile(
    r"\border\w*\b|\bcolumn\w*\b|\bfirst\b|\blast\b|\bbefore\b|\bafter\b|\bthen\b|\brearrange\w*\b|\bsequence\b|\bsort\w*\s+column")
_LOC_COLUMN_WORD_RE = re.compile(r"\bblo?ck\b|\bward\b|\btown\b|\btaluk\w*\b|\bdistrict\b")


def is_column_reorder_fragment(message: str) -> bool:
    """A reorder FRAGMENT names no subject of its own ("show ward before
    block"). The trigger words here (first/last/before/after/then) are also
    some of the most ordinary words in English, so a fresh, fully-formed
    question that happens to carry one of them plus a ward/block number --
    "which applications are in ward 002 and block 005 before the deadline"
    -- matched the same shape and was read as a request to re-order columns.
    Guarded the same way `is_sort_fragment` beside it already is: a short cap
    (a real reorder request is a handful of words) and the own-subject test,
    which "ward 002" / "applications" / an explicit application number all
    trip.
    """
    text = (message or "").strip().lower()
    if not text or len(text.split()) > 9 or not _COLUMN_REORDER_TRIGGER_RE.search(text):
        return False
    if _OWN_SUBJECT_RE.search(text):
        return False
    hits = len(_LOC_COLUMN_WORD_RE.findall(text))
    if hits >= 2:
        return True
    # A single location word only resolves with "first"/"last" ("show
    # district first") -- "before"/"after"/"then" need a SECOND word to be
    # before/after/then relative to.
    return hits == 1 and bool(re.search(r"\bfirst\b|\blast\b", text))


# "what about this", "and that one", "field visit of this", "is it completed" --
# point back at ONE thing and name (almost) nothing else. Bare ones ask what the
# officer wants to know; the others carry a field of their own.
_BARE_DEICTIC_RE = re.compile(
    r"(?:and\s+|then\s+|so\s+|ok\s+)?(?:(?:what|how)\s+(?:about|abt)\s+)?(?:this|that|it)(?:\s+one)?"
    # "adhu"/"idhu" (dh) and "athu"/"ithu" (th) are both common Tanglish
    # romanisations of அது/இது -- "athu" alone fell through every branch of
    # classify() (it is in neither this regex nor _BACKREF_RE), so a bare
    # "athu" after a multi-application listing never triggered a follow-up
    # at all and fell straight to the LLM fallback.
    r"|(?:இது|அது|idhu|adhu|ithu|athu|idhuku|adhuku|ithuku|athuku)(?:\s+(?:பற்றி|pathi|enna|என்ன))?")
_DEICTIC_FIELD_RE = re.compile(
    r"(?:and\s+)?(?:(?:show|display|give|check)\s+(?:me\s+)?)?(?:the\s+)?(?:field\s+)?visit"
    r"(?:\s+(?:details?|status|info))?\s+(?:of|for|on)\s+(?:this|that|it)(?:\s+one)?"
    r"|is\s+(?:it|this|that)\s+(?:completed|done|finished|scheduled|visited|approved|rejected|pending)"
    r"|(?:has|was)\s+(?:it|this|that)\s+(?:been\s+)?(?:visited|inspected|completed|scheduled)")


# ── Negation in a sort request ──────────────────────────────────────────────
# "not descending" is ascending; "not by date, sort by survey number" is by
# survey number; "don't sort" / "undo the sort" is the original order;
# "reverse the order" flips whatever the list was last sorted by.
_SORT_RESET_RE = re.compile(
    r"\b(?:don'?t|dont|do\s+not|no|stop|remove|undo|cancel|clear|without|skip)\s+(?:the\s+|any\s+|that\s+)?"
    r"(?:sort(?:ing|ed)?|order(?:ing)?)\b(?!\s+by)|\bunsorted\b|\boriginal\s+order\b|\bdefault\s+order\b"
    r"|\bnormal\s+order\b|\bas\s+(?:it\s+was|before)\b", re.IGNORECASE)
_NEG_BY_RE = re.compile(
    r"\b(?:not|don'?t|dont|do\s+not)\s+(?:sort(?:ed)?\s+|order(?:ed)?\s+)?by\s+([a-z ]+?)"
    r"(?=\s*(?:,|;|\.|\bbut\b|\binstead\b|\bsort\b|\border\b|\bby\b)|$)", re.IGNORECASE)
_NOT_DESC_RE = re.compile(
    r"\bnot\s+(?:in\s+)?(?:a\s+)?(?:descending|desc|newest|latest|recent|highest|biggest|z\s*to\s*a)\b"
    r"(?:\s+(?:order|first))*", re.IGNORECASE)
_NOT_ASC_RE = re.compile(
    r"\bnot\s+(?:in\s+)?(?:an?\s+)?(?:ascending|asc|oldest|earliest|lowest|smallest|a\s*to\s*z)\b"
    r"(?:\s+(?:order|first))*", re.IGNORECASE)
_REVERSE_RE = re.compile(r"\breverse(?:d)?\b|\bflip\b|\binvert\b|\bopposite\s+(?:order|way|direction)\b", re.IGNORECASE)
_SORT_FIELD_WORDS = {"submission_date": "submission date", "application_number": "application number",
                     "status": "status", "application_type": "type", "priority": "priority",
                     "ward_number": "ward", "block_number": "block", "survey_no": "survey number",
                     "fee_amount": "fee", "applicant_name": "applicant name"}


def normalise_sort_negation(message: str, ctx: Optional["FollowupContext"] = None) -> Tuple[str, bool]:
    """(message with its sort negation resolved, reset?) -- the message unchanged when
    it carries none. `reset` means "back to the original order"."""
    t = (message or "").strip().lower()
    if not t or len(t.split()) > 14:
        return message, False
    m = _NEG_BY_RE.search(t)
    if m:
        rest = t[m.end():]
        if re.search(r"\b(?:sort(?:ed)?|order(?:ed)?)\s+by\b|\bby\b", rest):
            return rest.strip(" ,;.") or message, False     # "not by date, sort by survey number"
        return "sort by submission date ascending", True     # "don't sort by date"
    if _NOT_DESC_RE.search(t):
        return "sort " + _NOT_DESC_RE.sub(" ascending ", t).strip(), False
    if _NOT_ASC_RE.search(t):
        return "sort " + _NOT_ASC_RE.sub(" descending ", t).strip(), False
    if _REVERSE_RE.search(t) and len(t.split()) <= 6:
        filt = (ctx.filters if ctx else None) or {}
        field, cur = filt.get("sort_by") or "submission_date", filt.get("sort_dir") or "asc"
        return (f"sort by {_SORT_FIELD_WORDS.get(field, 'submission date')} "
                f"{'descending' if cur == 'asc' else 'ascending'}"), False
    if _SORT_RESET_RE.search(t):
        return "sort by submission date ascending", True
    return message, False


# ── Negated reference: "not this one", "the other one", "none of them" ──────
_NEG_REF_RE = re.compile(
    r"(?:no[,!.\s]+)?not\s+(?:this|that|it)(?:\s+one|\s+application)?"
    r"|wrong\s+one|(?:the\s+)?other\s+one|another\s+one|none\s+of\s+(?:them|these|those)|neither(?:\s+of\s+them)?"
    r"|other\s+than\s+(?:these|those|them|this|that)"
    r"|(?:இது|அது)\s+இல்லை|(?:adhu|idhu)\s+illa(?:i)?", re.IGNORECASE)


def is_negated_ref(message: str) -> bool:
    return bool(_NEG_REF_RE.fullmatch((message or "").strip().lower().strip(" ?.!")))



_WHAT_IS_IT_RE = re.compile(
    r"(?:what(?:'s|\s+is|s)|whats)\s+(?:it|this|that)(?:\s+one)?|(?:idhu|adhu)\s+enna|இது\s+என்ன|அது\s+என்ன")


def is_what_is_it(message: str) -> bool:
    """"what is it" -- the officer wants the record itself."""
    return bool(_WHAT_IS_IT_RE.fullmatch((message or "").strip().lower().strip(" ?.!")))


def is_bare_deictic(message: str) -> bool:
    return bool(_BARE_DEICTIC_RE.fullmatch((message or "").strip().lower().strip(" ?.!")))


def is_deictic_field(message: str) -> bool:
    return bool(_DEICTIC_FIELD_RE.fullmatch((message or "").strip().lower().strip(" ?.!")))


# bare "this"/"that" would also match "this list" / "that table", so they need a singular noun
_SINGLE_POINTER_RE = re.compile(
    r"\bits\b|\bit\b|\b(?:this|that)\s+(?:application|file|record|one)\b|\bthe\s+application(?:'s)?\b", re.IGNORECASE)
_MANY_POINTER_RE = re.compile(r"\b(?:both|all|them|their|these|those|each|every|they)\b", re.IGNORECASE)


def points_at_one(message: str) -> bool:
    """"its details" / "this application" point at ONE file; "both" / "their" at the set.
    Lets a handler over a carried set narrow to `current_application` (P3.3)."""
    m = message or ""
    return bool(_SINGLE_POINTER_RE.search(m)) and not _MANY_POINTER_RE.search(m)


# The turn's canonical server context (P3.3): set once per request by the orchestrator right after
# `_load_followup_context`, reset at entry, read by shared history fallbacks such as
# `unheld_qa.context_app`. A ContextVar, so concurrent requests never see each other's.
import contextvars as _cv
CANONICAL: "_cv.ContextVar[Optional[FollowupContext]]" = _cv.ContextVar("p33_canonical_context", default=None)


# P3.4 -- an EXPLICIT reference into the earlier comparison: "the first application from our earlier
# comparison", "the second one we compared earlier", "both applications from our previous comparison".
_HIST_SRC = (r"(?:(?:from|in|of)\s+(?:our|the|my|that)\s+(?:earlier|previous|last|prior|original|old(?:er)?)\s+"
             r"(?:comparison|pair|compare)"
             r"|(?:that\s+|which\s+)?we\s+compared\s+(?:earlier|before|previously|initially|first)"
             r"|(?:from|in)\s+(?:the\s+)?(?:earlier|previous)\s+(?:comparison|pair))")
_HIST_ONE_RE = re.compile(r"\b(?:the\s+)?(first|second|1st|2nd)\s+(?:application|one|file)\s+" + _HIST_SRC, re.IGNORECASE)
_HIST_BOTH_RE = re.compile(r"\b(?:both|the\s+two)(?:\s+(?:applications?|files|of\s+them))?\s+" + _HIST_SRC
                           + r"(?:\s+again)?", re.IGNORECASE)
_HIST_THIS_RE = re.compile(r"\b(?:this|that)(?:\s+(?:application|file|one))?\b(?!\s+we\b)|\bit\b", re.IGNORECASE)
_SHOW_LEAD_RE = re.compile(r"^\s*(?:please\s+)?(?:show|display|list|give|bring\s+up)\b", re.IGNORECASE)


def is_other_ref(message: str) -> bool:
    """"what about the other one?" -- by definition NOT the application already in view."""
    return bool(_PAIR_OTHER_RE.search((message or "").strip().rstrip(" ?.!")))


def has_historical_ref(message: str) -> bool:
    return bool(_HIST_ONE_RE.search(message or "") or _HIST_BOTH_RE.search(message or ""))


def historical_pair(ctx: Optional[FollowupContext]) -> Optional[List[str]]:
    """The earlier comparison a historical reference points into: the recorded `prior_pair`,
    else the pair still active. Never the client's history -- only server context."""
    if ctx is None:
        return None
    prior = list((ctx.filters or {}).get("prior_pair") or [])
    if _is_app_pair(prior):
        return prior
    active = list(ctx.active_applications or [])
    return active if _is_app_pair(active) else None


def rewrite_historical_refs(message: str, ctx: Optional[FollowupContext],
                            language: Optional[str] = "en") -> Tuple[str, Optional[str]]:
    """(message, None) unchanged when there is no explicit historical reference; (rewritten, None)
    with every reference replaced by the application number it names, in the officer's own order, so
    the ordinary explicit-ID path resolves and re-authorizes each one; or (message, question) when
    it cannot be settled safely: no earlier comparison, "this" with no current application, or three
    applications for a two-application comparison (never silently dropping one)."""
    text = message or ""
    ones, both = list(_HIST_ONE_RE.finditer(text)), _HIST_BOTH_RE.search(text)
    if not ones and not both:
        return text, None
    pair = historical_pair(ctx)
    if not pair:
        return text, _clarify(
            "There is no earlier comparison in this conversation to refer to. Give the application numbers.",
            "இந்த உரையாடலில் முந்தைய ஒப்பீடு இல்லை. விண்ணப்ப எண்களைத் தரவும்.", language)
    cur = getattr(ctx, "current_application", None)
    out = text
    for m in reversed(ones):                      # right to left, so earlier spans keep their offsets
        idx = 0 if m.group(1).lower() in ("first", "1st") else 1
        out = out[:m.start()] + pair[idx] + out[m.end():]
    rest = _HIST_BOTH_RE.sub(" ", out) if both else out
    rest_wo_ids = _APP_NUMBER_PATTERN_RE.sub(" ", rest)
    explicit = [n for n in _APP_NUMBER_PATTERN_RE.findall(text)]
    this_m = None if explicit else _HIST_THIS_RE.search(rest_wo_ids)
    if this_m and not cur:
        return text, _clarify("Which application do you mean by \"this\"? Give its number.",
                              "\"இது\" எந்த விண்ணப்பம்? அதன் எண்ணைத் தரவும்.", language)
    if both:
        other = explicit[0] if explicit else (cur if this_m else None)
        if other:
            return text, _clarify(
                f"I can compare two applications at a time. Compare {other} with which one from the earlier "
                f"comparison: {pair[0]} or {pair[1]}?",
                f"ஒரே நேரத்தில் இரண்டு விண்ணப்பங்களை மட்டுமே ஒப்பிட முடியும். {other}-ஐ {pair[0]} அல்லது "
                f"{pair[1]} -- எதனுடன் ஒப்பிட வேண்டும்?", language)
        if _SHOW_LEAD_RE.search(out) or not re.search(r"\bcompar|\bdifferen", out, re.IGNORECASE):
            return f"Compare {pair[0]} and {pair[1]}.", None
        out = out[:both.start()] + f"{pair[0]} and {pair[1]}" + out[both.end():]
    if this_m:
        m2 = _HIST_THIS_RE.search(out)            # "this application" -> the current application
        out = out[:m2.start()] + cur + out[m2.end():]
    return out, None


def canonical_tiebreak(app: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """A number a history fallback recovered, checked against this turn's canonical set.

    Inside a carried set of several: the focus wins, and with no focus nothing is chosen
    -> (None, candidates) so the caller asks. Outside it, or with no canonical context, the
    number stands. Never introduces a number of its own."""
    ctx = CANONICAL.get()
    nums = list(getattr(ctx, "application_numbers", None) or [])
    if app and len(nums) > 1 and app in nums:
        cur = getattr(ctx, "current_application", None)
        return (cur, []) if cur in nums else (None, nums)
    return app, []


def singular_target(message: str, ctx) -> Tuple[Optional[str], List[str]]:
    """Which ONE carried application a singular question means (P3.3).

    Returns (app, []) when it is settled -- an ordinal/position pick, else the canonical
    `current_application` -- and (None, candidates) when "its" points into a set of several with
    no focus among them, so the caller asks instead of answering for all. (None, []) when the
    question is not singular or nothing is carried. Pair membership is never changed here."""
    nums = list(getattr(ctx, "application_numbers", None) or [])
    if not nums or not points_at_one(message):
        return None, []
    if mentions_ordinal(message) or mentions_slice(message):
        pick = ordinal_pick(message, nums)
        if pick:
            return pick, []
    if len(nums) == 1:
        return nums[0], []
    cur = getattr(ctx, "current_application", None)
    if cur in nums:
        return cur, []
    return None, nums


def classify(message: str) -> str:
    """Which kind of implicit follow-up this message is, if any.

    Length is part of the test on purpose: a follow-up is a fragment. A long
    sentence that happens to contain "how many" is a question in its own right
    and must be routed normally.
    """
    text = _correct_typos((message or "").strip())
    if not text:
        return FOLLOWUP_NONE
    words = text.split()
    lowered = text.lower()

    # A message naming its OWN explicit application number is never a bare
    # fragment to be resolved against a DIFFERENT, earlier application --
    # whatever conversational filler surrounds it ("Goodbye, but first show
    # the status of 2026/0154/02/012766."). Without this, `resolve()` still
    # classified such a message as a follow-up kind below (nothing here
    # checked for the message's own explicit identifier outside the
    # comparison trigger and the long-message `_has_own_subject` branch),
    # and `_apply_followup_resolution()` rewrote the message with the STALE
    # context's application number, discarding the one the officer actually
    # typed. A single explicit number here means there is nothing left to
    # resolve -- the normal application gate (`resolve_application_reference`)
    # already uses it correctly on its own. Two explicit numbers are still
    # a comparison, handled by the trigger check right below.
    if len(_APP_NUMBER_PATTERN_RE.findall(text)) == 1:
        return FOLLOWUP_NONE

    # Comparative follow-up: "compare them", "compare it with the second application", "compare row 1 and 2"
    if len(words) <= 12 and _COMPARISON_TRIGGER_RE.search(lowered):
        app_nums_in_msg = _APP_NUMBER_PATTERN_RE.findall(text)
        if len(app_nums_in_msg) < 2:
            return FOLLOWUP_COMPARISON
    if len(words) > _MAX_FOLLOWUP_WORDS:
        # An ordinal/slice reference with no subject of its own ("the second
        # overdue visit") points at a carried row exactly as concretely as a
        # 3-word fragment does -- the words just went to naming several
        # fields instead ("the application number, survey number, and
        # subdivision number of the second overdue visit"). The flat word cap
        # exists to keep a long, SELF-CONTAINED question ("what is the first
        # application submitted this month under service code 0178?") from
        # being misread as a follow-up; it was never meant to catch a request
        # that still names no subject of its own just because it lists three
        # fields instead of one. Same exemption the own-subject gate already
        # grants further down, applied here too so a multi-field ordinal
        # follow-up is not dropped before any of that logic runs.
        if not ((mentions_ordinal(message) or mentions_slice(message)
                 or mentions_multi_ordinal(message))
                and not _has_own_subject(lowered)):
            return FOLLOWUP_NONE

    # A plural pointer back ("how many of them are ISD?") is a list question,
    # and a stored list answers it over exactly the rows the officer saw. It
    # only ever reaches the two LIST kinds below: a plural fragment is never
    # singular, so it can never turn a working answer into a clarification --
    # which was the reason this module used to hand the whole plural case to
    # `_rescope_list_followup`. That path stays the fallback, and still runs
    # whenever there is no stored context for `resolve()` to use; on its own it
    # folds the fragment into the PREVIOUS USER MESSAGE, so in a chain of
    # follow-ups ("what is the total fee?" then "how many of them are ISD?") it
    # merges with another fragment and the scope resets to the whole desk.
    plural = bool(_PLURAL_BACKREF_RE.search(lowered))

    from backend.services.rag import extract_row_selection as _ers
    if (_ers(text) and not plural
            and re.search(r"\b(?:isd|nisd)\b|\bapplications\b|\bapps\b", lowered)):
        return FOLLOWUP_NONE
    if nav_direction(text) or re.fullmatch(
            r"(?:and\s+|then\s+)?(?:the\s+)?(?:last|first|final)\s+(?:one|application|row|file)\s*[?.!]*", lowered.strip()):
        return FOLLOWUP_SINGULAR
    if is_sort_fragment(text):
        return FOLLOWUP_LIST_REFINE
    if is_column_reorder_fragment(text):
        return FOLLOWUP_LIST_REFINE
    if len(words) <= 8 and (is_bare_deictic(text) or is_deictic_field(text) or is_what_is_it(text)
                            or is_negated_ref(text)):
        return FOLLOWUP_SINGULAR
    if len(words) <= 8 and re.match(r"why\b.*\b(?:pending|delayed|late|overdue|stuck|not\s+approved)\b", lowered):
        return FOLLOWUP_SINGULAR
    # "from sro" / "from csc" is the same channel-scoping request as "only
    # sro" -- without "from" here it matched nothing in this block, fell
    # through every other check, and landed on FOLLOWUP_SINGULAR by default:
    # a bare channel fragment with a multi-row list in view read as "point at
    # ONE of these rows", and the officer was asked "which one do you mean?"
    # for a question that named a filter, not a row.
    if (len(words) <= 4 and re.match(r"(?:only|just|from)\b", lowered) or re.search(r"\b(?:only|mattum)$", lowered)) \
            and len(words) <= 4 and refinement(text)["submission_channel"]:
        return FOLLOWUP_LIST_REFINE
    _neg = negation_normalise(lowered)
    if _neg != lowered and len(words) <= 5 and re.search(r"\bnot\s+" + _NEG_WORD + r"\b", _neg):
        return FOLLOWUP_LIST_REFINE
    if len(words) <= 3 and re.fullmatch(r"(?:not|except)\s+" + _NEG_WORD + r"(?:\s+ones)?", lowered.strip(" ?.!")):
        return FOLLOWUP_LIST_REFINE
    # Every other branch here is guarded by word count -- this one was not,
    # and "from isd" / "from nisd" (meant for a short fragment like "from
    # isd?" continuing a channel-scoping idiom) also matches as a plain
    # substring inside a full, self-contained sentence: "no of applications
    # from isd and nisd" is a complete fresh question (it already has its
    # own subject, "applications from isd and nisd"), not a 2-word scope
    # fragment, but it was classified as FOLLOWUP_LIST_REFINE anyway and
    # answered as a narrowing of whatever list was last on screen --
    # "9 of those 47 are NISD", silently dropping the "isd and" half and
    # ignoring that the officer named no previous list at all. The docstring
    # above already states the design rule this enforces: "a follow-up is a
    # fragment... a long sentence... is a question in its own right."
    if len(words) <= 6 and _REFINE_RE.search(lowered):
        return FOLLOWUP_LIST_REFINE
    # A bare Tamil-script status / channel fragment ("ஒப்புதல் பெற்றவை", "குடிமக்கள் போர்டல்") narrows the
    # list exactly as "Approved" / "Citizen portal" do (Tamil is matched as substrings inside refinement()).
    if len(words) <= 4 and re.search(r"[஀-௿]", text) and not re.search(
            r"எத்தனை|எந்த|என்ன|ஏன்|எப்போ", text):
        _r = refinement(text)
        if _r["status"] or _r["submission_channel"]:
            return FOLLOWUP_LIST_REFINE
    # "remove row 2" / "exclude the first one" / "drop 2026/0154/28/001167" --
    # an exclude-trigger word PLUS a row reference (ordinal, a run of rows, or
    # an application number) asks to drop that row from the table, not to
    # pick it as the one thing to describe. Checked ahead of the ordinal /
    # slice branches just below, which otherwise read "remove row 2" as
    # exactly the same request as "row 2" alone and answered with that row's
    # own details -- describing the very row the officer asked to drop --
    # and ahead of the own-subject gate too, since an application number
    # inside the message ordinarily means a fresh question, which this is
    # not. Reuses FOLLOWUP_LIST_REFINE ("show only NISD") rather than a new
    # kind: dropping a row is the same shape of request as narrowing to
    # some -- both re-render the table over a different set of the carried
    # numbers -- so `resolve()` only needs to compute a different set to
    # keep, not a new code path to render it with.
    # Length-guarded for the same reason as the ordinal/slice branches below:
    # "excluding the first one, which applications are pending in ward 002"
    # is a fresh, self-contained question (it names its own subject) that
    # happens to open with an exclude word and an ordinal, not a request to
    # drop a row from a table already on screen.
    if len(words) <= 8 and _EXCLUDE_TRIGGER_RE.search(lowered) and (
            mentions_ordinal(message) or mentions_slice(message)
            or re.search(r"\d{4}/\d{3,4}/\d{1,3}/\d+", message or "")):
        return FOLLOWUP_LIST_REFINE
    # "the 2nd one" / "row 7" picks a row by position. Checked ahead of the
    # own-subject gate ("what about the first application" still means row 1)
    # but behind `_AGGREGATE_RE`, so "which is the first to be approved" stays
    # an aggregate question rather than "pick row 1".
    from backend.services.rag import extract_row_selection
    if ((mentions_ordinal(message) or extract_row_selection(message)) and not plural
            and not mentions_slice(message)
            and re.search(r"\b(?:isd|nisd)\b|\bapplications\b|\bapps\b", lowered)):
        return FOLLOWUP_NONE
    # Same trap as `_REFINE_RE` above: "first" / "second" / "the last two" is
    # exactly as ordinary a word in a long, self-contained question ("What is
    # the first application submitted this month under service code 0178?")
    # as it is in the short fragment this branch exists for ("what about the
    # first application" -- see the comment two blocks up). Length is the
    # only thing that tells them apart; an ordinal word alone is not enough.
    if len(words) <= 8 and mentions_ordinal(message) and not _AGGREGATE_RE.search(lowered):
        return FOLLOWUP_SINGULAR
    # A run of rows ("the last two") points back just as squarely as "the 2nd
    # one" does, and names no subject of its own. `resolve` turns it into the
    # rows; it is checked here only so the own-subject gate below cannot claim
    # it as a fresh question. Same length guard, same reason: "Show me the
    # last two applications approved by the Tahsildar this week" names its
    # own subject and must not be read as "point at the last two rows shown".
    if len(words) <= 8 and mentions_slice(message):
        return FOLLOWUP_SINGULAR
    # "show rows 4 to 8" / "rows 2 and 5" -- an EXPLICIT set of positions,
    # the same kind of back-reference as "the last two" just above but named
    # by number instead of an ordinal word, so neither `mentions_ordinal` nor
    # `mentions_slice` catches it. Without this, "show rows 4 to 8" matched
    # no branch here at all and fell to the own-subject gate below (it names
    # "rows", not "applications", so it would have survived that gate too,
    # but only by accident -- `resolve()` never got a chance to run in the
    # first place, since `classify()` returning FOLLOWUP_NONE short-circuits
    # it before any context is even loaded).
    if len(words) <= 8:
        from backend.services.rag import extract_row_selection as _ers_rows
        _rs = _ers_rows(message)
        if _rs and _rs[0] == "rows" and len(_rs[1]) > 1:
            return FOLLOWUP_SINGULAR
    # "not along application no" -- the own-subject gate below reads
    # "application no" as naming a fresh subject (the same test that lets a
    # genuine "how many ISD applications do I have" through), which would
    # otherwise drop this on the floor before `_scoped_list_answer` ever gets
    # to refuse it in words. Checked ahead of that gate for exactly this one
    # shape; every other exclusion ("not along ward") already survives it,
    # since "ward" alone names no subject of its own.
    if excluded_mandatory_field(message):
        return FOLLOWUP_LIST_AGGREGATE
    # "show more applications" / "less kami" -- see `_VAGUE_COUNT_RE`.
    if _VAGUE_COUNT_RE.match(lowered):
        return FOLLOWUP_LIST_AGGREGATE
    # "what date is it (today)?" -- idiomatic English for "what is today's
    # date", not a back-reference to a carried row. The bare pronoun "it" is
    # ordinarily exactly the signal that a field question ("what is ITS
    # ward") points at the application in view, which is what the own-subject
    # gate just below deliberately stands aside for -- but this is the one
    # idiom where "it" is a dummy subject ("it is raining") and not a
    # pronoun at all, so that gate must not treat it as a back-reference here.
    if re.search(r"\bwhat\s+date\s+is\s+it\b", lowered):
        return FOLLOWUP_NONE
    # "is it okay / allowed / possible to change the inspection date?" -- "it" is a
    # dummy subject here, not a pronoun for the row on screen.
    if re.search(r"^\s*(?:is|are)\s+it\s+(?:okay|ok|allowed|possible|permitted|fine|alright)\b", lowered):
        return FOLLOWUP_NONE
    # "who is this?" / "what is this?" -- an officer asking about the
    # ASSISTANT itself (the same question as "who are you?"), not about a
    # row on screen. "this" is exactly the pronoun `_BACKREF_RE` reads as
    # pointing at the application in view ("what is THIS application's
    # status"), and bare "who" is itself a singular-field cue, so together
    # they made a self-identity question read as a follow-up and gave the
    # "which one do you mean?" clarification instead of ever reaching
    # `chatbot._is_capability_question`. Scoped to the bare two/three-word
    # shape -- "what is this application" still means the row in view.
    if re.match(
        r"^(?:who|what)\s+(?:is\s+)?this\??$|^இது\s*(?:யார்|என்ன)\??$"
        r"|^(?:idhu|ithu)\s+(?:yaaru|enna)\??$",
        lowered.strip()
    ):
        return FOLLOWUP_NONE
    # "what are you saying?" -- questioning the assistant's own last reply.
    # "enna" (what) is a bare Tamil/Tanglish field cue on its own (it
    # resolves "பெயர் enna?"), so "enna solra" was read the same way "who is
    # this" was above.
    if re.match(
        r"^what\s+(?:are\s+you|r\s+u|are\s+u)\s+saying\??$"
        r"|^(?:nee\s+)?enna\s+(?:solra|sollura)\??$",
        lowered.strip()
    ):
        return FOLLOWUP_NONE
    # An own subject makes it a fresh question -- but only when it is not
    # merely a back-reference ("what is its ward" names "ward", not a
    # subject) OR a position into a carried list ("the second overdue
    # visit" points at a row exactly as concretely as "it" does). Without
    # the ordinal/slice exemption, "application"/"applications" naming the
    # ROW ("the application number ... of the second overdue visit",
    # "... for all three overdue visits") was read as naming a fresh
    # subject and the whole message was dropped as FOLLOWUP_NONE before the
    # ordinal/slice logic further down ever got a chance to resolve it --
    # not a multi-field-specific gap, the same trap for ANY ordinal/slice
    # follow-up that happens to also use the word "application(s)".
    if _has_own_subject(lowered) and not _BACKREF_RE.search(lowered) \
            and not plural and not mentions_ordinal(message) and not mentions_slice(message):
        return FOLLOWUP_NONE
    # "what does X mean" / "what is the meaning of X" -- a definition
    # question, not a count. Bare "mean" is in `_AGGREGATE_RE` for its
    # statistics sense ("the mean processing time"), which collided with
    # this far commoner shape: "what does a temporary subdivision number
    # mean" was read as an aggregate follow-up with no list to count, and
    # with no context in the conversation either, answered "I do not know
    # which set you mean" -- a clarification about a table, for a question
    # that named no table at all and was never about one.
    if re.search(r"\bwhat\s+(?:does|is|do)\b.{0,40}\bmean(?:s|ing)?\b"
                r"|\bmeaning\s+of\b", lowered):
        return FOLLOWUP_NONE
    # "what is A district" / "what is AN application" -- the indefinite
    # article asks for a DEFINITION of the word, not the value of that field
    # on the application in view ("what is ITS district" / "what is THE
    # district" / bare "district?" still reach the field-cue branch below
    # unchanged). Without this, "district" -- a real field AND an ordinary
    # glossary word -- matched `_SINGULAR_FIELD_CUES` as a bare substring and
    # a standalone definition question got answered with that application's
    # entire details card, for a question that named no application and
    # meant none.
    if re.search(r"\bwhat(?:'s|\s+is|\s+are)\s+(?:a|an)\s+\w", lowered):
        return FOLLOWUP_NONE
    if _AGGREGATE_RE.search(lowered):
        return FOLLOWUP_LIST_AGGREGATE
    # "their wards", "the status of each", "the CAN number column",
    # "application no only" (names no field at all -- the row key alone) --
    # one or more fields for every row shown. `field_projections()` (not the
    # older singular `field_projection()`) so the empty-list "app no only"
    # case is recognised too: `is not None` is deliberately not `bool(...)`,
    # since [] is falsy but still means "yes, a projection follow-up".
    # Same own-subject exemption as the cue-word branch below and
    # `wants_full_details` just past it: "other than the first application
    # what documents are missing in ward 002" names "documents", a real
    # per-row field, but it also names its own subject (an application, a
    # ward) and is a fresh question, not a bare "what documents?" pointing at
    # the row on screen.
    if field_projections(message) is not None and not (
            _has_own_subject(lowered) and not _BACKREF_RE.search(lowered)):
        return FOLLOWUP_LIST_AGGREGATE
    # "show their details", "show details", "full details" -- a request for the
    # RECORDS behind the rows on screen. `resolve` has had a branch for this
    # since "details of both", but it could never be reached: none of these
    # carries an aggregate word, an ordinal or a field cue, so classify called
    # them NONE and the turn fell through to a handler that had no application
    # number and asked for one. Nine of the ten ways an officer writes this
    # failed; the only one that worked did so by accident, because "can I get
    # the details" contains the field cue "can".
    #
    # Naming a subject still wins: "show details of 2026/0154/28/001167" and
    # "show details of my pending applications" are complete requests.
    if wants_full_details(text) and not _has_own_subject(lowered):
        return FOLLOWUP_LIST_AGGREGATE
    if plural:
        # Plural, but not list-shaped. Leave it where it has always been.
        return FOLLOWUP_NONE
    # A cue word is matched as a bare substring against the WHOLE message, with
    # no word-boundary and no question shape required -- right for the short
    # fragments this branch exists for ("survey number?", "status?"), wrong
    # for an ordinary sentence that happens to contain one of these common
    # nouns. "the survey team is on the mainland" is not a question about the
    # application in view, but "survey" is a bare cue, so it was read as one
    # and answered with a survey-number table for rows nobody asked about.
    # A genuine fragment is short, a question, or opens with an interrogative
    # / imperative -- an unrelated declarative sentence is none of those.
    #
    # `words[0]` is sliced from `text` (original case), but `_FRAGMENT_OPENERS`
    # is an all-lowercase set -- a naturally-capitalised sentence ("Show the
    # survey number and subdivision number of the second overdue visit.")
    # never matched it, only the un-capitalised "show the ..." did. A typed
    # interrogative happened to survive this anyway via the "?" branch just
    # before it ("What is the subdivision number ...?"), which is exactly why
    # this was invisible until an IMPERATIVE, multi-field, period-terminated
    # phrasing ("Show X and Y of the second overdue visit.") exposed it --
    # every other officer-typed sentence starting with a capital letter and
    # ending without "?" hits the same gap, not only the multi-field ones.
    if any(_cue_present(cue, lowered) for cue in _SINGULAR_FIELD_CUES):
        # The "?" and FRAGMENT_OPENERS disjuncts below carry no length cap of
        # their own, unlike every other branch in this function -- a genuine
        # multi-field imperative ("Show the survey number and subdivision
        # number of the second overdue visit.") can run past
        # `_MAX_FRAGMENT_WORDS`, so a bare word count was never going to be
        # the right fence here. But a long, fully-formed question that merely
        # ENDS in "?" and happens to contain a cue substring ("application",
        # "code", ...) is not that -- "What is the first application
        # submitted this month under service code 0178?" matched "code" and
        # the "?" disjunct and was read as a bare follow-up pointing at
        # whatever row was last on screen. The same own-subject-minus-
        # back-reference test `classify()` already applies two branches up
        # (for `wants_full_details`) tells the two apart: it is False for
        # "the second overdue visit" (no number, no "my", "this" excluded as
        # a period word) and True for a question that names "application" /
        # "ward 002" / etc. as a subject of its own, unless that naming is
        # itself a back-reference ("this application").
        if _has_own_subject(lowered) and not _BACKREF_RE.search(lowered):
            return FOLLOWUP_NONE
        if len(words) <= _MAX_FRAGMENT_WORDS:
            return FOLLOWUP_SINGULAR
        if _BACKREF_RE.search(lowered):
            return FOLLOWUP_SINGULAR
        if words and words[0].strip(".,!").lower() in _FRAGMENT_OPENERS and len(words) <= 6:
            return FOLLOWUP_SINGULAR
        return FOLLOWUP_NONE
    return FOLLOWUP_NONE


# Cues that say the follow-up is about the *field visit*, not the application.
# "when was it scheduled" is the case that used to answer with the submission
# date: the words "field visit" were in the previous turn, not this one.
_VISIT_CUE_RE = re.compile(
    r"\bschedul\w*\b|\bvisit\w*\b|\binspect\w*\b|\bsite\b"
    r"|\bkalam\b|\baaivu\b"
    r"|கள\s*ஆய்வு|திட்டமிட|ஆய்வு",
    re.IGNORECASE,
)


def asks_about_visit(message: str) -> bool:
    return bool(_VISIT_CUE_RE.search(_correct_typos(message or "")))


# Refinements a stored list can be narrowed by, read off the fragment itself.
_TYPE_WORDS = {"isd": "ISD", "nisd": "NISD"}
_STATUS_WORDS = {
    "approved": "approved", "rejected": "rejected", "pending": "pending",
    "in progress": "in_progress", "in-progress": "in_progress",
    # "under process" is how an officer says a file is still open; the register's coarse status calls it pending.
    "under process": "pending", "under processing": "pending", "in process": "pending",
    # "progres" (dropped trailing 's') should typo-correct to "progress" on
    # its own, but `_correct_typos` reads "progress" = "progres"+"s" as a
    # plural of "progres" (the same false-positive `_is_inflection` guard
    # documented for "typ"/"type") and refuses the correction, with no other
    # vocabulary word to fall back to -- so it stayed "in progres" verbatim,
    # named no status, and "how many are in progres" silently ignored the
    # filter. Listed here directly rather than loosening that guard, which
    # exists specifically to protect genuine plurals like "pattas".
    "in progres": "in_progress",
    "escalated": "escalated",
    # a carried list holds no rejected files, so a finished one is an approved one (stage COMPLETED)
    "completed": "approved",
}
# Tamil status words, matched as substrings (see _OWN_SUBJECT_RE for why).
_STATUS_WORDS_TA = {
    "அங்கீகரி": "approved", "நிராகரி": "rejected", "நிலுவை": "pending",
    # "ஒப்புதல் பெற்ற" is how an officer actually says "approved" -- the
    # attachment aliases already map ஒப்புத -> approved. Without it,
    # "எத்தனை ஒப்புதல் பெற்றவை?" ("how many are approved?") named no status,
    # so the scoped answer fell back to describing the rows and replied
    # "அந்த 2 விண்ணப்பங்களில் 2 நிலுவையில் உள்ளவை" -- how many are PENDING.
    "ஒப்புத": "approved", "ஏற்றுக்கொள்": "approved",
    "மறுக்கப்": "rejected", "நிராகரிக்கப்": "rejected",
    "செயல்பாட்டில்": "in_progress",
}

# The mutually-exclusive lifecycle states. A follow-up that names one of these
# while the carried listing is already filtered to a DIFFERENT one is a fresh
# question, not a refinement of the list (see `_carried_list_status`).
_TERMINAL_STATUSES = {"approved", "rejected", "pending", "in_progress",
                      "escalated"}


def _carried_list_status(context: "FollowupContext") -> Optional[str]:
    """The lifecycle state the carried listing was filtered to, if any.

    Read from `filters['status']` when the answer recorded it, else inferred
    from `query_type` ("Approved Applications", "Rejected Applications", ...).
    Returns None for an unfiltered or non-status listing ("All CSC
    Applications", "Overdue Applications", a month scope).
    """
    if not context:
        return None
    explicit = (context.filters or {}).get("status")
    if explicit in _TERMINAL_STATUSES:
        return explicit
    qt = (context.query_type or "").lower()
    # "Applications EXCLUDING rejected" (a negation follow-up's own label,
    # e.g. "show applications that are not rejected") names the status that
    # is NOT in the list, not the one it IS -- read the same way the
    # compound-label check below reads any other status word, this carried
    # "rejected" FORWARD as the positive filter on the next follow-up, so
    # "remove the status column" was quietly re-queried as rejected-only
    # and came back with none of the 105 rows the officer could see on
    # screen. There is no single positive status to report here; the
    # excluded one lives in `filters['excluded']` instead, which the
    # register-listing/negation layer already reads on its own.
    if "exclud" in qt:
        return None
    # A compound label ("Pending & In Progress & Escalated & Approved &
    # Rejected Applications", or any listing naming several statuses at
    # once, e.g. "Approved & Pending NISD applications") names MULTIPLE
    # statuses, not one -- picking the first phrase found treated "show all
    # applications" as carrying status=in_progress alone (the first phrase
    # this tuple happens to check), so a follow-up ("show their IGRS
    # number") was silently filtered down to the handful of in_progress
    # files and answered "None of those applications are available to read
    # right now" over a 70-row list the officer could see on screen. Count
    # every phrase this label names; a single hit is a real carried filter,
    # two or more means the listing was unfiltered (or filtered to several
    # statuses at once) and there is no ONE status to carry forward.
    found = [value for phrase, value in (
        ("in progress", "in_progress"), ("in-progress", "in_progress"),
        ("approved", "approved"), ("rejected", "rejected"),
        ("pending", "pending"), ("escalated", "escalated"))
        if phrase in qt]
    if len(set(found)) == 1:
        return found[0]
    return None


_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december")


def _carried_list_type(context: "FollowupContext") -> Optional[str]:
    """The application type ("ISD"/"NISD") the carried listing was
    filtered to, if any -- from `filters` or the `query_type`
    ("Pending ISD Applications"). None for a mixed-type listing."""
    if not context:
        return None
    explicit = ((context.filters or {}).get("application_type")
                or (context.filters or {}).get("type"))
    if explicit:
        return str(explicit).upper()
    qt = (context.query_type or "").lower()
    for w in ("nisd", "isd"):
        if re.search(rf"\b{w}\b", qt):
            return w.upper()
    return None


def _period_tokens(text: str) -> set:
    """Year and month names a string mentions -- {"2024", "june", ...}."""
    t = (text or "").lower()
    out = set(re.findall(r"\b20\d\d\b", t))
    out.update(m for m in _MONTHS if re.search(rf"\b{m}\b", t))
    return out


# Submission-channel words a follow-up can narrow by -- "how many of them are
# from CSC?", "show only the Sub-Registrar ones". The value matches
# `applications.submission_channel` as `can_channel()` derives it. Deliberately
# conservative: only the unambiguous phrases, checked longest-first so
# "sub registrar" wins before a bare "registrar" could. A bare "portal" or
# "camp" is left out -- both are too easily meant in another sense.
_CHANNEL_PHRASES = (
    ("sub-registrar", "sub_registrar"),
    ("sub registrar", "sub_registrar"),
    ("subregistrar", "sub_registrar"),
    ("sro", "sub_registrar"),
    ("common service centre", "CSC"),
    ("common service center", "CSC"),
    ("csc", "CSC"),
    ("citizen portal", "citizen"),
    ("citizen", "citizen"),
)

# Tamil-script channel names, matched as SUBSTRINGS (never with a word boundary -- the virama trap).
_CHANNEL_PHRASES_TA = (
    ("குடிமக்கள்", "citizen"), ("குடிமகன்", "citizen"), ("சிஎஸ்சி", "CSC"),
    ("பொது சேவை மையம்", "CSC"), ("சப் ரிஜிஸ்ட்ரார்", "sub_registrar"), ("சார்பதிவாளர்", "sub_registrar"),
)


# A negated status/type in a FOLLOW-UP fragment ("not approved", "except
# ISD", "other than rejected ones"). `Resolution.status` /
# `.application_type` are single values everywhere they are consumed
# (labels, `_carried_list_status`, the terminal-status guard in `resolve()`
# itself), so unlike the fresh-message fix in chatbot.py's
# `_explicit_status_request` / `_extract_app_types` -- which can safely
# return the concrete list of the other four statuses / other two types --
# widening this one to a list would ripple through every one of those
# call sites. The narrower, still-correct fix: a negated word names NO
# status/type at all here, so the field stays None and the fragment falls
# through to an unfiltered count/list over the carried rows, which is
# honest, rather than being read as literally naming the status it
# negated -- "not approved" was matching bare `\bapproved\b` and silently
# filtering the carried list DOWN to the approved rows, the literal
# opposite of the question.
_NEGATED_REFINEMENT_RE = re.compile(
    r"\b(?:not|except|excluding|other\s+than)\s+(?:the\s+)?\w+",
    re.IGNORECASE,
)


_NEG_WORD = r"(?:rejected|approved|completed|pending|in[\s-]?progress|escalated|nisd|isd)"
_NEG_VERB_RE = re.compile(
    rf"(?:\b(?:exclude|excluding|without|hide|skip|ignore|leave\s+out|remove|drop|except|other\s+than|apart\s+from|"
    rf"besides|minus|but\s+not|everything\s+but|all\s+but|anything\s+but|"
    rf"(?:don'?t|dont|do\s+not|never)\s+(?:show|list|display|include|give)(?:\s+me)?)"
    rf"|(?:^|[,;]\s*|\band\s+)no)\s+(?:the\s+|all\s+|any\s+)?({_NEG_WORD})\b(?!\s+(?:column|row))(?:\s+(?:ones?|please|pls))*"
    rf"(?P<chain>(?:\s*(?:,|and|or|nor|&)\s*(?:the\s+)?{_NEG_WORD}\b(?:\s+ones?)?)*)",
    re.IGNORECASE)
_NEG_SUFFIX_RE = re.compile(
    rf"\b({_NEG_WORD})\s+(?:ones?\s+)?(?:illama|illamal|vendam|venda|thavira|thavirthu|ozhichu)\b|({_NEG_WORD})\s*(?:இல்லாமல்|வேண்டாம்|தவிர)",
    re.IGNORECASE)


# "do not exclude rejected applications" / "include rejected applications
# too" / "add rejected back" -- the OPPOSITE of a negation: a status/type
# already being left out should be let back IN. Two bugs met here:
#   1. "do not exclude rejected" carries the substring "exclude rejected",
#      which `_NEG_VERB_RE` matched regardless of the "do not" in front of
#      it, so the double negative was read as the single negative it
#      contains -- "not rejected" -- the literal opposite of what was asked.
#   2. "include rejected too" has no negation cue AT ALL ("include" is not
#      in `_NEG_VERB_RE`), so it reached the caller's plain status-word scan
#      naming "rejected" as the ONLY status wanted, instead of a status
#      being added back to whatever was already shown.
# Both are rewritten to name every register status together ("pending
# approved rejected applications"): `_requested_status_filter_for_register`
# already collapses a request naming all three to "no filter" (the whole
# register), which is the correct effect of "un-excluding" one of them,
# without this layer needing to know exactly what else was excluded before.
_UNNEGATE_RE = re.compile(
    rf"(?:\b(?:do\s*n'?t|don'?t|do\s+not|never|stop|no\s+longer)\s+"
    rf"(?:exclude|excluding|hide|skip|ignore|leave\s+out|remove|drop|filter\s+out)"
    rf"|\b(?:include|add|bring\s+back|also\s+show|show\s+also))"
    rf"\s+(?:the\s+|all\s+|any\s+)?{_NEG_WORD}\b"
    rf"(?:\s+(?:ones?|too|also|back|again|any\s*more|anymore))*",
    re.IGNORECASE)


def negation_normalise(text: str) -> str:
    """"exclude rejected" / "rejected illama" -> "not rejected", the form the
    refinement rules already read."""
    text = _UNNEGATE_RE.sub(lambda m: "all pending approved rejected", text or "")
    # "other than ISD and NISD" excludes both: "not ISD and not NISD", never "not ISD and NISD"
    text = _NEG_VERB_RE.sub(
        lambda m: "not " + " and not ".join([m.group(1)] + re.findall(_NEG_WORD, m.group("chain") or "", re.IGNORECASE)),
        text or "")
    text = _NEG_SUFFIX_RE.sub(lambda m: f"not {m.group(1) or m.group(2)}", text)
    # "not approved ones please" -> "not approved": harmless trailing request words
    text = re.sub(rf"\b(not\s+{_NEG_WORD})(?:\s+(?:ones?|please|pls))+\b", r"\1", text, flags=re.IGNORECASE)
    # "show all except ISD" -> "not ISD": what is left is only filler around the negation
    return re.sub(rf"^\s*(?:please\s+)?(?:(?:show|list|give|display)\s+)?(?:me\s+)?(?:all|everything|anything)?\s*"
                  rf"(not\s+{_NEG_WORD})\s*[.!?]*\s*$", r"\1", text, flags=re.IGNORECASE)


def refinement(message: str) -> Dict[str, Optional[str]]:
    """The status / type / channel a refinement or aggregate names, if any.

    Token-based so "nisd" does not match inside a longer word, and NISD is
    checked before ISD because "nisd" contains "isd". `status_excluded` /
    `type_excluded` carry the NEGATED value ("not approved" -> "approved")
    so `_scoped_list_answer` can still compute an exact count ("of those 3,
    0 are not ISD" rather than "3 of those 3 are matching" -- a count of
    everything, mislabelled as an answer to a negated question).
    """
    lowered = negation_normalise(_correct_typos(message or "").lower())
    out: Dict[str, Optional[str]] = {
        "status": None, "application_type": None, "submission_channel": None,
        "status_excluded": None, "type_excluded": None}
    _negated = bool(_NEGATED_REFINEMENT_RE.search(lowered))
    for phrase, value in _STATUS_WORDS.items():
        if re.search(rf"\b{re.escape(phrase)}\b", lowered):
            if re.search(rf"\b(?:not|except|excluding|other\s+than)\s+(?:the\s+)?{re.escape(phrase)}\b", lowered):
                out["status_excluded"] = value
            else:
                out["status"] = value
            break
    if out["status"] is None and not _negated:
        for phrase, value in _STATUS_WORDS_TA.items():
            if phrase in lowered:
                out["status"] = value
                break
    for word in ("nisd", "isd"):
        if re.search(rf"\b{word}\b", lowered):
            if re.search(rf"\b(?:not|except|excluding|other\s+than)\s+(?:the\s+)?{word}\b", lowered):
                out["type_excluded"] = _TYPE_WORDS[word]
            else:
                out["application_type"] = _TYPE_WORDS[word]
            break
    for phrase, value in _CHANNEL_PHRASES:
        if re.search(rf"\b{re.escape(phrase)}\b", lowered):
            out["submission_channel"] = value
            break
    if out["submission_channel"] is None:
        for phrase, value in _CHANNEL_PHRASES_TA:
            if phrase in lowered:
                out["submission_channel"] = value
                break
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Resolution
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class Resolution:
    """What the follow-up turned out to refer to.

    Exactly one of these is true: `ambiguous` (ask, do not guess), `resolved`
    (act on it), or neither (not a follow-up -- route normally).
    """

    kind: str = FOLLOWUP_NONE
    application_number: Optional[str] = None
    application_numbers: List[str] = field(default_factory=list)
    entity: Optional[str] = None
    about_visit: bool = False
    status: Optional[str] = None
    application_type: Optional[str] = None
    submission_channel: Optional[str] = None
    status_excluded: Optional[str] = None
    type_excluded: Optional[str] = None
    per_row_field: Optional[str] = None
    full_details: bool = False
    rows_dropped: int = 0
    row_peek: bool = False
    vague_count: bool = False
    ambiguous: bool = False
    clarification: Optional[str] = None
    context: Optional[FollowupContext] = None

    # Phase 5 additions:
    is_comparison: bool = False
    comparison_targets: List[str] = field(default_factory=list)
    target_field: Optional[str] = None
    operation: Optional[str] = None

    # The ORIGINAL two-application pair, carried alongside a single-focus
    # pick ("the other one", "the first one", ...) so the turn after a
    # focus switch can still answer "both" / "compare them again" without
    # the pair ever having been narrowed to one. `application_numbers`
    # above stays the CURRENT focus set (one item for a single pick); this
    # is the pair that focus was picked FROM, regardless of how many of
    # them are the current focus.
    pair: List[str] = field(default_factory=list)

    @property
    def resolved(self) -> bool:
        return bool(not self.ambiguous and self.kind != FOLLOWUP_NONE)


def _clarify(text_en: str, text_ta: str, language: Optional[str]) -> str:
    """One short question, in the officer's language.

    A Tanglish turn gets Tamil, not English: everywhere else in the app
    `is_tamil = language in ("ta", "tanglish")`, so an English clarification
    landing beside a Tamil-script answer read as two different assistants.
    """
    return text_ta if language in ("ta", "tanglish") else text_en


# Intents whose message already names what it is about. A comparison names
# both of its sides ("pending versus approved"), a code lookup carries the
# code, a workload question is about the officer. None of these is ever a
# continuation, however short it is -- "average time to approve" is three
# words and a complete question.
SELF_CONTAINED_INTENTS = frozenset({
    "compare_applications", "service_code_lookup", "service_code_guide", "fee_lookup",
    "fv_change_date", "fv_scheduling_conflicts", "fv_reschedule_availability",
    "sub_registrar", "district_code", "jurisdiction_summary",
    "officer_workload", "officer_directory", "greeting", "farewell", "help",
    "can_number_info", "survey_detail", "rejection_info", "last_application",
})


# "last" with no fixed index -- used only inside `ordinal_pick`, which runs
# AFTER `classify` has already decided the message is a follow-up, so the bare
# "last" here cannot misfire on "last month".
_LAST_ORDINAL_RE = re.compile(r"\b(?:last|final)\b|கடைசி|kadaisi", re.IGNORECASE)


def ordinal_pick(message: str, numbers: List[str]) -> Optional[str]:
    """The row the officer named by position, or None if they named none.

    Row order is the order the officer was shown -- the carried numbers are
    stored in that order. Returns None when a position was named but points
    past the end of the list; `resolve()` turns that into a clarification.
    """
    if not numbers:
        return None
    msg = _correct_typos(message or "").lower()
    if _LAST_ONE_RE.search(msg) or _LAST_ORDINAL_RE.search(msg):
        return numbers[-1]
    idx = ordinal_index(message)
    if idx is not None and 1 <= idx <= len(numbers):
        return numbers[idx - 1]
    return None


# "Show only those with a subdivision recorded." / "Now show those without
# a recorded subdivision." -- a FILTER over the carried list by whether a
# per-row field is present, not a request about one specific application.
# Matched by shape (a listing verb + a plural/"those" pointer + a field cue +
# a with/without polarity cue), the same discipline every other fragment
# check in this module uses, so an ordinary declarative sentence that merely
# mentions "subdivision" is not swept up by this.
_PRESENCE_LISTING_RE = re.compile(
    r"\b(?:show|list|display|give|filter)\b.*\b(?:those|these|the\s+ones?|applications?|apps?)\b"
    # "(tell me) which [of them] have a field visit scheduled" over a carried
    # list -- no "show"/"applications" needed, since "which have" already
    # names the filter directly. Without this, a compound request ("...count
    # them, and tell me which have a field visit scheduled") answered this
    # clause with the generic ambiguous-singular clarification ("Which one do
    # you mean?") instead of filtering the 8 carried rows, because this verb
    # check failed before the field cue / polarity checks below ever ran.
    r"|\bwhich\s+(?:of\s+(?:them|these|those))?\s*(?:have|has)\b"
    # "Only those without a recorded subdivision." -- the exact natural
    # phrasing an officer uses to narrow a list already on screen, with no
    # listing verb at all ("only" already says "narrow what's shown", the
    # same way "show"/"list"/"give" do above). Without this, the whole
    # function returned None before the field-cue/polarity checks ever ran,
    # and the filter silently did nothing -- the list stayed unfiltered
    # with no indication the request was never applied.
    r"|\bonly\s+(?:those|these|the\s+ones?)\b",
    re.IGNORECASE)
_PRESENCE_FIELD_CUES = (
    ("subdivision", re.compile(r"\bsub[\s-]?divisions?\b", re.IGNORECASE)),
    ("field_visit_scheduled", re.compile(
        r"\b(?:a\s+)?(?:scheduled\s+(?:field\s+)?visit|field\s+visit\s+scheduled)\b", re.IGNORECASE)),
    ("workflow_remarks", re.compile(r"\b(?:workflow\s+)?remarks?\b", re.IGNORECASE)),
    ("payment", re.compile(r"\bpayment\b|\bchallan\b", re.IGNORECASE)),
)
_PRESENCE_NEG_RE = re.compile(
    r"\bwithout\b|\bno\s+recorded\b|\blacking\b|\bnot\s+(?:have|having|recorded)\b|"
    r"\bdon'?t\s+have\b|\bhaven'?t\s+(?:got|recorded)\b|\bnone\s+recorded\b|"
    # "which applications HAVE NO subdivision recorded" / "have no workflow
    # remarks" -- the standalone "which X have/has no Y [recorded]" shape
    # puts the field name BETWEEN "no" and "recorded" (or drops "recorded"
    # entirely, as "workflow remarks" already reads as a complete noun on
    # its own), so the exact-adjacency `\bno\s+recorded\b` above never
    # matched it. Bounded to a handful of words so "no" elsewhere in a long
    # sentence is not mistaken for this.
    r"\b(?:have|has)\s+no\b|\bwith\s+no\b",
    re.IGNORECASE)
_PRESENCE_POS_RE = re.compile(
    r"\bwith\b|\bhaving\b|\bthat\s+have\b|\bwhich\s+have\b|\bhas\s+a\b|\bhave\s+a\b|"
    # "which applications have payment information recorded" / "which
    # overdue visits have a subdivision recorded" -- checked only once
    # `_PRESENCE_NEG_RE` has already failed to match, so a bare "have"/"has"
    # here is never confused with "have NO X" or "don't have" -- those are
    # claimed by the negative pattern first.
    r"\bhave\b|\bhas\b", re.IGNORECASE)


def parse_field_presence_request(message: str) -> Optional[Tuple[str, bool]]:
    """(field_key, wants_present) for a "show only those with/without X
    recorded" style request, or None when this message is not that shape.

    `wants_present` is True for "with X" / "having X", False for "without
    X" / "not having X". The field itself must be one `postgres.
    get_field_presence` actually knows how to check -- naming any other
    field here is left unclaimed rather than guessed at.
    """
    msg = _correct_typos(message or "").lower()
    if not _PRESENCE_LISTING_RE.search(msg):
        return None
    field_key = None
    for key, pat in _PRESENCE_FIELD_CUES:
        if pat.search(msg):
            field_key = key
            break
    if not field_key:
        return None
    negated = bool(_PRESENCE_NEG_RE.search(msg))
    if not negated and not _PRESENCE_POS_RE.search(msg):
        return None
    return field_key, not negated


# "Which applications awaiting a visit have no subdivision recorded?" /
# "Which overdue visits have a subdivision recorded?" / "Which applications
# in ward 001 do not have a subdivision recorded?" -- the STANDALONE
# counterpart of `parse_field_presence_request`: the officer names the
# population directly ("which <population> have/has [no] <field>"), with no
# "those"/"these" pointer and no carried list required at all. Matched by
# the same shape discipline: a "which <scope> have/has" skeleton, one of the
# same known field cues, and a with/without polarity cue -- naming any other
# field, or a sentence that is not this skeleton, is left unclaimed.
_STANDALONE_PRESENCE_VERB_RE = re.compile(
    r"^\s*which\s+(?P<scope>.+?)\s+(?:do(?:es)?\s+not\s+have|don'?t\s+have|doesn'?t\s+have|"
    r"have|has|had)\b", re.IGNORECASE)
_SCOPE_AWAITING_RE = re.compile(r"\bawaiting\b", re.IGNORECASE)
_SCOPE_OVERDUE_RE = re.compile(r"\boverdue\b", re.IGNORECASE)
_SCOPE_VISIT_RE = re.compile(r"\bvisits?\b", re.IGNORECASE)


def parse_standalone_field_presence_request(message: str) -> Optional[Tuple[str, str, bool]]:
    """(scope_kind, field_key, wants_present) for a "which <population>
    have/has [no] <field> recorded" standalone request, or None.

    `scope_kind` is "awaiting_visit", "overdue_visit" or "register" (every
    other population -- the caller resolves ward/block from the message the
    same way an ordinary register listing does). Geography is deliberately
    NOT parsed here: `followup_context` has no DB access, and ward/block
    resolution already has one correct place to live (`chatbot._geo_scope`).
    """
    msg = _correct_typos(message or "")
    m = _STANDALONE_PRESENCE_VERB_RE.match(msg.strip())
    if m:
        scope_text = m.group("scope")
    elif _PRESENCE_LISTING_RE.search(msg.lower()) and re.search(r"\brecorded\b|\bscheduled\b", msg, re.IGNORECASE):
        # "Show applications for service code 0158 without a recorded
        # subdivision." -- the IMPERATIVE counterpart of "which ... have no
        # X": a fresh listing request (no carried list; Mode A owns that
        # case) that names its own field and polarity the same way, just
        # not phrased as a "which" question. `_PRESENCE_LISTING_RE` is the
        # same shape-check Mode A's `parse_field_presence_request` uses for
        # "show only those with/without X" -- the scope word itself (a
        # service code, a ward) is read by the caller from the message the
        # same way an ordinary register listing already does, so no scope
        # text is extracted here at all, so the scope-kind check below reads
        # the whole message instead ("show applications awaiting a visit
        # without a subdivision recorded" must still resolve to
        # "awaiting_visit", not fall back to "register").
        #
        # The "recorded"/"scheduled" requirement is load-bearing, not
        # decorative: every genuine field-presence phrasing says "... X
        # recorded" / "a scheduled field visit", but a column-SELECTION
        # request ("show applications ... with application number, status,
        # survey number, subdivision number, and submission date") also
        # trivially matches "show...applications" plus a bare "with" plus
        # the word "subdivision" -- and used to be misread as a presence
        # filter on an ordinary table-column request, answering a question
        # about which COLUMNS to show as if it asked which rows HAVE a
        # subdivision.
        scope_text = msg
    else:
        return None
    field_key = None
    for key, pat in _PRESENCE_FIELD_CUES:
        if pat.search(msg):
            field_key = key
            break
    if not field_key:
        return None
    negated = bool(_PRESENCE_NEG_RE.search(msg))
    if not negated and not _PRESENCE_POS_RE.search(msg):
        return None
    if _SCOPE_AWAITING_RE.search(scope_text) and _SCOPE_VISIT_RE.search(scope_text):
        scope_kind = "awaiting_visit"
    elif _SCOPE_OVERDUE_RE.search(scope_text) and _SCOPE_VISIT_RE.search(scope_text):
        scope_kind = "overdue_visit"
    else:
        scope_kind = "register"
    return scope_kind, field_key, not negated


def excluded_row_numbers(message: str, numbers: List[str]) -> Optional[List[str]]:
    """The carried rows a "remove row 2" / "exclude 2026/.../001167" style
    message asks to drop, or None if this message isn't one of those.

    Checked by `resolve()` against the exact `numbers` list the officer was
    shown, in that same order -- an application number that is not in the
    list, or an ordinal past the end of it, is simply not found here rather
    than guessed at; `classify()` has already confirmed the SHAPE of the
    request (an exclude-trigger word plus a row reference), this confirms
    which row(s) that reference actually names.
    """
    if not numbers or not _EXCLUDE_TRIGGER_RE.search(_correct_typos(message or "").lower()):
        return None
    named = [n for n in re.findall(r"\d{4}/\d{3,4}/\d{1,3}/\d+", message or "")
             if n in numbers]
    if named:
        return named
    run = slice_pick(message, numbers)
    if run:
        return run
    picked = ordinal_pick(message, numbers)
    if picked:
        return [picked]
    return None



def _resolve_comparison(message: str,
                        context: Optional[FollowupContext],
                        language: Optional[str] = "en") -> Optional[Resolution]:
    """Resolve comparative follow-up requests against structured context.

    e.g.
    - "Compare it with the second application"
    - "Compare row 1 and row 2"
    - "Compare the first and second application"
    - "Compare them" / "Compare both"
    - "Compare with 2026/0154/28/000002"
    """
    if context is None:
        return None

    lowered = _correct_typos(message or "").lower()
    if not _COMPARISON_TRIGGER_RE.search(lowered):
        return None

    active_apps: List[str] = list(context.active_applications or context.application_numbers or [])
    if not active_apps and context.filters and context.filters.get("list_numbers"):
        active_apps = list(context.filters["list_numbers"])

    cur_app = context.current_application or context.single_application
    app_no_matches = _APP_NUMBER_PATTERN_RE.findall(message or "")

    # Look for ordinals in the query
    ord_indices = []
    # Token-based ordinal scanning
    for token in re.findall(r"[a-zA-Z0-9஀-௿]+", lowered):
        idx = ordinal_index(token)
        if idx is not None and idx not in ord_indices:
            ord_indices.append(idx)
    # Also check "row N" or "வரிசை N"
    for m in re.finditer(r"(?:row|வரிசை)\s*(\d+)", lowered):
        r_num = int(m.group(1))
        if r_num not in ord_indices:
            ord_indices.append(r_num)

    has_pronoun = bool(_BACKREF_RE.search(lowered) or re.search(r"\b(?:it|that\s+one|this\s+one|adhu|athu)\b", lowered))

    # Sub-case A: Pronoun ("it") + Ordinal ("the second application")
    if has_pronoun and cur_app and ord_indices:
        target_idx = ord_indices[0]
        if 1 <= target_idx <= len(active_apps):
            target_app = active_apps[target_idx - 1]
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                application_numbers=[cur_app, target_app],
                comparison_targets=[cur_app, target_app],
                operation="compare",
                context=context,
            )
        else:
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                ambiguous=True,
                clarification=_clarify(
                    f"That list had {len(active_apps)} applications, so there is no number {target_idx}. Please specify a valid position.",
                    f"அந்தப் பட்டியலில் {len(active_apps)} விண்ணப்பங்கள் மட்டுமே இருந்தன; எனவே {target_idx}-ஆவது இல்லை. சரியான இடத்தைக் குறிப்பிடவும்.",
                    language,
                ),
                context=context,
            )

    # Sub-case B: Pronoun ("it") + Explicit Application Number
    if has_pronoun and cur_app and app_no_matches:
        target_app = app_no_matches[0].upper()
        return Resolution(
            kind=FOLLOWUP_COMPARISON,
            is_comparison=True,
            application_numbers=[cur_app, target_app],
            comparison_targets=[cur_app, target_app],
            operation="compare",
            context=context,
        )

    # Sub-case C: Two Ordinals ("compare row 1 and row 2" / "compare the first and second")
    if len(ord_indices) >= 2:
        idx1, idx2 = ord_indices[0], ord_indices[1]
        if 1 <= idx1 <= len(active_apps) and 1 <= idx2 <= len(active_apps):
            app1 = active_apps[idx1 - 1]
            app2 = active_apps[idx2 - 1]
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                application_numbers=[app1, app2],
                comparison_targets=[app1, app2],
                operation="compare",
                context=context,
            )
        else:
            bad = [i for i in (idx1, idx2) if not (1 <= i <= len(active_apps))]
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                ambiguous=True,
                clarification=_clarify(
                    f"That list had {len(active_apps)} applications, so position {bad[0]} does not exist. Please specify a position from 1 to {len(active_apps)}.",
                    f"அந்தப் பட்டியலில் {len(active_apps)} விண்ணப்பங்கள் மட்டுமே இருந்தன; எனவே {bad[0]}-ஆவது இடம் இல்லை. 1 முதல் {len(active_apps)} வரையிலான இடத்தைக் குறிப்பிடவும்.",
                    language,
                ),
                context=context,
            )

    # Sub-case D: "Compare them" / "compare both" / "இரண்டையும் ஒப்பிடு"
    if re.search(r"\b(?:them|both|these|those)\b|இரண்டையும்|rendaiyum", lowered):
        if len(active_apps) == 2:
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                application_numbers=active_apps[:2],
                comparison_targets=active_apps[:2],
                operation="compare",
                context=context,
            )
        elif len(active_apps) > 2:
            shown = ", ".join(active_apps[:3]) + ("…" if len(active_apps) > 3 else "")
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                ambiguous=True,
                clarification=_clarify(
                    f"That list contains {len(active_apps)} applications ({shown}). Which two would you like to compare? For example, 'the first and second'.",
                    f"அந்தப் பட்டியலில் {len(active_apps)} விண்ணப்பங்கள் உள்ளன ({shown}). எவற்றை ஒப்பிட விரும்புகிறீர்கள்? எ.கா. 'முதலாவதும் இரண்டாவதும்'.",
                    language,
                ),
                context=context,
            )
        else:
            return Resolution(
                kind=FOLLOWUP_COMPARISON,
                is_comparison=True,
                ambiguous=True,
                clarification=_clarify(
                    "Comparison requires at least two applications. Please provide the application numbers or ask for a list first.",
                    "ஒப்பீடு செய்ய குறைந்தது இரண்டு விண்ணப்பங்கள் தேவை. விண்ணப்ப எண்களை வழங்கவும் அல்லது பட்டியலைக் கேட்கவும்.",
                    language,
                ),
                context=context,
            )

    # Bare compare with 2 active apps
    if len(active_apps) == 2 and not ord_indices and not app_no_matches:
        return Resolution(
            kind=FOLLOWUP_COMPARISON,
            is_comparison=True,
            application_numbers=active_apps[:2],
            comparison_targets=active_apps[:2],
            operation="compare",
            context=context,
        )

    # More than 2 apps with ambiguous compare request
    if len(active_apps) > 2:
        shown = ", ".join(active_apps[:3]) + ("…" if len(active_apps) > 3 else "")
        return Resolution(
            kind=FOLLOWUP_COMPARISON,
            is_comparison=True,
            ambiguous=True,
            clarification=_clarify(
                f"Which applications would you like to compare from the {len(active_apps)} listed ({shown})? For example, 'compare the first and second'.",
                f"பட்டியலிடப்பட்ட {len(active_apps)} விண்ணப்பங்களில் எவற்றை ஒப்பிட விரும்புகிறீர்கள்? எ.கா. 'முதலாவதையும் இரண்டாவதையும் ஒப்பிடு'.",
                language,
            ),
            context=context,
        )

    return Resolution(
        kind=FOLLOWUP_COMPARISON,
        is_comparison=True,
        ambiguous=True,
        clarification=_clarify(
            "Which applications do you want to compare? Please specify two application numbers or positions.",
            "எந்த விண்ணப்பங்களை ஒப்பிட வேண்டும்? இரண்டு விண்ணப்ப எண்கள் அல்லது இடங்களைக் குறிப்பிடவும்.",
            language,
        ),
        context=context,
    )


# Pair-level references after a two-application comparison -- NOT "wrong
# one" / "not this one" / "none of them", which are genuine negations with
# nothing concrete to switch to (see `is_negated_ref` above). These
# patterns are narrow on purpose: they only ever fire below when the pair
# is already known (exactly two), so they resolve deterministically instead
# of asking a clarifying question the officer did not need to answer.
_PAIR_OTHER_RE = re.compile(
    r"^(?:and\s+|so\s+|now\s+|ok\s+|okay\s+)?what\s+about\s+(?:the\s+)?other\s+one"
    r"|^(?:the\s+)?other\s+one$|^another\s+one$"
    r"|^go\s+back\s+to\s+(?:the\s+)?other\s+one$"
    r"|மற்றது|இன்னொன்று", re.IGNORECASE)
_PAIR_LEAD = r"^(?:and\s+|so\s+|now\s+|ok\s+|okay\s+)?(?:please\s+)?(?:show\s+|switch\s+(?:back\s+)?to\s+)?(?:me\s+)?(?:only\s+)?"
_PAIR_FIRST_RE = re.compile(
    _PAIR_LEAD + r"(?:the\s+)?first\s+(?:one|application)$"
    r"|^switch\s+back\s+to\s+(?:the\s+)?first\s+one$", re.IGNORECASE)
_PAIR_SECOND_RE = re.compile(_PAIR_LEAD + r"(?:the\s+)?second\s+(?:one|application)$", re.IGNORECASE)
_PAIR_BOTH_RE = re.compile(
    r"^both(?:\s+of\s+them)?$"
    r"|^show\s+both(?:\s+applications?)?(?:\s+again)?(?:\s+in\s+one\s+comparison)?$"
    r"|^compare\s+them\s+again$"
    r"|^compare\s+(?:the\s+)?first\s+and\s+second(?:\s+applications?)?(?:\s+again)?$"
    r"|^display\s+(?:the\s+)?(?:two|both)(?:\s+applications?)?(?:\s+again)?$",
    re.IGNORECASE)
# "Which one was submitted first?" / "which one is older/newer?" / "which
# took longer?" over the pair -- a genuine superlative question, not a
# positional "the first one" and not a plural back-reference to whichever
# ONE application a prior pick narrowed to. Found live: without this,
# `resolve()`'s plain-backref narrowing (further below, meant for "was
# that the rejected one?" right after a single pick) treated "which one"
# as pointing at the single last-peeked application, answering a
# two-application question as if only one application existed at all.
# Routed the same way as `_PAIR_BOTH_RE` -- the ORIGINAL message (with the
# aspect word still in it) is what decides the verdict downstream, this
# resolver only has to recognise the SHAPE, never the specific aspect.
_PAIR_SUPERLATIVE_RE = re.compile(
    r"\bwhich\s+(?:one\s+)?(?:was|is|took|has)\b.{0,40}\b"
    r"(?:first|last|earliest|latest|oldest|newest|older|newer|longer|longest|faster|fastest|more|less|higher|lower)\b",
    re.IGNORECASE)
# "What is the difference in their stages?" / "how do they differ?" / "differences between them":
# a comparison of the pair, not a fresh question (it used to reach the LLM, which repeated the last answer).
_PAIR_DIFFERENCE_RE = re.compile(
    r"\bdifferen(?:ce|ces|t)\b.{0,40}\b(?:their|them|these|both|the\s+two)\b"
    r"|\bhow\s+(?:do|are)\s+(?:they|these|the\s+two)\s+differ(?:ent)?\b"
    r"|\b(?:their|the)\s+differences?\b", re.IGNORECASE)


def _resolve_pair_reference(message: str, context: Optional[FollowupContext],
                            language: Optional[str] = "en") -> Optional[Resolution]:
    """"What about the other one?" / "the first one" / "the second one" /
    "both (of them)" / "compare them again" / "show both again" / "switch
    back to the first one" / "go back to the other one" -- all resolved
    against the ORIGINAL two-application pair (`context.application_numbers`
    / `.active_applications`, synchronised by `__post_init__` and never
    narrowed by this function), never against whatever single application a
    PRIOR turn happened to focus on. Only acts when the pair is unambiguous
    (exactly two); with any other count it stands aside and the ordinary
    ambiguous paths elsewhere in `resolve()` still apply.

    A single pick ("the other one" / "the first one" / "the second one")
    uses `row_peek=True` the same way an ordinary ordinal pick over a list
    already does (see the "list in view" branch below) -- the PRIOR
    context (the pair) is carried to the next turn completely unchanged,
    with only a `last_peeked` breadcrumb added, so a later "both" / "show
    both again" / "compare them again" still has the full pair to restore,
    and a later "was that the rejected one?" / "what was the reason for
    that?" still resolves against the one just picked. This is what
    actually fixes the pair collapsing to a singleton: nothing here ever
    rewrites `application_numbers` down to one."""
    if context is None:
        return None
    # `active_applications` is the field meant to carry the pair across a
    # single-application follow-up ("what is its status?" narrows
    # `application_numbers` to just the one in view, by design --
    # `__post_init__`'s own comment calls `application_numbers` the
    # "legacy" field). Preferring it only when `application_numbers` has
    # genuinely lost the pair (not just reordered it) keeps every other
    # caller of this function, which already expects `application_numbers`
    # first, unaffected.
    pair: List[str] = list(context.application_numbers or [])
    if len(pair) != 2 and len(context.active_applications or []) == 2:
        pair = list(context.active_applications)
    text = (message or "").strip().rstrip(" ?.!")
    _prior = list((context.filters or {}).get("prior_pair") or [])
    if len(pair) != 2 and (_PAIR_BOTH_RE.search(text) or _PAIR_DIFFERENCE_RE.search(text)):
        pair = _prior   # explicit "both" only (P3.3)
    if len(pair) != 2 and _PAIR_OTHER_RE.search(text) and _is_app_pair(_prior):
        # P3.4: "the other one" after an UNRELATED application became current -- other than what?
        # The earlier pair is not in view any more; never silently pick from it.
        cur = context.current_application or context.single_application
        return Resolution(kind=FOLLOWUP_SINGULAR, ambiguous=True, context=context, clarification=_clarify(
            f"Which application do you mean? You are now on {cur}; the earlier comparison was "
            f"{_prior[0]} and {_prior[1]}. Give the number, or say for example \"the second application "
            f"from our earlier comparison\"." if cur else
            f"Which application do you mean? The earlier comparison was {_prior[0]} and {_prior[1]}.",
            f"எந்த விண்ணப்பம்? இப்போது {cur or '-'}; முந்தைய ஒப்பீடு {_prior[0]}, {_prior[1]}. எண்ணைத் தரவும்.",
            language))
    if len(pair) != 2:
        return None
    if _PAIR_BOTH_RE.search(text) or _PAIR_SUPERLATIVE_RE.search(text) or _PAIR_DIFFERENCE_RE.search(text):
        return Resolution(
            kind=FOLLOWUP_COMPARISON,
            is_comparison=True,
            entity=ENTITY_APPLICATION_LIST,
            application_numbers=list(pair),
            comparison_targets=list(pair),
            operation="compare",
            pair=list(pair),
            context=context,
        )
    pick = None
    if _PAIR_OTHER_RE.search(text):
        cur = context.current_application or context.single_application
        # Default to the SECOND-named application when nothing has been
        # singled out yet -- "the other one" right after a comparison means
        # "not the one named first", the natural reading with no focus
        # established either way.
        pick = pair[0] if cur == pair[1] else pair[1]
    elif _PAIR_FIRST_RE.search(text):
        pick = pair[0]
    elif _PAIR_SECOND_RE.search(text):
        pick = pair[1]
    if pick is None:
        return None
    return Resolution(
        kind=FOLLOWUP_LIST_FIELD,
        per_row_field=list(_STANDARD_LISTING_COLUMNS),
        application_number=pick,
        application_numbers=[pick],
        entity=ENTITY_APPLICATION_LIST,
        row_peek=True,
        pair=list(pair),
        context=context,
    )

def resolve(message: str,
            context: Optional[FollowupContext],
            language: Optional[str] = "en",
            officer_id: Optional[str] = None) -> Resolution:
    """Decide what a bare follow-up refers to, or that it is unanswerable.

    Called before intent routing, so the rest of the pipeline sees a question
    that names its own subject. Returns an unresolved `Resolution` for anything
    that is not a follow-up, which is the overwhelmingly common case.
    """
    # Zero-grant and expiration rules:
    if context is not None:
        if context.is_expired():
            return Resolution()
        if officer_id and not context.validate_officer(officer_id):
            return Resolution()

    # Check comparative follow-ups first
    comp_res = _resolve_comparison(message, context, language)
    if comp_res is not None:
        return comp_res
    other_res = _resolve_pair_reference(message, context, language)
    if other_res is not None:
        return other_res

    kind = classify(message)

    # A patta-transfer-party answer ("... new owner (transferee): X") leaves ONE
    # record in view, tagged with the side. A short field fragment after it --
    # "what is their gender?", "and the father's name?" -- reads as plural or
    # names no subject, so classify() calls it NONE. Keep it on that party.
    _tp_side = (context.filters or {}).get("transfer_party") if context else None
    if kind == FOLLOWUP_NONE and _tp_side and _looks_like_bare_field_followup(message):
        kind = FOLLOWUP_SINGULAR

    # A registration-detail answer leaves ONE record in view. A bare "where?" /
    # "and why?" after it carries no cue classify() knows, so it is NONE --
    # keep it on that deed.
    _reg_kind = (context.filters or {}).get("reg_detail") if context else None
    if kind == FOLLOWUP_NONE and _reg_kind and (
            _looks_like_bare_field_followup(message)
            or re.match(r"^(?:and\s+|so\s+|ok\s+|but\s+)?(?:the\s+)?"
                        r"(?:what\s+about\s+)?(when|where|why|what\s+date|"
                        r"which\s+date|which\s+place|எப்போ|எங்க|ஏன்|eppo|enga|yen)"
                        r"\w*\s*\??\s*$", (message or "").strip().lower())):
        kind = FOLLOWUP_SINGULAR

    if kind == FOLLOWUP_NONE:
        return Resolution()

    # "which field visit is oldest?" asked over an APPLICATION list names the
    # field-visit domain: it is not a superlative over the rows on screen. With a
    # visit table on screen (about_visit) it stays a follow-up on those rows.
    _low = (message or "").lower()
    if (context is not None and not (context.filters or {}).get("about_visit")
            and re.search(r"\bfield\s+visits?\b|\binspections?\b", _low)
            and re.search(r"\b(?:oldest|newest|latest|earliest|longest)\b", _low)
            and not _BACKREF_RE.search(_low)):
        return Resolution()

    if context is None:
        # Nothing to attach it to. This layer stands aside rather than asking:
        # the message may well be a complete question that simply reads like a
        # fragment ("what is the total fee?" is a fee query in its own right),
        # and the handlers below already ask for an application number when
        # they genuinely need one. Claiming ambiguity here turned working
        # questions into clarifications.
        return Resolution()

    if context.entity == ENTITY_SERVICE_CODE:
        # A service-code explanation ("what is isd?") leaves no application,
        # survey or list behind to resolve a field/ordinal follow-up against --
        # every branch below this point expects one of those three entities and
        # falls through to "which application do you mean?" for anything else,
        # which is a question about a record that was never shown. The
        # dedicated ENTITY_SERVICE_CODE check in chatbot.py's explain-routing
        # (ahead of the generic intent parser) already re-explains the same
        # code; standing aside here lets the message reach it unclaimed.
        return Resolution()

    if context.entity == ENTITY_APPLICATION_LIST and not context.application_numbers:
        # The previous answer was a listing that matched nothing. There is no
        # referent to carry, and reaching further back would attach the
        # follow-up to a scope the officer has left. Stand aside, exactly as
        # for no context at all.
        return Resolution()

    if is_negated_ref(message):
        neither = bool(re.search(r"none|neither", (message or "").lower()))
        if neither:
            return Resolution(kind=kind, ambiguous=True, context=context, clarification=_clarify(
                "Understood -- nothing selected. Give an application number, or ask for a list.",
                "சரி -- எதுவும் தேர்ந்தெடுக்கப்படவில்லை. விண்ணப்ப எண்ணைத் தரவும், அல்லது பட்டியலைக் கேளுங்கள்.",
                language))
        return Resolution(kind=kind, ambiguous=True, context=context, clarification=_clarify(
            "Understood, not that one. Which application do you mean? Give the number, or a position "
            "(the first, the 2nd, the last).",
            "சரி, அது இல்லை. எந்த விண்ணப்பம்? எண்ணை அல்லது இடத்தைத் (முதல், 2-வது, கடைசி) தரவும்.",
            language))
    about_visit = asks_about_visit(message) or (
        bool((context.filters or {}).get("about_visit")) and not names_a_field(message))
    refine = refinement(message)

    # "how many pending" after ONE application's details is a count over the
    # register, not a question about that application.
    if (kind == FOLLOWUP_LIST_AGGREGATE and context.entity == ENTITY_APPLICATION
            and re.search(r"\bhow\s+many\b|\bevlo\b|எத்தனை", (message or "").lower())
            and not re.search(r"\bdays?\b", (message or "").lower())
            and (refine["status"] or refine["application_type"] or refine["submission_channel"])
            and not _PLURAL_BACKREF_RE.search((message or "").lower())):
        return Resolution()

    # ── A contradicting-status aggregate is a fresh question ────────────────
    # "show my approved applications" -> "how many have been rejected?" asks
    # for a rejected count over the whole jurisdiction, not over the approved
    # rows -- scoping it there answers "none of those 52", which reads as "you
    # have no rejected applications" and is false. Stand aside so it routes as
    # its own question. Guarded tightly: only a bare aggregate (no plural
    # pointer -- "how many of THEM are rejected" is the officer pointing back
    # on purpose) that names a lifecycle state the carried listing is already
    # filtered AWAY from.
    _has_plural_ptr = bool(_PLURAL_BACKREF_RE.search(_correct_typos(message or "").lower()))
    if kind == FOLLOWUP_LIST_AGGREGATE and refine["status"] in _TERMINAL_STATUSES \
            and not _has_plural_ptr:
        carried = _carried_list_status(context)
        if carried and carried != refine["status"]:
            return Resolution()

    # Same reasoning for a contradicting TYPE, but only when the fragment ALSO
    # names a status -- then it routes fresh cleanly ("how many approved ISD
    # applications do I have?" -> "how many approved NISD?" -> the jurisdiction
    # NISD count). A bare "how many are ISD?" after an all-NISD list carries too
    # little to route fresh, so it is left to scope and answer the trivial
    # "none of those 50" instead of landing on the pending-ISD desk queue.
    if kind == FOLLOWUP_LIST_AGGREGATE and refine["application_type"] \
            and refine["status"] and not _has_plural_ptr:
        carried_t = _carried_list_type(context)
        if carried_t and carried_t != refine["application_type"]:
            return Resolution()

    # A bare aggregate that names a PERIOD the carried listing does not share is
    # a fresh count. "how many approved ISD applications do I have?" -> "how
    # many did I approve in 2024?" was scoped to the 2 ISD rows and answered
    # "2 of those 2 are approved". A period-scoped count is jurisdiction-wide.
    if kind == FOLLOWUP_LIST_AGGREGATE and not _has_plural_ptr:
        asked = _period_tokens(message)
        if asked and not (asked & _period_tokens(context.query_type or "")):
            return Resolution()

    # Carry the listing's own status filter forward when the follow-up does not
    # name one of its own. Without this, "show my rejected applications" ->
    # "their wards" re-queries with no status and `get_applications_by_numbers`
    # drops every row (rejected files stay out of an operational list unless
    # asked for), so the column answer comes back empty. Runs AFTER the
    # contradicting-status guard, which must see only what the message said.
    carried_status = _carried_list_status(context)
    if carried_status and not refine["status"]:
        refine["status"] = carried_status

    named_pos = ordinal_index(message)

    # ── One record in view ──────────────────────────────────────────────────
    single = context.single_application
    # A list of exactly one row IS one referent for a bare "this / that / what is it".
    if (not single and context.entity == ENTITY_APPLICATION_LIST and len(context.application_numbers) == 1
            and (is_bare_deictic(message) or is_deictic_field(message) or is_what_is_it(message))):
        single = context.application_numbers[0]
    if single and is_what_is_it(message):
        return Resolution(kind=kind, application_number=single, application_numbers=[single],
                          entity=ENTITY_APPLICATION, context=context)
    if single and is_bare_deictic(message):
        return Resolution(
            kind=kind, ambiguous=True, context=context,
            clarification=_clarify(
                f"What would you like to know about {single}? For example its status, field "
                f"visit, fee, documents or applicant.",
                f"{single} பற்றி என்ன தெரிய வேண்டும்? எடுத்துக்காட்டாக நிலை, கள ஆய்வு, "
                f"கட்டணம், ஆவணங்கள் அல்லது விண்ணப்பதாரர்.",
                language))
    # "the first overdue visit" / "the second overdue visit" after a SINGULAR
    # application answer that was ITSELF resolved from an ordinal against the
    # field-visit queue (e.g. the previous turn answered "the second overdue
    # visit") names a DIFFERENT row of that same queue, not the application
    # now in view. The `named_pos > 1` guard just below already refuses to
    # answer "the 3rd one" about a lone file -- but named_pos == 1 ("the
    # FIRST overdue visit") slipped straight past it and was silently
    # answered using whatever single application happened to be in view,
    # silently ignoring that the officer pointed at a different row.
    # Standing aside for ANY ordinal here (not just > 1) lets the message
    # reach `chatbot._maybe_resolve_fresh_visit_ordinal`, which re-queries
    # the queue and resolves the position correctly, the same path a
    # first-turn version of this exact question already uses.
    if single and mentions_ordinal(message) and asks_about_visit(message):
        return Resolution()
    if single:
        if named_pos is not None and named_pos > 1:
            # "the 3rd one" against a single-application context -- there is no
            # list here to index into. Ask rather than answer about the one
            # file that is in view.
            return Resolution(
                kind=kind, ambiguous=True, context=context,
                clarification=_clarify(
                    f"The previous answer was about a single application, so "
                    f"there is no number {named_pos}. Give the application "
                    f"number you mean.",
                    f"முந்தைய பதில் ஒரே ஒரு விண்ணப்பம் பற்றியது; எனவே "
                    f"{named_pos}-ஆவது இல்லை. நீங்கள் குறிப்பிடும் விண்ணப்ப "
                    f"எண்ணைத் தரவும்.",
                    language))
        _single_op = None
        _target_fld = None
        _low_msg = (message or "").lower()
        if about_visit or context.entity == ENTITY_FIELD_VISIT:
            if re.search(r"\b(?:when|date|eppo)\b|எப்போது|தேதி", _low_msg):
                _target_fld = "scheduled_date"
                _single_op = "field_visit_schedule"
            else:
                _single_op = "field_visit_details"
        elif re.search(r"\b(?:applicant\s*name|name|peyar)\b|பெயர்", _low_msg):
            _target_fld = "applicant_name"

        return Resolution(
            kind=kind,
            application_number=single,
            application_numbers=[single],
            # A list context (ENTITY_APPLICATION_LIST) that has narrowed to
            # ONE application via `current_application` (a pair-focus pick,
            # "the other one" / "the second one") must render through the
            # single-application pipeline, not the list renderer -- found
            # live: `_scoped_list_answer()` has no notion of
            # `FOLLOWUP_SINGULAR` at all, so "What is its status?" right
            # after such a pick answered with a bare list count instead of
            # the actual status. ENTITY_FIELD_VISIT (and a context that was
            # already ENTITY_APPLICATION) keep their own existing entity,
            # unaffected -- this narrows only the one case that was wrong.
            entity=(ENTITY_APPLICATION if context.entity == ENTITY_APPLICATION_LIST
                    else context.entity),
            # The previous answer was about the visit, or this question is.
            about_visit=about_visit or context.entity == ENTITY_FIELD_VISIT,
            status=refine["status"],
            application_type=refine["application_type"],
            submission_channel=refine["submission_channel"],
            status_excluded=refine.get("status_excluded"),
            type_excluded=refine.get("type_excluded"),
            target_field=_target_fld,
            operation=_single_op,
            context=context,
        )

    # ── A list in view ──────────────────────────────────────────────────────
    if context.entity == ENTITY_APPLICATION_LIST and context.application_numbers:
        numbers = context.application_numbers
        # "What about the second one?" (a bare ordinal peek, no field of its
        # own) deliberately leaves the carried TABLE unchanged -- see
        # `chatbot._followup_out_context`'s `row_peek` -- so "exclude the
        # second row" right after it still counts against that same table.
        # But a plain singular back-reference right after it ("Give ITS
        # application number...") is not another table operation; "its"
        # names the one row just peeked, and nothing remembered which row
        # that was, so the question answered over the WHOLE table instead
        # of the row the conversation was actually about. `last_peeked`
        # (set by that same `row_peek` path) is consulted ONLY when the
        # message is a bare backref with no ordinal/slice/plural of its
        # own -- an ordinal ("the third one now") still means a fresh pick
        # from the table, not the previously-peeked row.
        _lp = (context.filters or {}).get("last_peeked")
        if (_lp and _lp in numbers and _BACKREF_RE.search((message or "").lower())
                and not _PLURAL_BACKREF_RE.search((message or "").lower())
                and not mentions_ordinal(message) and not mentions_slice(message)):
            numbers = [_lp]
        # "show ITS details" over a carried set with no focus among it: the set is not "it" (P3.3)
        if len(numbers) > 1 and not about_visit and singular_target(message, context)[1]:
            return Resolution(kind=kind, ambiguous=True, context=context, clarification=_clarify(
                "That refers to one application, but " + str(len(numbers)) + " are in view: "
                + ", ".join(numbers[:5]) + ". Which one do you mean? Give the number, or a position (the first, the second).",
                "ஒரு விண்ணப்பத்தைக் குறிக்கிறது, ஆனால் " + str(len(numbers)) + " உள்ளன: "
                + ", ".join(numbers[:5]) + ". எந்த விண்ணப்பம்? எண்ணை அல்லது இடத்தைத் (முதல், 2-வது) தரவும்.",
                language))
        # A field-visit list is carried overdue-first (then awaiting, then
        # scheduled -- see `build_context`'s `fv_visit_plan` / `field_visits`
        # branches), so an ordinal naming "overdue" / "awaiting" lands in the
        # right SECTION only up to that section's own count -- past it, "the
        # ninth overdue visit" (3 overdue rows, 7 more awaiting behind them)
        # silently picked an AWAITING row and answered as if it were overdue.
        # Bounding to the recorded section count means an out-of-range
        # ordinal hits the ordinary "there is no number N" clarification
        # below instead of inventing an answer from the wrong section.
        if about_visit:
            _od_n = (context.filters or {}).get("fv_overdue_count")
            _aw_n = (context.filters or {}).get("fv_awaiting_count")
            _ml = (message or "").lower()
            if _od_n is not None and re.search(r"\boverdue\b", _ml) and not re.search(r"\bawaiting\b", _ml):
                numbers = numbers[:_od_n]
            elif _aw_n is not None and re.search(r"\bawaiting\b", _ml) and not re.search(r"\boverdue\b", _ml):
                numbers = numbers[(_od_n or 0):(_od_n or 0) + _aw_n]
        _dir = nav_direction(message)
        if _dir:
            _cur = (context.filters or {}).get("cursor")
            # If bare "next" is asked over an application table without an active single-card cursor:
            # advance the table pagination rather than picking row 1 as a single card!
            if not _cur and context.entity == ENTITY_APPLICATION_LIST and re.fullmatch(
                    r"^(?:and\s+|then\s+|now\s+|ok\s+)*(?:next|அடுத்தது)[?.!]*$",
                    (message or "").strip(), re.IGNORECASE):
                _offset = int((context.filters or {}).get("last_offset", 0))
                _pg_size = int((context.filters or {}).get("page_size", 5))
                _start = _offset if _offset > 0 else _pg_size
                _end = min(len(numbers), _start + _pg_size)
                if _start < len(numbers):
                    _next_slice = numbers[_start:_end]
                    if context.filters is not None:
                        context.filters["last_offset"] = _end
                        context.filters["page_size"] = _pg_size
                    return Resolution(
                        kind=FOLLOWUP_LIST_REFINE,
                        application_numbers=_next_slice,
                        entity=ENTITY_APPLICATION_LIST,
                        status=refine["status"],
                        application_type=refine["application_type"],
                        submission_channel=refine["submission_channel"],
                        status_excluded=refine.get("status_excluded"),
                        type_excluded=refine.get("type_excluded"),
                        context=context,
                    )
                else:
                    return Resolution(
                        kind=FOLLOWUP_LIST_REFINE,
                        ambiguous=False,
                        application_numbers=[],
                        context=context,
                        clarification=_clarify(
                            f"All {len(numbers)} applications in this list have already been shown. No further records remain.",
                            f"இந்தப் பட்டியலில் உள்ள அனைத்து {len(numbers)} விண்ணப்பங்களும் ஏற்கனவே காட்டப்பட்டுவிட்டன. கூடுதல் பதிவுகள் எதுவும் இல்லை.",
                            language))
            if _cur in numbers:
                _i = numbers.index(_cur) + (1 if _dir == "next" else -1)
            else:
                _i = 0 if _dir == "next" else -1
            if not 0 <= _i < len(numbers):
                return Resolution(
                    kind=FOLLOWUP_SINGULAR, ambiguous=True, context=context,
                    clarification=_clarify(
                        f"That was the {'last' if _dir == 'next' else 'first'} of the {len(numbers)} application(s) in the list.",
                        f"அது பட்டியலின் {len(numbers)} விண்ணப்பங்களில் {'கடைசி' if _dir == 'next' else 'முதல்'} விண்ணப்பம்.",
                        language))
            _nb = numbers[_i]
            return Resolution(kind=FOLLOWUP_SINGULAR, application_number=_nb, application_numbers=[_nb],
                              entity=ENTITY_APPLICATION, context=context)
        # "remove row 2" / "exclude 2026/.../001167" -- drop the named row(s)
        # and re-render the table over what is left, rather than describing
        # the dropped row (which is what the ordinal/slice branches just
        # below this would otherwise do with the same message). A request
        # that names a row not actually in the list (a stale application
        # number, an ordinal past the end) falls through unchanged rather
        # than silently doing nothing -- `excluded_row_numbers` only returns
        # rows it actually found.
        _dropped = excluded_row_numbers(message, numbers)
        if _dropped is not None:
            _kept = [n for n in numbers if n not in _dropped]
            return Resolution(
                kind=FOLLOWUP_LIST_REFINE,
                application_numbers=_kept,
                entity=ENTITY_APPLICATION_LIST,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                rows_dropped=len(_dropped),
                context=context,
            )
        # "show more applications" / "less kami" -- there is no default row
        # cap on any listing in this app, so the carried set already IS the
        # complete answer to "more"; "less" has nothing to narrow by either,
        # since no criterion was named. Both are answered by saying so, over
        # the same re-read rows -- never by guessing a number to cut to.
        if _VAGUE_COUNT_RE.match(_correct_typos(message or "").lower().strip()):
            return Resolution(
                kind=FOLLOWUP_LIST_AGGREGATE,
                application_numbers=list(numbers),
                entity=ENTITY_APPLICATION_LIST,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                vague_count=True,
                context=context,
            )
        # "show both", "the first two", "last three", "show only the first
        # five rows", "rows 4 to 8". A run of the rows on screen: neither a
        # count of them nor a question about one file. Checked ahead of
        # everything else in this branch because the cues overlap both --
        # "both" is an aggregate word, and "first two" carries the ordinal
        # "first", so without this the officer got a count for one and row 1
        # alone for the other.
        #
        # `full_details` is set ONLY when the message actually asks for the
        # records ("full details of the first two"/"give me both in full") --
        # `wants_full_details()` already exists for exactly this test. A bare
        # "show only the first five rows" names no such word: it means the
        # same TABLE, just capped to those rows, with whatever columns were
        # already on screen. Without this distinction every row-range request
        # was rewritten into "show details for A and B and C and D and E"
        # (chatbot._multi_details_message), which renders one full per-
        # application card per number through application_status -- and for
        # any number that is not ISD/NISD (`applications` only ever admits
        # 0153/0154), that handler cannot find it at all, so only the one
        # number that happened to resolve rendered anything.  A plain REFINE
        # resolution instead re-queries exactly these rows and renders them
        # as the same kind of table "remove row 2" / "only NISD" already
        # produce -- the architecture this project already has for a table
        # slice, not a new one.
        # "Show rows 4 to 8." / "rows 2 and 5" -- an EXPLICIT set of positions,
        # distinct from `slice_pick`'s "first N"/"last N" shape. Checked first
        # since it is the more specific pattern. Out of range is refused in
        # words (never clamped to a row that was not asked for): "rows 4 to
        # 20" over an 8-row list says so instead of silently returning rows
        # 4-8.
        from backend.services.rag import extract_row_selection as _extract_row_selection
        _explicit_rows = _extract_row_selection(message)
        if _explicit_rows and _explicit_rows[0] == "rows" and len(_explicit_rows[1]) > 1:
            _positions = _explicit_rows[1]
            _oor = [p for p in _positions if not (0 < p <= len(numbers))]
            if _oor:
                return Resolution(
                    kind=kind, ambiguous=True, context=context,
                    clarification=_clarify(
                        f"That answer listed only {len(numbers)} application(s), so "
                        f"row {_oor[0]} does not exist. Give a range within 1 to {len(numbers)}.",
                        f"அந்த பதிலில் {len(numbers)} விண்ணப்பங்கள் மட்டுமே இருந்தன; "
                        f"எனவே {_oor[0]}-ஆவது வரிசை இல்லை. 1 முதல் {len(numbers)} "
                        f"வரையிலான வரம்பைத் தரவும்.",
                        language))
            _picked_rows = [numbers[p - 1] for p in _positions]
            _rows_details = wants_full_details(message)
            return Resolution(
                kind=FOLLOWUP_LIST_FIELD if _rows_details else FOLLOWUP_LIST_REFINE,
                full_details=_rows_details,
                application_numbers=_picked_rows,
                entity=ENTITY_APPLICATION_LIST,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        _offset = int((context.filters or {}).get("last_offset", 0)) if context else 0
        _run = slice_pick(message, numbers, offset=_offset)
        if _run is not None:
            if len(_run) == 0:
                return Resolution(
                    kind=FOLLOWUP_LIST_REFINE,
                    ambiguous=False,
                    application_numbers=[],
                    context=context,
                    clarification=_clarify(
                        f"All {len(numbers)} applications in this list have already been shown. No further records remain.",
                        f"இந்தப் பட்டியலில் உள்ள அனைத்து {len(numbers)} விண்ணப்பங்களும் ஏற்கனவே காட்டப்பட்டுவிட்டன. கூடுதல் பதிவுகள் எதுவும் இல்லை.",
                        language))
            _run_details = wants_full_details(message)
            _new_offset = _offset + len(_run)
            if context and context.filters is not None:
                context.filters["last_offset"] = _new_offset
                context.filters["page_size"] = len(_run)
            return Resolution(
                kind=FOLLOWUP_LIST_FIELD if _run_details else FOLLOWUP_LIST_REFINE,
                full_details=_run_details,
                application_numbers=_run,
                entity=ENTITY_APPLICATION_LIST,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        # "even rows" / "odd rows" on a short list (2 rows: "even" is just
        # row 2) name exactly ONE row -- `slice_pick` correctly refuses to
        # call that a "run" (its own size floor), but nothing picked the
        # single row up either, and the message fell to the generic
        # ambiguous clarification for a request that named one row all
        # along. Treated the same as `ordinal_pick` finding a single row.
        if not _run:
            _alt_single = _alternate_row_pick(
                _correct_typos(message or "").lower(), numbers)
            if _alt_single and len(_alt_single) == 1:
                return Resolution(
                    kind=FOLLOWUP_SINGULAR,
                    application_number=_alt_single[0],
                    application_numbers=_alt_single,
                    entity=ENTITY_APPLICATION,
                    about_visit=about_visit,
                    status=refine["status"],
                    application_type=refine["application_type"],
                    submission_channel=refine["submission_channel"],
                    status_excluded=refine.get("status_excluded"),
                    type_excluded=refine.get("type_excluded"),
                    context=context,
                )
        # "details of both", "show me the full record for each of them". A
        # details request over the listed rows is neither a count nor a
        # question about one file, and it used to be read as the first of
        # those: "both" is an aggregate cue, so "give me the details of both"
        # was answered "2 of those 2 application(s) are pending" -- a count in
        # place of the records asked for. Checked ahead of the aggregate
        # branch, and only when no position was named ("details of the 2nd
        # one" still means row 2).
        # No upper bound. A cap here did not protect the officer from a wall of
        # text, it refused the question: "full details" over a 30-row list was
        # answered "too many to show in full at once", which is not an answer to
        # anything. The renderer already caps how many records it prints and
        # says how many there were, so the honest behaviour is to show the first
        # batch and name the remainder.
        if (wants_full_details(message) and named_pos is None
                and not ordinal_pick(message, numbers)
                and len(numbers) > 1):
            return Resolution(
                kind=FOLLOWUP_LIST_FIELD,
                full_details=True,
                application_numbers=list(numbers),
                entity=ENTITY_APPLICATION_LIST,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        if kind in (FOLLOWUP_LIST_AGGREGATE, FOLLOWUP_LIST_REFINE):
            _op = None
            _low_m = (message or "").lower()
            if re.search(r"\b(?:oldest|earliest|pazhaya|முந்தைய|பழைய)\b|மிகவும்\s+பழைய", _low_m):
                _op = "oldest"
            elif re.search(r"\b(?:newest|latest|most\s+recent|puthu|புதிய|பின்னைய)\b|மிகவும்\s+புதிய", _low_m):
                _op = "newest"
            return Resolution(
                kind=kind,
                application_numbers=list(numbers),
                entity=ENTITY_APPLICATION_LIST,
                about_visit=about_visit,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                operation=_op,
                context=context,
            )
        # "the 9th one" of a 2-row list -- a position that points past the end.
        # Say how many rows there actually were rather than silently falling
        # through to the generic "which one?" clarification.
        if named_pos is not None and named_pos > len(numbers):
            return Resolution(
                kind=kind, ambiguous=True, context=context,
                clarification=_clarify(
                    f"That answer listed only {len(numbers)} application(s), so "
                    f"there is no number {named_pos}. Give the application "
                    f"number you mean, or a position from 1 to {len(numbers)}.",
                    f"அந்தப் பதிலில் {len(numbers)} விண்ணப்பங்கள் மட்டுமே "
                    f"இருந்தன; எனவே {named_pos}-ஆவது இல்லை. விண்ணப்ப எண்ணை, "
                    f"அல்லது 1 முதல் {len(numbers)} வரையிலான இடத்தைத் தரவும்.",
                    language))
        # A singular question against a list of one is unambiguous; against
        # several it is not, and picking the first would be a guess.
        if len(numbers) == 1:
            # "application number of the first overdue visit" against a
            # ONE-row carried list named no ordinal position the row picker
            # below would ever see (there is nothing to pick between), so
            # this branch always used to return the plain ENTITY_APPLICATION
            # rewrite -- which every single-application handler can answer,
            # EXCEPT the one field that is the row's own identity. That field
            # has no per-field handler of its own (nobody normally asks for
            # the application number of an application already named by it),
            # so it fell through to generic intent routing and matched an
            # unrelated listing intent instead. Same fix as the N>1 branch
            # just below: when the message names `application_number` among
            # its fields, answer it the same per-row-projection way instead.
            #
            # Widened to EVERY recognised field when the context is about a
            # visit (`about_visit`): "survey number of the first overdue
            # visit" hits the identical trap for a different reason --
            # `_apply_followup_resolution` appends the literal words "field
            # visit" to a visit-scoped follow-up, and once that phrase is in
            # the rewritten message, generic intent routing matches the bare
            # `field_visits` LISTING intent before any per-application field
            # handler gets a look at it (`subdivision_qa` also declines a
            # bare "survey" cue on purpose, so nothing else catches it
            # either). A non-visit single-item follow-up is untouched --
            # those already have working per-field handlers of their own,
            # and routing every ordinary field through the generic
            # projection table here would be a much bigger behaviour change
            # than the bug being fixed.
            _row_fields_1 = fields_for_each(message)
            if _row_fields_1 and (about_visit or "application_number" in _row_fields_1):
                return Resolution(
                    kind=FOLLOWUP_LIST_FIELD,
                    per_row_field=_row_fields_1,
                    application_number=numbers[0],
                    application_numbers=[numbers[0]],
                    entity=ENTITY_APPLICATION_LIST,
                    about_visit=about_visit,
                    status=refine["status"],
                    application_type=refine["application_type"],
                    submission_channel=refine["submission_channel"],
                    status_excluded=refine.get("status_excluded"),
                    type_excluded=refine.get("type_excluded"),
                    row_peek=True,
                    context=context,
                )
            return Resolution(
                kind=FOLLOWUP_SINGULAR,
                application_number=numbers[0],
                application_numbers=list(numbers),
                entity=ENTITY_APPLICATION,
                about_visit=about_visit,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        # "the first, second and third overdue visits" / "the first and
        # fourth pending visits" -- several EXPLICIT positions in one
        # request, not a contiguous run (`slice_pick`, "the first two") and
        # not one position (`ordinal_pick`). Checked ahead of both: a message
        # naming 2+ distinct ordinals is never ambiguous about how many rows
        # it means, which `ordinal_pick` alone would answer wrong (it finds
        # only the FIRST ordinal word and silently drops the rest).
        _multi = multi_ordinal_pick(message, numbers)
        if _multi is not None:
            _multi_picked, _multi_indices = _multi
            if len(_multi_picked) != len(_multi_indices):
                _bad = [i for i in _multi_indices if not (1 <= i <= len(numbers))]
                return Resolution(
                    kind=kind, ambiguous=True, context=context,
                    clarification=_clarify(
                        f"That answer listed only {len(numbers)} application(s), so "
                        f"there is no number {', '.join(str(i) for i in _bad)}. Give "
                        f"the application numbers you mean, or positions from 1 to "
                        f"{len(numbers)}.",
                        f"அந்தப் பதிலில் {len(numbers)} விண்ணப்பங்கள் மட்டுமே "
                        f"இருந்தன; எனவே {', '.join(str(i) for i in _bad)}-ஆவது "
                        f"இல்லை. விண்ணப்ப எண்களை, அல்லது 1 முதல் {len(numbers)} "
                        f"வரையிலான இடங்களைத் தரவும்.",
                        language))
            _multi_fields = fields_for_each(message)
            return Resolution(
                kind=FOLLOWUP_LIST_FIELD if _multi_fields else FOLLOWUP_LIST_REFINE,
                per_row_field=_multi_fields,
                application_numbers=_multi_picked,
                entity=ENTITY_APPLICATION_LIST,
                about_visit=about_visit,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        picked = ordinal_pick(message, numbers)
        if picked:
            # "What is the subdivision number in the second row?" / "Give me
            # the survey number and subdivision number of the third row." --
            # the ordinal names WHICH row, but the question is about one or
            # more FIELDS of it, not the whole record. Answered as a per-row
            # projection scoped to that single picked row, the same
            # `_project_field_answer` rendering "their wards" already uses
            # for every carried row -- so the answer is a cell/short row, not
            # a promotion to the single-application details card. Without
            # this, every ordinal-plus-field question fell straight to
            # FOLLOWUP_SINGULAR below and was rewritten into a bare
            # "<question> <application number>", which only a handful of
            # per-field handlers (mostly ISD/NISD-specific) answer with just
            # the one field asked for -- every other service code has no
            # such per-field handler and the generic single-application
            # fallback rendered the WHOLE details card instead.
            _row_fields = fields_for_each(message)
            if _row_fields:
                return Resolution(
                    kind=FOLLOWUP_LIST_FIELD,
                    per_row_field=_row_fields,
                    # `application_number` (singular) is set alongside the
                    # plural list on purpose: `chatbot._maybe_resolve_fresh_
                    # visit_ordinal` (the FIRST-TURN field-visit ordinal
                    # path) checks `.application_number` before rewriting
                    # the message, and a field-visit question still needs
                    # that rewrite -- the register-listing field map does
                    # not cover visit-specific fields the way the per-row
                    # projection table does. The ordinary (non-visit)
                    # register-listing path never reads `.application_number`
                    # ahead of `.entity == ENTITY_APPLICATION_LIST`, so this
                    # is inert there and `per_row_field` is what actually
                    # renders the answer.
                    application_number=picked,
                    application_numbers=[picked],
                    entity=ENTITY_APPLICATION_LIST,
                    about_visit=about_visit,
                    status=refine["status"],
                    application_type=refine["application_type"],
                    submission_channel=refine["submission_channel"],
                    status_excluded=refine.get("status_excluded"),
                    type_excluded=refine.get("type_excluded"),
                    row_peek=True,
                    context=context,
                )
            # "Show the third row now." -- an ordinal with NO field named and
            # no "full details" word either. Over a register-wide listing
            # (not a field-visit one; those keep their own, already-tested
            # single-application rewrite path) this means the SAME table,
            # narrowed to that one row, in whatever columns are currently on
            # screen -- not a promotion to the full per-application details
            # card, which is a different, larger answer the officer did not
            # ask for. `wants_full_details()` is the one signal that DOES
            # mean the card ("show the full details of the third row").
            # The current columns are read from `projected_fields`, the same
            # value `_scoped_list_answer`'s own field-projection branch
            # mutates onto this context in place (so it already reflects the
            # last "only X" / "along with Y" the officer asked for); a
            # context that was never projected uses the plain listing's
            # default column set, matching what the table actually shows.
            if not about_visit and not wants_full_details(message):
                _cur_cols = (context.filters or {}).get("projected_fields") or list(_STANDARD_LISTING_COLUMNS)
                return Resolution(
                    kind=FOLLOWUP_LIST_FIELD,
                    per_row_field=_cur_cols,
                    application_number=picked,
                    application_numbers=[picked],
                    entity=ENTITY_APPLICATION_LIST,
                    about_visit=about_visit,
                    status=refine["status"],
                    application_type=refine["application_type"],
                    submission_channel=refine["submission_channel"],
                    status_excluded=refine.get("status_excluded"),
                    type_excluded=refine.get("type_excluded"),
                    row_peek=True,
                    context=context,
                )
            return Resolution(
                kind=FOLLOWUP_SINGULAR,
                application_number=picked,
                application_numbers=[picked],
                entity=ENTITY_APPLICATION,
                about_visit=about_visit,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        # A field question that fits every row is answered for every row. The
        # module's rule is never to GUESS a referent; covering all of them
        # guesses nothing, and the officer asked one question, not N.
        _field = field_for_each(message)
        if _field and len(numbers) <= MAX_PER_ROW_ANSWER:
            return Resolution(
                kind=FOLLOWUP_LIST_FIELD,
                per_row_field=_field,
                application_numbers=list(numbers),
                entity=ENTITY_APPLICATION_LIST,
                about_visit=about_visit,
                status=refine["status"],
                application_type=refine["application_type"],
                submission_channel=refine["submission_channel"],
                status_excluded=refine.get("status_excluded"),
                type_excluded=refine.get("type_excluded"),
                context=context,
            )
        shown = ", ".join(numbers[:3]) + ("…" if len(numbers) > 3 else "")
        # "That answer covered 20 APPLICATIONS" to a field-visit table -- the
        # same application/field-visit noun mix-up CLAUDE.md documents for the
        # "explain" clarify is just as wrong here: the row the officer is
        # being asked to point at is a visit, not an application.
        _noun_en = "field visit" if about_visit else "application"
        _noun_ta = "கள ஆய்வு" if about_visit else "விண்ணப்பம்"
        return Resolution(
            kind=kind,
            ambiguous=True,
            context=context,
            clarification=_clarify(
                f"That answer covered {len(numbers)} {_noun_en}s ({shown}). "
                f"Which one do you mean? Give the application number, or say "
                f"\"the first one\".",
                f"அந்த பதிலில் {len(numbers)} {_noun_ta}(கள்) இருந்தன ({shown}). "
                f"எதைக் குறிப்பிடுகிறீர்கள்? விண்ணப்ப எண்ணைத் தரவும், அல்லது "
                f"\"முதலாவது\" எனக் கூறவும்.",
                language),
        )

    if context.entity == ENTITY_SURVEY and len(context.survey_numbers) == 1:
        return Resolution(kind=kind, entity=ENTITY_SURVEY,
                          about_visit=about_visit, context=context)

    return Resolution(
        kind=kind,
        ambiguous=True,
        context=context,
        clarification=_clarify(
            "Which application do you mean? Please give the application number.",
            "எந்த விண்ணப்பத்தைக் குறிப்பிடுகிறீர்கள்? விண்ணப்ப எண்ணைத் தரவும்.",
            language),
    )
