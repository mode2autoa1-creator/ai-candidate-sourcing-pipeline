"""Тесты `matching/quality.py`: Profile Quality Score (`PROJECT_LOGIC §9.4`).

Балл начисляется только полю с evidence (поле без evidence = 0, ADR-0006/0007).
"""

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.matching.quality import (
    CONTACT_POINTS,
    SEEKING_POINTS,
    compute_profile_quality_score,
    has_confirmed_field,
)

FULL_CANDIDATE = {
    "name": "John Smith",
    "telegram_username": "johnsmith",
    "roles": ["Business Development Manager"],
    "seniority": "Senior",
    "experience_years": 6,
    "skills": ["B2B Sales"],
    "industries": ["EdTech"],
    "location": "Lisbon, Portugal",
    "work_modes": ["hybrid"],
    "languages": ["English"],
    "salary_expectation": None,
    "notice_period": None,
}

FULL_EVIDENCE = [
    {"field": "roles", "quote": "6 years in business development"},
    {"field": "experience_years", "quote": "6 years"},
    {"field": "skills", "quote": "B2B Sales"},
    {"field": "industries", "quote": "EdTech"},
    {"field": "location", "quote": "Lisbon, Portugal"},
]


def _response(
    *,
    candidate: dict[str, object] | None,
    evidence: list[dict[str, str]],
    message_class: str = "candidate",
) -> AnalysisResponse:
    return AnalysisResponse.model_validate(
        {
            "message_class": message_class,
            "candidate_confidence": 0.9,
            "language": "en",
            "candidate": candidate,
            "evidence": evidence,
            "vacancy_assessments": [],
        }
    )


# --- полный профиль = 100, пустой = только "явно ищет работу" ---------------


def test_full_profile_with_all_evidence_scores_100() -> None:
    response = _response(candidate=FULL_CANDIDATE, evidence=FULL_EVIDENCE)
    assert compute_profile_quality_score(response) == 100


def test_candidate_none_scores_zero_when_not_classified_as_candidate() -> None:
    response = _response(candidate=None, evidence=[], message_class="vacancy")
    assert compute_profile_quality_score(response) == 0


def test_candidate_none_still_scores_seeking_points_when_classified_candidate() -> None:
    response = _response(candidate=None, evidence=[], message_class="candidate")
    assert compute_profile_quality_score(response) == SEEKING_POINTS


def test_full_profile_without_any_evidence_scores_only_contact_and_seeking() -> None:
    # Ни одно поле не подтверждено evidence -> 0 баллов за поля (§9.4).
    response = _response(candidate=FULL_CANDIDATE, evidence=[])
    assert compute_profile_quality_score(response) == CONTACT_POINTS + SEEKING_POINTS


# --- таблица §9.4: поле без evidence = 0 -------------------------------------


def test_role_without_evidence_gives_no_points() -> None:
    response = _response(
        candidate=FULL_CANDIDATE,
        evidence=[e for e in FULL_EVIDENCE if e["field"] != "roles"],
    )
    assert has_confirmed_field(response, "roles") is False


def test_role_with_evidence_gives_points() -> None:
    response = _response(candidate=FULL_CANDIDATE, evidence=FULL_EVIDENCE)
    assert has_confirmed_field(response, "roles") is True


def test_empty_field_value_does_not_count_even_with_evidence() -> None:
    # skills == [] (значения нет), даже если в evidence затесалась запись field=skills.
    candidate = dict(FULL_CANDIDATE, skills=[])
    response = _response(candidate=candidate, evidence=FULL_EVIDENCE)
    assert has_confirmed_field(response, "skills") is False


def test_null_scalar_field_does_not_count_even_with_evidence() -> None:
    candidate = dict(FULL_CANDIDATE, location=None)
    response = _response(candidate=candidate, evidence=FULL_EVIDENCE)
    assert has_confirmed_field(response, "location") is False


# --- контакт: структурный факт из профиля, evidence не требуется ------------


def test_contact_points_from_telegram_username_without_dedicated_evidence() -> None:
    response = _response(candidate=FULL_CANDIDATE, evidence=[])
    assert compute_profile_quality_score(response) >= CONTACT_POINTS


def test_no_contact_points_without_telegram_username() -> None:
    candidate = dict(FULL_CANDIDATE, telegram_username=None)
    response = _response(candidate=candidate, evidence=[])
    assert compute_profile_quality_score(response) == SEEKING_POINTS


# --- воспроизводимость -------------------------------------------------------


def test_score_is_reproducible() -> None:
    response = _response(candidate=FULL_CANDIDATE, evidence=FULL_EVIDENCE)
    assert compute_profile_quality_score(response) == compute_profile_quality_score(response)
