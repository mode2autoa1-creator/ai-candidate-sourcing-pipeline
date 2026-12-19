"""Тесты `matching/gate.py`: Talent Pool decision (ADR-0007, `PROJECT_LOGIC §9.2/9.3`).

Ключевое: `message_class = candidate` сам по себе не даёт Talent Pool —
слабый кандидат не проходит gate только потому, что модель его так
классифицировала (ADR-0006/0007).
"""

from candidate_parser import GATE_VERSION
from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.matching.gate import (
    MIN_CANDIDATE_CONFIDENCE,
    MIN_PROFILE_QUALITY_SCORE,
    evaluate_talent_pool,
)

STRONG_CANDIDATE = {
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

STRONG_EVIDENCE = [
    {"field": "roles", "quote": "6 years in business development"},
    {"field": "experience_years", "quote": "6 years"},
    {"field": "skills", "quote": "B2B Sales"},
    {"field": "industries", "quote": "EdTech"},
    {"field": "location", "quote": "Lisbon, Portugal"},
]


def _response(
    *,
    candidate: dict[str, object] | None = None,
    evidence: list[dict[str, str]] | None = None,
    message_class: str = "candidate",
    candidate_confidence: float = 0.95,
) -> AnalysisResponse:
    return AnalysisResponse.model_validate(
        {
            "message_class": message_class,
            "candidate_confidence": candidate_confidence,
            "language": "en",
            "candidate": candidate,
            "evidence": evidence or [],
            "vacancy_assessments": [],
        }
    )


def _strong_response(**overrides: object) -> AnalysisResponse:
    defaults: dict[str, object] = {
        "candidate": STRONG_CANDIDATE,
        "evidence": STRONG_EVIDENCE,
        "message_class": "candidate",
        "candidate_confidence": 0.95,
    }
    defaults.update(overrides)
    return _response(**defaults)  # type: ignore[arg-type]


# --- позитив: полностью проходит gate ----------------------------------------


def test_strong_candidate_passes_gate() -> None:
    decision = evaluate_talent_pool(_strong_response(), has_contact=True, is_duplicate=False)
    assert decision.passed is True
    assert decision.profile_quality_score >= MIN_PROFILE_QUALITY_SCORE


def test_decision_carries_gate_version_for_audit() -> None:
    """Phase 6.1, требование 7: gate_version ставится кодом (дефолт модели),
    не этой функцией явно, но обязан присутствовать в каждом решении."""
    decision = evaluate_talent_pool(_strong_response(), has_contact=True, is_duplicate=False)
    assert decision.gate_version == GATE_VERSION


def test_gate_result_is_reproducible() -> None:
    response = _strong_response()
    first = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    second = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    assert first == second


# --- слабый кандидат не проходит по рекомендации модели (ADR-0006/0007) -----


def test_weak_profile_does_not_pass_despite_message_class_candidate() -> None:
    # message_class=candidate и высокая candidate_confidence — но профиль пустой
    # (quality_score низкий): модель "рекомендовала" бы кандидата классом, но
    # решает код, а не она.
    response = _response(candidate=None, evidence=[], candidate_confidence=0.99)
    decision = evaluate_talent_pool(response, has_contact=False, is_duplicate=False)
    assert decision.passed is False
    assert str(MIN_PROFILE_QUALITY_SCORE) in decision.reason


def test_low_candidate_confidence_blocks_even_with_full_profile() -> None:
    response = _strong_response(candidate_confidence=MIN_CANDIDATE_CONFIDENCE - 0.01)
    decision = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    assert decision.passed is False
    assert "candidate_confidence" in decision.reason


def test_confidence_exactly_at_threshold_passes() -> None:
    response = _strong_response(candidate_confidence=MIN_CANDIDATE_CONFIDENCE)
    decision = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    assert decision.passed is True


# --- обязательные условия §9.2 -----------------------------------------------


def test_vacancy_message_class_never_passes() -> None:
    response = _strong_response(message_class="vacancy")
    decision = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    assert decision.passed is False
    assert "message_class" in decision.reason


def test_no_contact_blocks_gate() -> None:
    decision = evaluate_talent_pool(_strong_response(), has_contact=False, is_duplicate=False)
    assert decision.passed is False
    assert "contact" in decision.reason


def test_duplicate_blocks_gate() -> None:
    decision = evaluate_talent_pool(_strong_response(), has_contact=True, is_duplicate=True)
    assert decision.passed is False
    assert "duplicate" in decision.reason


def test_no_professional_role_blocks_gate() -> None:
    candidate = dict(STRONG_CANDIDATE, roles=[])
    response = _strong_response(candidate=candidate)
    decision = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    assert decision.passed is False
    assert "role" in decision.reason


def test_no_professional_signal_blocks_gate() -> None:
    # Роль подтверждена, но ни опыт, ни навыки, ни индустрия — evidence не даны.
    candidate = STRONG_CANDIDATE
    evidence = [e for e in STRONG_EVIDENCE if e["field"] == "roles"]
    response = _strong_response(candidate=candidate, evidence=evidence)
    decision = evaluate_talent_pool(response, has_contact=True, is_duplicate=False)
    assert decision.passed is False
    assert "professional signal" in decision.reason


# --- детерминированный порядок причин ----------------------------------------


def test_multiple_failures_produce_deterministically_sorted_reason() -> None:
    response = _response(candidate=None, evidence=[], candidate_confidence=0.1)
    first = evaluate_talent_pool(response, has_contact=False, is_duplicate=True)
    second = evaluate_talent_pool(response, has_contact=False, is_duplicate=True)
    assert first.reason == second.reason
    assert list(first.reason.split("; ")) == sorted(first.reason.split("; "))
