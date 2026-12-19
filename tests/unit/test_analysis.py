"""Тесты контрактов анализа: запрос и ответ модели (Phase 1).

Проверяем ADR-0006: модель отдаёт факты, evidence, `null` и enum-вердикты, но НЕ
числовой score/quality/talent-pool. Плюс UK/RU/EN, `null` вместо пустой строки и
безопасное форматирование ошибок.
"""

import pytest
from pydantic import ValidationError

from candidate_parser.domain.analysis import (
    AnalysisRequest,
    AnalysisResponse,
    CandidateProfile,
    VacancyAssessment,
    VacancyPromptView,
    build_vacancy_prompt_views,
)
from candidate_parser.domain.enums import (
    AxisState,
    MessageClass,
    PrefilterDecision,
    RoleVerdict,
    WorkMode,
)
from candidate_parser.domain.errors import sanitized_validation_message
from candidate_parser.domain.models import VacancyConfig

# --- фикстуры-словари --------------------------------------------------------

VALID_ASSESSMENT = {
    "vacancy_id": "bdm_edtech_portugal",
    "role_verdict": "exact",
    "axes": {
        "role": "match",
        "must_have": "match",
        "experience": "match",
        "industry": "match",
        "location": "match",
        "language": "unknown",
    },
    "matched": ["Business development", "EdTech"],
    "conflicts": [],
    "unknown": ["English level"],
    "triggered_disqualifiers": [],
}

VALID_RESPONSE = {
    "message_class": "candidate",
    "candidate_confidence": 0.91,
    "language": "en",
    "candidate": {
        "name": "John Smith",
        "telegram_username": "johnsmith",
        "roles": ["Business Development Manager"],
        "seniority": "Senior",
        "experience_years": 6,
        "skills": ["B2B Sales", "Negotiation"],
        "industries": ["EdTech"],
        "location": "Lisbon, Portugal",
        "work_modes": ["hybrid", "remote"],
        "languages": ["English"],
        "salary_expectation": None,
        "notice_period": None,
    },
    "evidence": [{"field": "experience_years", "quote": "6 years in business development"}],
    "vacancy_assessments": [VALID_ASSESSMENT],
}

VALID_REQUEST = {
    "request_id": "11111111-1111-1111-1111-111111111111",
    "source": {"id": "portugal_jobs", "name": "Portugal Jobs"},
    "message": {
        "source_id": "portugal_jobs",
        "chat_id": -1001234567890,
        "message_id": 4242,
        "text": "Open to work. Senior BD manager, Portugal.",
        "published_at": "2026-07-17T10:30:00+00:00",
        "author": {"telegram_user_id": 555, "username": "john", "display_name": "John"},
    },
    "prefilter": {"decision": "strong_analyze", "signals": ["open_to_work"]},
    "vacancies": [],
}


def _response(**candidate_overrides: object) -> dict[str, object]:
    data = dict(VALID_RESPONSE)
    if candidate_overrides:
        candidate = dict(VALID_RESPONSE["candidate"])  # type: ignore[arg-type]
        candidate.update(candidate_overrides)
        data["candidate"] = candidate
    return data


# --- Позитивные --------------------------------------------------------------


def test_valid_response_parses() -> None:
    resp = AnalysisResponse.model_validate(VALID_RESPONSE)
    assert resp.message_class is MessageClass.CANDIDATE
    assert resp.vacancy_assessments[0].role_verdict is RoleVerdict.EXACT
    assert resp.vacancy_assessments[0].axes.language is AxisState.UNKNOWN


def test_valid_request_parses() -> None:
    req = AnalysisRequest.model_validate(VALID_REQUEST)
    assert req.prefilter.decision is PrefilterDecision.STRONG_ANALYZE
    assert req.schema_version  # проставлен по умолчанию
    assert req.message.author.username == "john"


def test_non_candidate_without_profile() -> None:
    resp = AnalysisResponse.model_validate(
        {"message_class": "vacancy", "candidate_confidence": 0.02, "language": "en"}
    )
    assert resp.candidate is None
    assert resp.vacancy_assessments == []


def test_prefilter_decision_values() -> None:
    assert {d.value for d in PrefilterDecision} == {"reject", "analyze", "strong_analyze"}


# --- Модель не назначает числа/решения (ADR-0006, требование 4) --------------


def test_final_score_field_forbidden() -> None:
    bad = dict(VALID_RESPONSE, match_score=87)
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_profile_quality_score_forbidden() -> None:
    bad = dict(VALID_RESPONSE, profile_quality_score=82)
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_talent_pool_recommendation_forbidden() -> None:
    bad = dict(VALID_RESPONSE, talent_pool_recommended=True)
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_role_fit_number_forbidden_in_assessment() -> None:
    bad_assessment = dict(VALID_ASSESSMENT, role_fit=0.92)
    bad = dict(VALID_RESPONSE, vacancy_assessments=[bad_assessment])
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_numeric_role_verdict_rejected() -> None:
    bad_assessment = dict(VALID_ASSESSMENT, role_verdict=0.9)
    bad = dict(VALID_RESPONSE, vacancy_assessments=[bad_assessment])
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_invalid_axis_state_rejected() -> None:
    axes = dict(VALID_ASSESSMENT["axes"], role="strong")  # type: ignore[arg-type]
    bad = dict(VALID_RESPONSE, vacancy_assessments=[dict(VALID_ASSESSMENT, axes=axes)])
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_confidence_out_of_range_rejected() -> None:
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(dict(VALID_RESPONSE, candidate_confidence=1.5))


def test_unknown_message_class_rejected() -> None:
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(dict(VALID_RESPONSE, message_class="maybe"))


# --- Неизвестное = null, не пустая строка (требование 5) ---------------------


def test_null_unknown_fields_allowed() -> None:
    profile = CandidateProfile.model_validate(
        {"name": None, "location": None, "experience_years": None}
    )
    assert profile.location is None
    assert profile.experience_years is None


def test_empty_string_instead_of_null_rejected() -> None:
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"location": ""})


def test_blank_string_instead_of_null_rejected() -> None:
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"name": "   "})


def test_negative_experience_rejected() -> None:
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"experience_years": -1})


def test_experience_string_rejected() -> None:
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"experience_years": "6"})


# --- Иммутабельность ---------------------------------------------------------


def test_response_is_frozen() -> None:
    resp = AnalysisResponse.model_validate(VALID_RESPONSE)
    with pytest.raises(ValidationError):
        resp.candidate_confidence = 0.5  # type: ignore[misc]


# --- UK / RU / EN / mixed ----------------------------------------------------


def test_ukrainian_profile_and_evidence() -> None:
    resp = AnalysisResponse.model_validate(
        {
            "message_class": "candidate",
            "candidate_confidence": 0.8,
            "language": "uk",
            "candidate": {"name": "Олександр", "location": "Київ", "roles": ["Розробник"]},
            "evidence": [{"field": "location", "quote": "Шукаю роботу в Києві 🇺🇦"}],
        }
    )
    assert resp.candidate is not None
    assert resp.candidate.location == "Київ"
    assert resp.evidence[0].quote == "Шукаю роботу в Києві 🇺🇦"


def test_mixed_language_value_allowed() -> None:
    resp = AnalysisResponse.model_validate(dict(VALID_RESPONSE, language="mixed"))
    assert resp.language.value == "mixed"


def test_evidence_quote_preserved_verbatim() -> None:
    quote = "  Ищу работу | Open to work | Шукаю роботу  "
    resp = AnalysisResponse.model_validate(
        dict(VALID_RESPONSE, evidence=[{"field": "roles", "quote": quote}])
    )
    assert resp.evidence[0].quote == quote  # без нормализации


# --- Безопасное форматирование ошибок (требование 6) -------------------------


def test_validation_error_hides_evidence_quote() -> None:
    secret_quote = "ПЕРСОНАЛЬНАЯ_ЦИТАТА_+357_99_000000"
    bad = dict(
        VALID_RESPONSE,
        candidate_confidence=5,  # вне диапазона → ошибка
        evidence=[{"field": "location", "quote": secret_quote}],
    )
    with pytest.raises(ValidationError) as exc:
        AnalysisResponse.model_validate(bad)
    message = sanitized_validation_message(exc.value, prefix="AnalysisResponse")
    assert secret_quote not in message
    assert "candidate_confidence" in message


def test_validation_error_hides_candidate_name() -> None:
    bad = _response(experience_years="oops")
    bad["candidate"]["name"] = "Иван Секретный"  # type: ignore[index]
    with pytest.raises(ValidationError) as exc:
        AnalysisResponse.model_validate(bad)
    message = sanitized_validation_message(exc.value)
    assert "Иван Секретный" not in message


def test_assessment_alone_parses() -> None:
    assessment = VacancyAssessment.model_validate(VALID_ASSESSMENT)
    assert assessment.axes.role is AxisState.MATCH


# --- VacancyPromptView: модель не видит внутренние пороги/cooldown (requirement 2) --


def _vacancy(vacancy_id: str, **overrides: object) -> VacancyConfig:
    data: dict[str, object] = {
        "id": vacancy_id,
        "title": f"Title {vacancy_id}",
        "notification_threshold": 70,
        "min_coverage": 40,
        "report_cooldown_days": 30,
        "active": True,
    }
    data.update(overrides)
    return VacancyConfig.model_validate(data)


def test_vacancy_prompt_view_excludes_internal_fields() -> None:
    """`extra='forbid'` защищает от случайного возврата: пороги физически
    не помещаются в `VacancyPromptView`, даже если кто-то попытается их туда
    подставить (requirement 2)."""
    view = VacancyPromptView.from_config(_vacancy("bdm_edtech_portugal"))
    dumped = view.model_dump()
    assert "notification_threshold" not in dumped
    assert "min_coverage" not in dumped
    assert "report_cooldown_days" not in dumped
    assert "active" not in dumped
    assert dumped["id"] == "bdm_edtech_portugal"


def test_vacancy_prompt_view_forbids_internal_fields_explicitly() -> None:
    with pytest.raises(ValidationError):
        VacancyPromptView.model_validate(
            {"id": "v1", "title": "V1", "notification_threshold": 70}
        )


def test_vacancy_prompt_view_keeps_matching_relevant_fields() -> None:
    vacancy = _vacancy(
        "v1",
        role_aliases=["BDM"],
        must_have=["English"],
        nice_to_have=["EdTech"],
        disqualifiers=["No sales experience"],
        minimum_experience_years=3,
        accepted_locations=["Portugal"],
        accepted_work_modes=["remote", "hybrid"],
    )
    view = VacancyPromptView.from_config(vacancy)
    assert view.role_aliases == ["BDM"]
    assert view.must_have == ["English"]
    assert view.nice_to_have == ["EdTech"]
    assert [item.text for item in view.disqualifiers] == ["No sales experience"]
    assert view.minimum_experience_years == 3
    assert view.accepted_locations == ["Portugal"]
    assert [mode.value for mode in view.accepted_work_modes] == ["remote", "hybrid"]


# --- disqualifiers: ID стабилен и детерминирован (Phase 6.1, требование 2) ---


def test_disqualifiers_get_stable_sequential_ids() -> None:
    vacancy = _vacancy("v1", disqualifiers=["No sales experience", "Internship only"])
    view = VacancyPromptView.from_config(vacancy)
    assert [item.id for item in view.disqualifiers] == ["dq_1", "dq_2"]
    assert [item.text for item in view.disqualifiers] == [
        "No sales experience",
        "Internship only",
    ]


def test_disqualifiers_ids_are_deterministic_across_repeated_builds() -> None:
    vacancy = _vacancy("v1", disqualifiers=["A", "B", "C"])
    first = VacancyPromptView.from_config(vacancy)
    second = VacancyPromptView.from_config(vacancy)
    assert [item.id for item in first.disqualifiers] == [item.id for item in second.disqualifiers]


def test_no_disqualifiers_gives_empty_list() -> None:
    view = VacancyPromptView.from_config(_vacancy("v1"))
    assert view.disqualifiers == []


# --- triggered_disqualifiers: обязательное поле, не bool (Phase 6.1, требование 3/4/6) --


def test_triggered_disqualifiers_required_field_missing_rejected() -> None:
    bad_assessment = {k: v for k, v in VALID_ASSESSMENT.items() if k != "triggered_disqualifiers"}
    bad = dict(VALID_RESPONSE, vacancy_assessments=[bad_assessment])
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_triggered_disqualifiers_empty_list_is_valid() -> None:
    assessment = VacancyAssessment.model_validate(VALID_ASSESSMENT)
    assert assessment.triggered_disqualifiers == []


def test_triggered_disqualifiers_with_id_and_evidence_parses() -> None:
    assessment = VacancyAssessment.model_validate(
        dict(
            VALID_ASSESSMENT,
            triggered_disqualifiers=[
                {"disqualifier_id": "dq_1", "evidence": "only did an internship"}
            ],
        )
    )
    assert assessment.triggered_disqualifiers[0].disqualifier_id == "dq_1"
    assert assessment.triggered_disqualifiers[0].evidence == "only did an internship"


def test_triggered_disqualifiers_plain_bool_rejected() -> None:
    """Requirement 4: один bool непрозрачен и запрещён структурно — поле обязано
    быть списком объектов `{disqualifier_id, evidence}`, а не флагом."""
    bad_assessment = dict(VALID_ASSESSMENT, triggered_disqualifiers=True)
    bad = dict(VALID_RESPONSE, vacancy_assessments=[bad_assessment])
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(bad)


def test_triggered_disqualifier_missing_evidence_rejected() -> None:
    bad_assessment = dict(
        VALID_ASSESSMENT, triggered_disqualifiers=[{"disqualifier_id": "dq_1"}]
    )
    with pytest.raises(ValidationError):
        VacancyAssessment.model_validate(bad_assessment)


def test_triggered_disqualifier_extra_field_forbidden() -> None:
    bad_assessment = dict(
        VALID_ASSESSMENT,
        triggered_disqualifiers=[
            {"disqualifier_id": "dq_1", "evidence": "x", "confidence": 0.9}
        ],
    )
    with pytest.raises(ValidationError):
        VacancyAssessment.model_validate(bad_assessment)


def test_triggered_disqualifier_evidence_preserved_verbatim() -> None:
    quote = "  only did an internship, no paid role  "
    assessment = VacancyAssessment.model_validate(
        dict(
            VALID_ASSESSMENT,
            triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": quote}],
        )
    )
    assert assessment.triggered_disqualifiers[0].evidence == quote  # без нормализации


def test_triggered_disqualifier_evidence_hidden_in_validation_error() -> None:
    """Requirement 8: evidence сработавшего disqualifier не попадает в текст ошибки."""
    secret_quote = "ПЕРСОНАЛЬНАЯ_ЦИТАТА_disqualifier_+357_99_000000"
    bad_assessment = dict(
        VALID_ASSESSMENT,
        role_verdict=0.9,  # невалидное значение, чтобы гарантировать ValidationError
        triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": secret_quote}],
    )
    with pytest.raises(ValidationError) as exc:
        VacancyAssessment.model_validate(bad_assessment)
    message = sanitized_validation_message(exc.value, prefix="VacancyAssessment")
    assert secret_quote not in message


def test_build_vacancy_prompt_views_sorted_by_id_regardless_of_input_order() -> None:
    vacancies = [_vacancy("charlie"), _vacancy("alpha"), _vacancy("bravo")]
    views = build_vacancy_prompt_views(vacancies)
    assert [view.id for view in views] == ["alpha", "bravo", "charlie"]


def test_build_vacancy_prompt_views_deterministic_regardless_of_input_order() -> None:
    """Requirement 3: один и тот же набор вакансий даёт байт-в-байт одинаковую
    сериализацию независимо от порядка на входе (COST_MODEL §3)."""
    a = [_vacancy("charlie"), _vacancy("alpha"), _vacancy("bravo")]
    b = [_vacancy("alpha"), _vacancy("bravo"), _vacancy("charlie")]
    dump_a = [view.model_dump(mode="json") for view in build_vacancy_prompt_views(a)]
    dump_b = [view.model_dump(mode="json") for view in build_vacancy_prompt_views(b)]
    assert dump_a == dump_b


def test_analysis_request_accepts_vacancy_prompt_views() -> None:
    req = AnalysisRequest.model_validate(
        dict(VALID_REQUEST, vacancies=[VacancyPromptView.from_config(_vacancy("v1")).model_dump()])
    )
    assert req.vacancies[0].id == "v1"


# --- ADR-0016: скаляр вместо списка от модели --------------------------------


@pytest.mark.parametrize(
    "field",
    ["roles", "skills", "industries", "languages"],
)
def test_bare_string_is_wrapped_into_single_item_list(field: str) -> None:
    """ADR-0016: DeepSeek отдаёт единственное значение голой строкой.

    На проде это стоило 18 сообщений (все на `candidate.industries`) и стало
    главной причиной `analysis_failed` после фикса `axes.role`.
    """
    profile = CandidateProfile.model_validate({field: "Fintech"})
    assert getattr(profile, field) == ["Fintech"]


def test_bare_string_wrapped_for_enum_list_too() -> None:
    profile = CandidateProfile.model_validate({"work_modes": "remote"})
    assert profile.work_modes == [WorkMode.REMOTE]


def test_bare_string_wrapped_inside_full_response() -> None:
    """Сквозная проверка: ответ, ронявший анализ на проде, теперь валиден."""
    candidate = dict(VALID_RESPONSE["candidate"], industries="EdTech")  # type: ignore[arg-type]
    response = AnalysisResponse.model_validate(dict(VALID_RESPONSE, candidate=candidate))
    assert response.candidate is not None
    assert response.candidate.industries == ["EdTech"]


@pytest.mark.parametrize("field", ["matched", "conflicts", "unknown"])
def test_bare_string_wrapped_in_assessment_lists(field: str) -> None:
    assessment = VacancyAssessment.model_validate(dict(VALID_ASSESSMENT, **{field: "EdTech"}))
    assert getattr(assessment, field) == ["EdTech"]


def test_real_list_still_parses_unchanged() -> None:
    profile = CandidateProfile.model_validate({"industries": ["Fintech", "EdTech"]})
    assert profile.industries == ["Fintech", "EdTech"]


@pytest.mark.parametrize("empty", ["", "   "])
def test_empty_bare_string_still_rejected(empty: str) -> None:
    """Терпимость не изобретает значение: `""` обязан остаться ошибкой (требование 5)."""
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"industries": empty})


@pytest.mark.parametrize("bad", [123, 1.5, True, {"a": 1}, [1, 2]])
def test_non_string_scalar_still_rejected(bad: object) -> None:
    """Коэрсится ТОЛЬКО `str`: остальное по-прежнему падает, а не приводится молча."""
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"industries": bad})


def test_object_lists_stay_strict() -> None:
    """`triggered_disqualifiers`/`evidence` — списки объектов: строка там бессмысленна."""
    with pytest.raises(ValidationError):
        VacancyAssessment.model_validate(dict(VALID_ASSESSMENT, triggered_disqualifiers="none"))
    with pytest.raises(ValidationError):
        AnalysisResponse.model_validate(dict(VALID_RESPONSE, evidence="6 years"))


def test_extra_field_still_forbidden_after_coercion() -> None:
    """ADR-0006 не ослаблен: `extra="forbid"` продолжает отвергать выдуманные поля."""
    with pytest.raises(ValidationError):
        CandidateProfile.model_validate({"industries": "Fintech", "role_fit": 0.92})
