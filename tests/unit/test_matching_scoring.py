"""Тесты `matching/scoring.py`: формула ADR-0005, `role_verdict` (ADR-0006),
детерминизм, hard gate.

Ключевой regression-тест — все 6 профилей `tests/fixtures/scoring_profiles.json`
(`PROJECT_LOGIC §17`/`§18`, `PROJECT_RULES §8`): он не должен краснеть никогда.
"""

import json
from pathlib import Path

import pytest

from candidate_parser.domain.analysis import AnalysisResponse, VacancyAssessment
from candidate_parser.domain.models import VacancyConfig
from candidate_parser.matching.scoring import (
    AXIS_WEIGHTS,
    evaluate_notification_eligibility,
    has_hard_conflict,
    has_triggered_disqualifier,
    score_assessment,
    score_response,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
SCORING_PROFILES = json.loads((FIXTURES_DIR / "scoring_profiles.json").read_text())

# Оси, кроме `role` — она в фикстурах представлена только `axes.role`, а
# формула считает её вклад по `role_verdict` (ADR-0006). Профили фикстуры
# описывают только полный ("match") или отсутствующий ("unknown") вклад роли,
# поэтому `role_verdict` для них однозначно выводится из `axes.role`.
_ROLE_VERDICT_FROM_AXIS_ROLE = {"match": "exact", "conflict": "unrelated", "unknown": "unknown"}


def _assessment(
    vacancy_id: str,
    axes: dict[str, str],
    role_verdict: str | None = None,
    triggered_disqualifiers: list[dict[str, str]] | None = None,
) -> VacancyAssessment:
    # role_verdict по умолчанию выводится из `axes["role"]` по таблице ADR-0006
    # (exact/unrelated/unknown — без промежуточного "related", которого в
    # трёхзначном `axes.role` нет места выразить). Явный `role_verdict`
    # позволяет тестам моделировать частичный вес ("related").
    resolved_verdict = role_verdict or _ROLE_VERDICT_FROM_AXIS_ROLE[axes["role"]]
    return VacancyAssessment.model_validate(
        {
            "vacancy_id": vacancy_id,
            "role_verdict": resolved_verdict,
            "axes": axes,
            "matched": [],
            "conflicts": [],
            "unknown": [],
            "triggered_disqualifiers": triggered_disqualifiers or [],
        }
    )


def _vacancy(vacancy_id: str, notification_threshold: int, min_coverage: int) -> VacancyConfig:
    return VacancyConfig.model_validate(
        {
            "id": vacancy_id,
            "title": "Test vacancy",
            "notification_threshold": notification_threshold,
            "min_coverage": min_coverage,
        }
    )


# --- regression: 6 профилей `PROJECT_LOGIC §8.1` (не должен краснеть) --------


@pytest.mark.regression
@pytest.mark.parametrize(
    "profile",
    SCORING_PROFILES["profiles"],
    ids=[p["id"] for p in SCORING_PROFILES["profiles"]],
)
def test_scoring_profiles_regression(profile: dict[str, object]) -> None:
    vacancy_meta = SCORING_PROFILES["_vacancy"]
    vacancy = _vacancy(
        vacancy_meta["id"],
        vacancy_meta["notification_threshold"],
        vacancy_meta["min_coverage"],
    )
    assessment = _assessment(
        vacancy_meta["id"],
        profile["axes"],  # type: ignore[arg-type]
        triggered_disqualifiers=profile["triggered_disqualifiers"],  # type: ignore[arg-type]
    )
    scoring = score_assessment(assessment)
    expect = profile["expect"]  # type: ignore[index]

    assert scoring.relevance == pytest.approx(expect["relevance"])  # type: ignore[index]
    assert scoring.coverage == expect["coverage"]  # type: ignore[index]

    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    expected_decision = expect["decision"]  # type: ignore[index]
    assert eligibility.eligible == (expected_decision == "report")
    if expected_decision == "no_report":
        assert eligibility.reason == expect["reason"]  # type: ignore[index]
    else:
        assert eligibility.reason is None


# --- формула: границы 0/100, unknown, conflict -------------------------------


def test_all_axes_match_gives_full_relevance_and_coverage() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    scoring = score_assessment(_assessment("v", axes))
    assert scoring.relevance == 100.0
    assert scoring.coverage == 100


def test_all_axes_unknown_gives_zero_relevance_and_coverage() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    scoring = score_assessment(_assessment("v", axes))
    assert scoring.relevance == 0.0
    assert scoring.coverage == 0


def test_all_axes_conflict_gives_zero_relevance_full_coverage() -> None:
    # conflict остаётся в знаменателе (ADR-0005): available == 100, earned == 0.
    # role: "conflict" в трёхзначной оси эквивалентен role_verdict=unrelated.
    axes = dict.fromkeys(AXIS_WEIGHTS, "conflict")
    scoring = score_assessment(_assessment("v", axes))
    assert scoring.relevance == 0.0
    assert scoring.coverage == 100


def test_unknown_excluded_from_denominator_conflict_included() -> None:
    # role=match (35), language=conflict (5), остальное unknown.
    axes = {
        "role": "match",
        "must_have": "unknown",
        "experience": "unknown",
        "industry": "unknown",
        "location": "unknown",
        "language": "conflict",
    }
    scoring = score_assessment(_assessment("v", axes))
    assert scoring.coverage == 40  # 35 (role) + 5 (language), unknown вне знаменателя
    assert scoring.relevance == pytest.approx(100 * 35 / 40)


def test_matched_conflicts_unknown_are_sorted_regardless_of_model_order() -> None:
    assessment = VacancyAssessment.model_validate(
        {
            "vacancy_id": "v",
            "role_verdict": "unknown",
            "axes": dict.fromkeys(AXIS_WEIGHTS, "unknown"),
            "matched": ["EdTech", "Portugal"],
            "conflicts": ["Location", "Age"],
            "unknown": ["English level", "Availability"],
            "triggered_disqualifiers": [],
        }
    )
    scoring = score_assessment(assessment)
    assert scoring.matched == ["EdTech", "Portugal"]
    assert scoring.conflicts == ["Age", "Location"]
    assert scoring.unknown == ["Availability", "English level"]


# --- role_verdict: таблица ADR-0006 (exact/related/unrelated/unknown) -------


def test_role_verdict_exact_gives_full_role_weight() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    scoring = score_assessment(_assessment("v", axes, role_verdict="exact"))
    assert scoring.coverage == 35
    assert scoring.relevance == 100.0


def test_role_verdict_related_gives_sixty_percent_role_weight() -> None:
    # ADR-0006: related → earned += вес role * 0.6, available += вес role целиком.
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    scoring = score_assessment(_assessment("v", axes, role_verdict="related"))
    assert scoring.coverage == 35  # available не уменьшается, related — не unknown
    assert scoring.relevance == pytest.approx(60.0)  # earned = 35*0.6 = 21; 100*21/35 = 60


def test_role_verdict_unrelated_is_hard_conflict_zero_earned_full_available() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    scoring = score_assessment(_assessment("v", axes, role_verdict="unrelated"))
    assert scoring.coverage == 35  # unrelated остаётся в знаменателе — реальный conflict
    assert scoring.relevance == 0.0


def test_role_verdict_unknown_excludes_role_from_denominator() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    axes["language"] = "match"
    scoring = score_assessment(_assessment("v", axes, role_verdict="unknown"))
    assert scoring.coverage == 5  # только language; role вне знаменателя целиком
    assert scoring.relevance == 100.0


def test_related_role_verdict_can_block_on_relevance_without_any_conflict() -> None:
    # Ни одна ось не в conflict (role_verdict=related — не unrelated), но
    # relevance всё равно может уйти ниже порога: hard-conflict гейт здесь не
    # срабатывает, блокирует именно порог relevance (requirement: reason
    # "relevance" достижим независимо от reason "conflict").
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    axes["language"] = "match"
    assessment = _assessment("v", axes, role_verdict="related")
    scoring = score_assessment(assessment)
    assert scoring.coverage == 40  # 35 (role) + 5 (language)
    assert scoring.relevance == pytest.approx(65.0)  # earned = 21 + 5 = 26; 100*26/40 = 65

    assert has_hard_conflict(assessment) is False
    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    assert eligibility.eligible is False
    assert eligibility.reason == "relevance"


# --- hard gate: conflict блокирует независимо от порогов --------------------


def test_has_hard_conflict_true_when_any_axis_conflicts() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    axes["language"] = "conflict"
    assert has_hard_conflict(_assessment("v", axes)) is True


def test_has_hard_conflict_true_when_role_verdict_unrelated() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    assert has_hard_conflict(_assessment("v", axes, role_verdict="unrelated")) is True


def test_has_hard_conflict_false_without_conflict_axis() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    axes["language"] = "unknown"
    assert has_hard_conflict(_assessment("v", axes)) is False


def test_hard_conflict_blocks_notification_even_above_all_thresholds() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    axes["language"] = "conflict"
    assessment = _assessment("v", axes)
    scoring = score_assessment(assessment)
    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    assert eligibility.eligible is False
    assert eligibility.reason == "conflict"


# --- disqualifier: отдельный канал, не смешан с обычным conflict (Phase 6.1) --


def test_ordinary_axis_conflict_is_not_a_triggered_disqualifier() -> None:
    """Убрано допущение «любой axis conflict = disqualifier» (Phase 6.1,
    требование 1): обычный конфликт оси не включает `triggered_disqualifiers`."""
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    axes["language"] = "conflict"
    assessment = _assessment("v", axes)  # triggered_disqualifiers по умолчанию []
    assert has_hard_conflict(assessment) is True
    assert has_triggered_disqualifier(assessment) is False


def test_role_verdict_unrelated_is_not_a_triggered_disqualifier() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    assessment = _assessment("v", axes, role_verdict="unrelated")
    assert has_hard_conflict(assessment) is True
    assert has_triggered_disqualifier(assessment) is False


def test_has_triggered_disqualifier_true_when_list_non_empty() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")  # ни один axis не в conflict
    assessment = _assessment(
        "v",
        axes,
        triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "internship only"}],
    )
    assert has_hard_conflict(assessment) is False  # обычных конфликтов нет
    assert has_triggered_disqualifier(assessment) is True


def test_valid_disqualifier_blocks_eligibility_even_with_perfect_score() -> None:
    """Требование 8: валидный сработавший disqualifier блокирует gate, даже
    когда relevance/coverage полностью проходят пороги и нет ни одного
    обычного axis conflict."""
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    assessment = _assessment(
        "v",
        axes,
        triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "internship only"}],
    )
    scoring = score_assessment(assessment)
    assert scoring.relevance == 100.0
    assert scoring.coverage == 100

    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    assert eligibility.eligible is False
    assert eligibility.reason == "disqualifier"


def test_disqualifier_takes_priority_over_ordinary_conflict_reason() -> None:
    """Порядок приоритета (requirement 4): disqualifier проверяется раньше
    hard conflict, даже если оба присутствуют одновременно."""
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    axes["language"] = "conflict"  # обычный hard conflict тоже есть
    assessment = _assessment(
        "v",
        axes,
        triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "internship only"}],
    )
    scoring = score_assessment(assessment)
    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    assert eligibility.eligible is False
    assert eligibility.reason == "disqualifier"


# --- недостаточное coverage защищает от «одного совпавшего слова» -----------


def test_low_coverage_blocks_even_with_full_relevance() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "unknown")
    axes["role"] = "match"  # relevance = 100, coverage = 35 < 40
    assessment = _assessment("v", axes)
    scoring = score_assessment(assessment)
    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    assert eligibility.eligible is False
    assert eligibility.reason == "coverage"


def test_unrelated_role_blocks_with_sufficient_coverage() -> None:
    axes = {
        "role": "conflict",  # role_verdict=unrelated, выведется автоматически
        "must_have": "conflict",
        "experience": "match",
        "industry": "unknown",
        "location": "unknown",
        "language": "unknown",
    }
    # available = 35 (role) + 25 (must_have) + 15 (experience) = 75 >= min_coverage
    # earned = 0 (unrelated) + 0 (conflict) + 15 (match) = 15 -> relevance = 20
    assessment = _assessment("v", axes)
    scoring = score_assessment(assessment)
    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    assert eligibility.eligible is False
    assert eligibility.reason == "conflict"  # hard conflict проверяется раньше порогов


# --- прямой конфликт локации (`docs/phases/phase-6.md` acceptance) ----------


def test_direct_location_conflict_lowers_relevance_and_blocks_as_hard_gate() -> None:
    axes = dict.fromkeys(AXIS_WEIGHTS, "match")
    axes["location"] = "conflict"
    assessment = _assessment("v", axes)
    scoring = score_assessment(assessment)
    assert scoring.coverage == 100  # location остаётся в знаменателе
    assert scoring.relevance == pytest.approx(90.0)  # earned = 100 - 10 (location)

    vacancy = _vacancy("v", notification_threshold=70, min_coverage=40)
    eligibility = evaluate_notification_eligibility(assessment, scoring, vacancy)
    # Даже 90 >= notification_threshold не спасает: прямой конфликт — hard gate.
    assert eligibility.eligible is False
    assert eligibility.reason == "conflict"


# --- воспроизводимость и детерминированный порядок ---------------------------


def test_score_assessment_is_reproducible() -> None:
    axes = {
        "role": "match",
        "must_have": "match",
        "experience": "unknown",
        "industry": "conflict",
        "location": "unknown",
        "language": "unknown",
    }
    assessment = _assessment("v", axes)
    first = score_assessment(assessment)
    second = score_assessment(assessment)
    assert first == second


def test_score_response_orders_by_vacancy_id_regardless_of_input_order() -> None:
    response = AnalysisResponse.model_validate(
        {
            "message_class": "candidate",
            "candidate_confidence": 0.9,
            "language": "en",
            "vacancy_assessments": [
                {
                    "vacancy_id": "zeta_role",
                    "role_verdict": "unknown",
                    "axes": dict.fromkeys(AXIS_WEIGHTS, "unknown"),
                    "triggered_disqualifiers": [],
                },
                {
                    "vacancy_id": "alpha_role",
                    "role_verdict": "unknown",
                    "axes": dict.fromkeys(AXIS_WEIGHTS, "unknown"),
                    "triggered_disqualifiers": [],
                },
            ],
        }
    )
    results = score_response(response)
    assert [r.vacancy_id for r in results] == ["alpha_role", "zeta_role"]
