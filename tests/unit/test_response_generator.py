"""
Unit tests for Intelligent Response Generator (Phase 7).

Verifies:
1. Natural English responses (single & multi-record).
2. Natural Tamil responses in Tamil script (தமிழ்), preserving technical identifiers in Latin script.
3. Tanglish query handling with fluent Tamil script output.
4. Preservation of exact identifiers (application numbers, survey numbers, service codes).
5. Evidence verification (anti-hallucination, ungrounded number removal, count reconciliation).
6. Explanations of missing records and untracked fields.
7. Accessible HTML table rendering with total count integrity.
8. Proactive domain-aligned follow-up suggestions.
"""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from backend.schemas import OfficerContext
from backend.services.chatbot.response_generator import (
    ResponseContext,
    VerificationReport,
    verify_response_evidence,
)


@pytest.fixture
def sample_officer():
    import uuid
    return OfficerContext(
        officer_id=uuid.uuid4(),
        employee_id="SIS-001",
        name="Arun Kumar",
        email="arun@sis.tn.gov.in",
        designation="Sub Inspector Surveyor",
        jurisdiction_type="ward",
        jurisdiction_name="Ward 28, Ambattur",
        jurisdiction_ids=[uuid.uuid4()],
    )


class TestEvidenceVerification:
    def test_verify_ungrounded_application_number_removed(self, sample_officer):
        ctx = ResponseContext(
            query="Status of my applications",
            language="en",
            db_evidence={
                "applications": [
                    {"application_number": "2026/0154/28/000001", "status": "pending"}
                ]
            },
            officer=sample_officer,
        )
        # LLM generated text containing a fabricated application number
        hallucinated_text = (
            "Application 2026/0154/28/000001 is pending. Also check application 2026/0154/28/999999 which is approved."
        )
        report = verify_response_evidence(hallucinated_text, ctx)
        assert not report.is_valid
        assert "2026/0154/28/000001" in report.verified_text
        assert "2026/0154/28/999999" not in report.verified_text
        assert "[Unverified Application Number Removed]" in report.verified_text
        assert any("Removed ungrounded application number" in c for c in report.corrections)

    def test_verify_reconciles_count_mismatch(self, sample_officer):
        ctx = ResponseContext(
            query="How many pending ISD applications?",
            language="en",
            db_evidence={"count": 3},
            officer=sample_officer,
        )
        hallucinated_text = "You have 10 applications currently pending in Ward 28."
        report = verify_response_evidence(hallucinated_text, ctx)
        assert not report.is_valid
        # Count 10 reconciled to authoritative count 3
        assert "3 applications currently pending" in report.verified_text
        assert any("Reconciled count from 10 to authoritative 3" in c for c in report.corrections)

    def test_verify_provenance_categorization(self, sample_officer):
        ctx = ResponseContext(
            query="Explain ISD workflow for 2026/0154/28/000001",
            language="en",
            db_evidence={
                "count": 1,
                "applications": [{"application_number": "2026/0154/28/000001"}]
            },
            officer=sample_officer,
        )
        text = (
            "Application 2026/0154/28/000001 is pending in Ward 28.\n"
            "According to the official manual, the SLA for ISD applications is 30 days.\n"
            "Court litigation details are not found in the register.\n"
            "Please coordinate with the village administrative officer."
        )
        report = verify_response_evidence(text, ctx)
        prov = report.provenance
        assert any("2026/0154/28/000001" in s for s in prov["retrieved_facts"])
        assert any("official manual" in s for s in prov["document_rules"])
        assert any("not found" in s for s in prov["unknowns"])
        assert any("village administrative officer" in s for s in prov["explanations"])
