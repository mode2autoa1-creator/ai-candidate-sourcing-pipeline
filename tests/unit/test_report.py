"""Тесты контракта `domain/report.py`: `CandidateReport`/`VacancyMatchView`/
`ReportedDisqualifier` (Phase 7.1).

Проверяем строгость (`extra="forbid"`, frozen), переиспользование
`ScoringResult`/`TalentPoolDecision` без расплющивания и что evidence
disqualifier'а не нормализуется (требование 6, тот же принцип, что
`Evidence.quote`).
"""

import pytest
from pydantic import ValidationError

from candidate_parser.domain.report import CandidateReport, ReportedDisqualifier, VacancyMatchView
from candidate_parser.domain.results import ScoringResult, TalentPoolDecision

VALID_SCORING = {
    "vacancy_id": "bdm_edtech_portugal",
    "relevance": 87.5,
    "coverage": 65,
    "matched": ["Business development", "EdTech"],
    "conflicts": [],
    "unknown": ["English level"],
}

VALID_TALENT_POOL = {
    "passed": True,
    "profile_quality_score": 82,
    "reason": "candidate_confidence 0.91 and profile_quality_score 82 pass the gate",
}

VALID_MATCH = {
    "vacancy_title": "Business Development Manager",
    "scoring": VALID_SCORING,
    "axes": {
        "role": "match",
        "must_have": "match",
        "experience": "match",
        "industry": "match",
        "location": "match",
        "language": "unknown",
    },
    "triggered_disqualifiers": [],
}

VALID_REPORT = {
    "fingerprint": "a" * 64,
    "candidate_name": "John Smith",
    "telegram_username": "johnsmith",
    "telegram_user_id": 555,
    "source_id": "portugal_jobs",
    "source_name": "Portugal Jobs",
    "source_url": "https://t.me/portugal_jobs/42",
    "language": "en",
    "roles": ["Business Development Manager"],
    "seniority": "Senior",
    "experience_years": 6,
    "skills": ["B2B Sales"],
    "industries": ["EdTech"],
    "location": "Lisbon, Portugal",
    "work_modes": ["hybrid", "remote"],
    "best_match": VALID_MATCH,
    "additional_match": None,
    "talent_pool": VALID_TALENT_POOL,
}


# --- позитив и переиспользование существующих контрактов --------------------


def test_valid_report_parses() -> None:
    report = CandidateReport.model_validate(VALID_REPORT)
    assert report.candidate_name == "John Smith"
    assert isinstance(report.best_match.scoring, ScoringResult)
    assert isinstance(report.talent_pool, TalentPoolDecision)
    assert report.additional_match is None


def test_report_with_additional_match_parses() -> None:
    additional = dict(
        VALID_MATCH,
        vacancy_title="Sales Manager",
        scoring=dict(
            VALID_SCORING, vacancy_id="sales_manager_portugal", relevance=60.0, coverage=40
        ),
    )
    report = CandidateReport.model_validate(dict(VALID_REPORT, additional_match=additional))
    assert report.additional_match is not None
    assert report.additional_match.scoring.vacancy_id == "sales_manager_portugal"


def test_minimal_report_with_only_required_fields_parses() -> None:
    minimal = {
        "fingerprint": "x",
        "source_id": "portugal_jobs",
        "source_name": "Portugal Jobs",
        "language": "en",
        "best_match": VALID_MATCH,
        "talent_pool": VALID_TALENT_POOL,
    }
    report = CandidateReport.model_validate(minimal)
    assert report.candidate_name is None
    assert report.telegram_username is None
    assert report.roles == []


# --- disqualifiers: evidence не нормализуется (требование 6) ----------------


def test_triggered_disqualifier_evidence_preserved_verbatim() -> None:
    quote = "  only did an internship, no paid role  "
    dq = ReportedDisqualifier.model_validate(
        {"text": "No commercial experience", "evidence": quote}
    )
    assert dq.evidence == quote


def test_match_view_carries_triggered_disqualifiers() -> None:
    match = VacancyMatchView.model_validate(
        dict(
            VALID_MATCH,
            triggered_disqualifiers=[{"text": "Internship only", "evidence": "just an internship"}],
        )
    )
    assert match.triggered_disqualifiers[0].text == "Internship only"


# --- строгость: extra=forbid, frozen -----------------------------------------


def test_report_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        CandidateReport.model_validate(dict(VALID_REPORT, notification_threshold=70))


def test_report_is_frozen() -> None:
    report = CandidateReport.model_validate(VALID_REPORT)
    with pytest.raises(ValidationError):
        report.candidate_name = "Someone else"  # type: ignore[misc]


def test_match_view_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        VacancyMatchView.model_validate(dict(VALID_MATCH, relevance=90))


def test_source_id_pattern_enforced() -> None:
    with pytest.raises(ValidationError):
        CandidateReport.model_validate(dict(VALID_REPORT, source_id="Portugal Jobs"))


def test_fingerprint_required_non_empty() -> None:
    with pytest.raises(ValidationError):
        CandidateReport.model_validate(dict(VALID_REPORT, fingerprint=""))
