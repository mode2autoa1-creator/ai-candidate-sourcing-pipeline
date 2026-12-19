"""Тесты `matching/report.py::build_candidate_report` (Phase 7.1).

Проверяем: `None` для отклонённых/непустых кандидатов, детерминированный
выбор лучшего+дополнительного совпадения, разрешение `disqualifier_id` в
текст условия, стабильность/чувствительность fingerprint'а.
"""

from datetime import UTC, datetime

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.models import AuthorMetadata, SourceMessage, VacancyConfig
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.matching.report import build_candidate_report

TALENT_POOL = TalentPoolDecision(passed=True, profile_quality_score=80, reason="ok")


def _message(
    *,
    telegram_user_id: int | None = 555,
    username: str | None = "john",
    chat_id: int = -1001234567890,
    message_id: int = 42,
) -> SourceMessage:
    return SourceMessage(
        source_id="portugal_jobs",
        chat_id=chat_id,
        message_id=message_id,
        text="Open to work. Senior BD manager, Portugal.",
        published_at=datetime(2026, 7, 19, tzinfo=UTC),
        url="https://t.me/portugal_jobs/42",
        author=AuthorMetadata(
            telegram_user_id=telegram_user_id, username=username, display_name="J"
        ),
    )


def _vacancy(vacancy_id: str, disqualifiers: list[str] | None = None) -> VacancyConfig:
    return VacancyConfig.model_validate(
        {
            "id": vacancy_id,
            "title": f"Title {vacancy_id}",
            "disqualifiers": disqualifiers or [],
        }
    )


def _assessment(
    vacancy_id: str,
    axes: dict[str, str],
    triggered_disqualifiers: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "vacancy_id": vacancy_id,
        "role_verdict": "exact" if axes.get("role") == "match" else "unknown",
        "axes": axes,
        "matched": ["signal"] if axes.get("role") == "match" else [],
        "conflicts": [],
        "unknown": [],
        "triggered_disqualifiers": triggered_disqualifiers or [],
    }


def _response(
    *,
    message_class: str = "candidate",
    candidate: dict[str, object] | None = None,
    vacancy_assessments: list[dict[str, object]] | None = None,
) -> AnalysisResponse:
    return AnalysisResponse.model_validate(
        {
            "message_class": message_class,
            "candidate_confidence": 0.9,
            "language": "en",
            "candidate": candidate
            or {
                "name": "John Smith",
                "telegram_username": "johnsmith",
                "roles": ["BDM"],
            },
            "evidence": [],
            "vacancy_assessments": vacancy_assessments or [],
        }
    )


ALL_MATCH_AXES = {
    "role": "match",
    "must_have": "match",
    "experience": "match",
    "industry": "match",
    "location": "match",
    "language": "match",
}
ALL_UNKNOWN_AXES = dict.fromkeys(ALL_MATCH_AXES, "unknown")


# --- None: нечего строить -----------------------------------------------------


def test_none_when_candidate_is_none() -> None:
    response = _response(message_class="vacancy", candidate=None, vacancy_assessments=[])
    report = build_candidate_report(response, {}, TALENT_POOL, _message(), "Portugal Jobs")
    assert report is None


def test_none_when_no_vacancy_assessments() -> None:
    response = _response(vacancy_assessments=[])
    report = build_candidate_report(response, {}, TALENT_POOL, _message(), "Portugal Jobs")
    assert report is None


# --- выбор лучшего/дополнительного совпадения --------------------------------


def test_single_vacancy_has_no_additional_match() -> None:
    response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
    vacancies = {"v1": _vacancy("v1")}
    report = build_candidate_report(response, vacancies, TALENT_POOL, _message(), "Portugal Jobs")
    assert report is not None
    assert report.best_match.scoring.vacancy_id == "v1"
    assert report.additional_match is None


def test_best_match_is_highest_relevance() -> None:
    weak_axes = dict(ALL_UNKNOWN_AXES, role="match")  # relevance 100, coverage 35
    strong_axes = ALL_MATCH_AXES  # relevance 100, coverage 100
    response = _response(
        vacancy_assessments=[_assessment("weak", weak_axes), _assessment("strong", strong_axes)]
    )
    vacancies = {"weak": _vacancy("weak"), "strong": _vacancy("strong")}
    report = build_candidate_report(response, vacancies, TALENT_POOL, _message(), "Portugal Jobs")
    assert report is not None
    assert report.best_match.scoring.vacancy_id == "strong"
    assert report.additional_match is not None
    assert report.additional_match.scoring.vacancy_id == "weak"


def test_selection_is_deterministic_regardless_of_input_order() -> None:
    assessments_a = [_assessment("zeta", ALL_MATCH_AXES), _assessment("alpha", ALL_MATCH_AXES)]
    assessments_b = list(reversed(assessments_a))
    vacancies = {"zeta": _vacancy("zeta"), "alpha": _vacancy("alpha")}
    report_a = build_candidate_report(
        _response(vacancy_assessments=assessments_a), vacancies, TALENT_POOL, _message(), "S"
    )
    report_b = build_candidate_report(
        _response(vacancy_assessments=assessments_b), vacancies, TALENT_POOL, _message(), "S"
    )
    assert report_a is not None and report_b is not None
    # Равная relevance/coverage -> тай-брейк по vacancy_id возрастанию.
    assert report_a.best_match.scoring.vacancy_id == "alpha"
    assert report_b.best_match.scoring.vacancy_id == "alpha"


def test_only_two_of_three_vacancies_shown() -> None:
    response = _response(
        vacancy_assessments=[
            _assessment("a", ALL_MATCH_AXES),
            _assessment("b", ALL_MATCH_AXES),
            _assessment("c", ALL_MATCH_AXES),
        ]
    )
    vacancies = {k: _vacancy(k) for k in ("a", "b", "c")}
    report = build_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert report is not None
    shown = {report.best_match.scoring.vacancy_id, report.additional_match.scoring.vacancy_id}  # type: ignore[union-attr]
    assert shown == {"a", "b"}  # тай-брейк по vacancy_id: "c" не показан


# --- disqualifier_id -> текст условия -----------------------------------------


def test_disqualifier_id_resolved_to_text() -> None:
    response = _response(
        vacancy_assessments=[
            _assessment(
                "v1",
                ALL_MATCH_AXES,
                triggered_disqualifiers=[{"disqualifier_id": "dq_2", "evidence": "just an intern"}],
            )
        ]
    )
    vacancies = {"v1": _vacancy("v1", disqualifiers=["No sales experience", "Internship only"])}
    report = build_candidate_report(response, vacancies, TALENT_POOL, _message(), "S")
    assert report is not None
    assert len(report.best_match.triggered_disqualifiers) == 1
    dq = report.best_match.triggered_disqualifiers[0]
    assert dq.text == "Internship only"
    assert dq.evidence == "just an intern"


# --- контакт из AuthorMetadata, не из CandidateProfile -----------------------


def test_contact_taken_from_author_metadata_not_candidate_profile() -> None:
    response = _response(
        candidate={"name": "X", "telegram_username": "modelguess"},
        vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)],
    )
    vacancies = {"v1": _vacancy("v1")}
    message = _message(telegram_user_id=999, username="real_author")
    report = build_candidate_report(response, vacancies, TALENT_POOL, message, "S")
    assert report is not None
    assert report.telegram_username == "real_author"
    assert report.telegram_user_id == 999


# --- fingerprint: стабильность и чувствительность ----------------------------


def test_fingerprint_reproducible_for_same_input() -> None:
    response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
    vacancies = {"v1": _vacancy("v1")}
    message = _message()
    first = build_candidate_report(response, vacancies, TALENT_POOL, message, "S")
    second = build_candidate_report(response, vacancies, TALENT_POOL, message, "S")
    assert first is not None and second is not None
    assert first.fingerprint == second.fingerprint


def test_fingerprint_differs_for_different_vacancy() -> None:
    message = _message()
    report_a = build_candidate_report(
        _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)]),
        {"v1": _vacancy("v1")},
        TALENT_POOL,
        message,
        "S",
    )
    report_b = build_candidate_report(
        _response(vacancy_assessments=[_assessment("v2", ALL_MATCH_AXES)]),
        {"v2": _vacancy("v2")},
        TALENT_POOL,
        message,
        "S",
    )
    assert report_a is not None and report_b is not None
    assert report_a.fingerprint != report_b.fingerprint


def test_fingerprint_differs_for_different_identity() -> None:
    vacancies = {"v1": _vacancy("v1")}
    response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
    report_a = build_candidate_report(
        response, vacancies, TALENT_POOL, _message(telegram_user_id=111), "S"
    )
    report_b = build_candidate_report(
        response, vacancies, TALENT_POOL, _message(telegram_user_id=222), "S"
    )
    assert report_a is not None and report_b is not None
    assert report_a.fingerprint != report_b.fingerprint


def test_fingerprint_uses_username_when_no_telegram_user_id() -> None:
    vacancies = {"v1": _vacancy("v1")}
    response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
    anon_with_username = _message(telegram_user_id=None, username="alice")
    anon_without_any_identity = _message(telegram_user_id=None, username=None)
    report_a = build_candidate_report(response, vacancies, TALENT_POOL, anon_with_username, "S")
    report_b = build_candidate_report(
        response, vacancies, TALENT_POOL, anon_without_any_identity, "S"
    )
    assert report_a is not None and report_b is not None
    assert report_a.fingerprint != report_b.fingerprint


def test_fingerprint_differs_for_different_gate_version() -> None:
    vacancies = {"v1": _vacancy("v1")}
    response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
    message = _message()
    other_gate = TalentPoolDecision(
        passed=True, profile_quality_score=80, reason="ok", gate_version="gate-v2"
    )
    report_a = build_candidate_report(response, vacancies, TALENT_POOL, message, "S")
    report_b = build_candidate_report(response, vacancies, other_gate, message, "S")
    assert report_a is not None and report_b is not None
    assert report_a.fingerprint != report_b.fingerprint
