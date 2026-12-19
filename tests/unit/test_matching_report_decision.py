"""Тесты `matching/report_decision.py::build_eligible_candidate_report` (Phase 7.2).

Проверяем: гейт `candidate_confidence >= 0.75` ПЕРЕД перебором вакансий,
фильтр `evaluate_notification_eligibility` (disqualifier/hard conflict/
coverage/relevance) исключает вакансию из `best`/`additional` даже при
формально самом высоком relevance, и что при пустом eligible-наборе обычный
отчёт не строится вовсе (requirement 1 задачи Phase 7.2).
"""

from datetime import UTC, datetime

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.models import AuthorMetadata, SourceMessage, VacancyConfig
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.matching.report_decision import (
    LOW_CANDIDATE_CONFIDENCE,
    NO_ELIGIBLE_VACANCY,
    NOT_A_CANDIDATE,
    build_eligible_candidate_report,
)

TALENT_POOL = TalentPoolDecision(passed=True, profile_quality_score=80, reason="ok")

ALL_MATCH_AXES = {
    "role": "match",
    "must_have": "match",
    "experience": "match",
    "industry": "match",
    "location": "match",
    "language": "match",
}
ALL_UNKNOWN_AXES = dict.fromkeys(ALL_MATCH_AXES, "unknown")


def _message() -> SourceMessage:
    return SourceMessage(
        source_id="portugal_jobs",
        chat_id=-1001234567890,
        message_id=42,
        text="Open to work. Senior BD manager, Portugal.",
        published_at=datetime(2026, 7, 19, tzinfo=UTC),
        url="https://t.me/portugal_jobs/42",
        author=AuthorMetadata(telegram_user_id=555, username="john", display_name="J"),
    )


def _vacancy(
    vacancy_id: str,
    *,
    disqualifiers: list[str] | None = None,
    notification_threshold: int = 70,
    min_coverage: int = 40,
) -> VacancyConfig:
    return VacancyConfig.model_validate(
        {
            "id": vacancy_id,
            "title": f"Title {vacancy_id}",
            "disqualifiers": disqualifiers or [],
            "notification_threshold": notification_threshold,
            "min_coverage": min_coverage,
        }
    )


def _assessment(
    vacancy_id: str,
    axes: dict[str, str],
    *,
    role_verdict: str | None = None,
    triggered_disqualifiers: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "vacancy_id": vacancy_id,
        "role_verdict": role_verdict or ("exact" if axes.get("role") == "match" else "unknown"),
        "axes": axes,
        "matched": ["signal"] if axes.get("role") == "match" else [],
        "conflicts": [],
        "unknown": [],
        "triggered_disqualifiers": triggered_disqualifiers or [],
    }


def _response(
    *,
    candidate_confidence: float = 0.9,
    message_class: str = "candidate",
    candidate: dict[str, object] | None = None,
    vacancy_assessments: list[dict[str, object]] | None = None,
) -> AnalysisResponse:
    return AnalysisResponse.model_validate(
        {
            "message_class": message_class,
            "candidate_confidence": candidate_confidence,
            "language": "en",
            "candidate": candidate
            or {"name": "John Smith", "telegram_username": "johnsmith", "roles": ["BDM"]},
            "evidence": [],
            "vacancy_assessments": vacancy_assessments or [],
        }
    )


# --- not a candidate / no assessments ----------------------------------------


def test_no_candidate_gives_not_a_candidate() -> None:
    response = _response(message_class="vacancy", candidate=None, vacancy_assessments=[])
    decision = build_eligible_candidate_report(response, {}, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NOT_A_CANDIDATE


def test_no_vacancy_assessments_gives_not_a_candidate() -> None:
    response = _response(vacancy_assessments=[])
    decision = build_eligible_candidate_report(response, {}, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NOT_A_CANDIDATE


# --- candidate_confidence gate, checked before any vacancy -------------------


def test_low_candidate_confidence_blocks_even_with_perfect_vacancy_match() -> None:
    response = _response(
        candidate_confidence=0.5,
        vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)],
    )
    vacancies = {"v1": _vacancy("v1")}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == LOW_CANDIDATE_CONFIDENCE


def test_candidate_confidence_exactly_at_threshold_passes() -> None:
    response = _response(
        candidate_confidence=0.75,
        vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)],
    )
    vacancies = {"v1": _vacancy("v1")}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is not None
    assert decision.reason is None


# --- per-vacancy eligibility: disqualifier / hard conflict / thresholds ------


def test_disqualifier_makes_only_vacancy_ineligible() -> None:
    response = _response(
        vacancy_assessments=[
            _assessment(
                "v1",
                ALL_MATCH_AXES,
                triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "x"}],
            )
        ]
    )
    vacancies = {"v1": _vacancy("v1", disqualifiers=["No sales experience"])}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NO_ELIGIBLE_VACANCY


def test_hard_conflict_makes_only_vacancy_ineligible() -> None:
    conflict_axes = dict(ALL_MATCH_AXES, location="conflict")
    response = _response(vacancy_assessments=[_assessment("v1", conflict_axes)])
    vacancies = {"v1": _vacancy("v1")}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NO_ELIGIBLE_VACANCY


def test_role_unrelated_hard_conflict_makes_only_vacancy_ineligible() -> None:
    response = _response(
        vacancy_assessments=[
            _assessment("v1", ALL_MATCH_AXES, role_verdict="unrelated"),
        ]
    )
    vacancies = {"v1": _vacancy("v1")}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NO_ELIGIBLE_VACANCY


def test_coverage_below_min_coverage_makes_only_vacancy_ineligible() -> None:
    # role match only -> relevance 100, coverage 35 (< min_coverage 40).
    sparse_axes = dict(ALL_UNKNOWN_AXES, role="match")
    response = _response(vacancy_assessments=[_assessment("v1", sparse_axes)])
    vacancies = {"v1": _vacancy("v1", min_coverage=40)}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NO_ELIGIBLE_VACANCY


def test_relevance_below_notification_threshold_makes_only_vacancy_ineligible() -> None:
    # role "related" -> relevance 60% of role weight only, well below default threshold 70.
    response = _response(
        vacancy_assessments=[_assessment("v1", ALL_UNKNOWN_AXES, role_verdict="related")]
    )
    vacancies = {"v1": _vacancy("v1", min_coverage=0)}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is None
    assert decision.reason == NO_ELIGIBLE_VACANCY


# --- второй eligible становится best -----------------------------------------


def test_second_ranked_eligible_vacancy_becomes_best_when_top_ranked_is_disqualified() -> None:
    # "strong" ranks first by relevance/coverage but is disqualified;
    # "weak" ranks second overall but is the only eligible vacancy.
    weak_axes = dict(ALL_UNKNOWN_AXES, role="match")  # relevance 100, coverage 35
    strong_axes = ALL_MATCH_AXES  # relevance 100, coverage 100
    response = _response(
        vacancy_assessments=[
            _assessment("weak", weak_axes),
            _assessment(
                "strong",
                strong_axes,
                triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "x"}],
            ),
        ]
    )
    vacancies = {
        "weak": _vacancy("weak", min_coverage=0),
        "strong": _vacancy("strong", disqualifiers=["Some condition"]),
    }
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is not None
    assert decision.reason is None
    assert decision.report.best_match.scoring.vacancy_id == "weak"
    assert decision.report.additional_match is None


def test_ineligible_vacancy_never_appears_as_additional_match_either() -> None:
    eligible_axes = ALL_MATCH_AXES
    response = _response(
        vacancy_assessments=[
            _assessment("eligible", eligible_axes),
            _assessment(
                "disqualified",
                eligible_axes,
                triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "x"}],
            ),
        ]
    )
    vacancies = {
        "eligible": _vacancy("eligible"),
        "disqualified": _vacancy("disqualified", disqualifiers=["Some condition"]),
    }
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is not None
    assert decision.report.best_match.scoring.vacancy_id == "eligible"
    assert decision.report.additional_match is None


def test_two_eligible_vacancies_both_shown_as_best_and_additional() -> None:
    response = _response(
        vacancy_assessments=[
            _assessment("a", ALL_MATCH_AXES),
            _assessment("b", ALL_MATCH_AXES),
        ]
    )
    vacancies = {"a": _vacancy("a"), "b": _vacancy("b")}
    decision = build_eligible_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert decision.report is not None
    shown = {
        decision.report.best_match.scoring.vacancy_id,
        decision.report.additional_match.scoring.vacancy_id,  # type: ignore[union-attr]
    }
    assert shown == {"a", "b"}
