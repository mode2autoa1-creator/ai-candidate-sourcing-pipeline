"""Тесты выходных контрактов кода: `ScoringResult` и `TalentPoolDecision` (Phase 1).

Проверяем:
- ADR-0005: relevance и coverage — раздельные величины, границы диапазонов,
  различие `conflict`/`unknown`, инвариант «coverage == 0 → relevance == 0»;
- ADR-0007: код (не модель) решает о Talent Pool — запрещённые поля отвергаются;
- строгость: `extra="forbid"`, strict-типы, frozen, стабильная сериализация.
"""

import pytest
from pydantic import ValidationError

from candidate_parser import GATE_VERSION, SCORING_VERSION
from candidate_parser.domain.results import ScoringResult, TalentPoolDecision

# --- фикстуры ----------------------------------------------------------------

VALID_SCORING = {
    "vacancy_id": "bdm_edtech_portugal",
    "relevance": 87.5,
    "coverage": 65,
    "matched": ["Business development", "EdTech"],
    "conflicts": ["Location"],
    "unknown": ["English level"],
}

VALID_DECISION = {
    "passed": True,
    "profile_quality_score": 82,
    "reason": "candidate_confidence 0.91 and profile_quality_score 82 pass the gate",
}


# --- ScoringResult: позитив и умолчания --------------------------------------


def test_scoring_result_parses() -> None:
    result = ScoringResult.model_validate(VALID_SCORING)
    assert result.relevance == 87.5
    assert result.coverage == 65
    assert result.scoring_version == SCORING_VERSION


def test_scoring_version_default_applied() -> None:
    assert ScoringResult.model_validate(VALID_SCORING).scoring_version == "scoring-v1"


def test_scoring_empty_lists_default() -> None:
    result = ScoringResult.model_validate(
        {"vacancy_id": "x", "relevance": 0, "coverage": 0}
    )
    assert result.matched == [] and result.conflicts == [] and result.unknown == []


# --- ScoringResult: границы диапазонов ---------------------------------------


def test_relevance_full_scale_boundaries() -> None:
    assert ScoringResult.model_validate(dict(VALID_SCORING, relevance=100.0)).relevance == 100.0
    assert ScoringResult.model_validate(dict(VALID_SCORING, relevance=0.0)).relevance == 0.0


def test_coverage_full_scale_boundaries() -> None:
    assert ScoringResult.model_validate(dict(VALID_SCORING, coverage=100)).coverage == 100
    # coverage == 0 требует relevance == 0 (инвариант ADR-0005), проверяется отдельно.
    zero = ScoringResult.model_validate(dict(VALID_SCORING, coverage=0, relevance=0))
    assert zero.coverage == 0


def test_relevance_below_range_rejected() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, relevance=-0.1))


def test_relevance_above_range_rejected() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, relevance=100.01))


def test_coverage_below_range_rejected() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, coverage=-1))


def test_coverage_above_range_rejected() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, coverage=101))


def test_coverage_float_rejected_strict_int() -> None:
    # coverage — строгий int; float не приводится молча.
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, coverage=65.0))


def test_coverage_string_rejected_strict_int() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, coverage="65"))


# --- ScoringResult: инвариант «нечего знать → relevance 0» (ADR-0005) --------


def test_zero_coverage_forces_zero_relevance() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, coverage=0, relevance=100.0))


def test_zero_coverage_with_zero_relevance_ok() -> None:
    result = ScoringResult.model_validate(dict(VALID_SCORING, coverage=0, relevance=0.0))
    assert result.relevance == 0.0


# --- ScoringResult: conflict ≠ unknown (ADR-0005) ----------------------------


def test_conflict_and_unknown_are_separate_lists() -> None:
    result = ScoringResult.model_validate(
        dict(VALID_SCORING, conflicts=["Location"], unknown=["English level"])
    )
    # Списки не смешиваются: конфликт (в знаменателе) и unknown (вне) различимы.
    assert result.conflicts == ["Location"]
    assert result.unknown == ["English level"]
    assert set(result.conflicts).isdisjoint(result.unknown)


# --- ScoringResult: строгость и запрещённые поля -----------------------------


def test_scoring_forbids_model_assigned_score() -> None:
    # Модель не назначает итоговый score/role_fit — extra="forbid" отвергает.
    for extra in ({"match_score": 90}, {"role_fit": 0.9}, {"final_score": 88}):
        with pytest.raises(ValidationError):
            ScoringResult.model_validate(dict(VALID_SCORING, **extra))


def test_scoring_vacancy_id_pattern_enforced() -> None:
    with pytest.raises(ValidationError):
        ScoringResult.model_validate(dict(VALID_SCORING, vacancy_id="BDM Portugal"))


def test_scoring_result_is_frozen() -> None:
    result = ScoringResult.model_validate(VALID_SCORING)
    with pytest.raises(ValidationError):
        result.relevance = 10.0  # type: ignore[misc]


# --- TalentPoolDecision: позитив и границы -----------------------------------


def test_decision_parses() -> None:
    decision = TalentPoolDecision.model_validate(VALID_DECISION)
    assert decision.passed is True
    assert decision.profile_quality_score == 82


def test_gate_version_default_applied() -> None:
    assert TalentPoolDecision.model_validate(VALID_DECISION).gate_version == GATE_VERSION
    assert TalentPoolDecision.model_validate(VALID_DECISION).gate_version == "gate-v1"


def test_gate_version_can_be_overridden_explicitly() -> None:
    decision = TalentPoolDecision.model_validate(dict(VALID_DECISION, gate_version="gate-v2"))
    assert decision.gate_version == "gate-v2"


def test_decision_failed_with_reason() -> None:
    decision = TalentPoolDecision.model_validate(
        {"passed": False, "profile_quality_score": 40, "reason": "profile_quality_score below 75"}
    )
    assert decision.passed is False
    assert "75" in decision.reason


def test_quality_score_boundaries() -> None:
    assert TalentPoolDecision.model_validate(dict(VALID_DECISION, profile_quality_score=0))
    assert TalentPoolDecision.model_validate(dict(VALID_DECISION, profile_quality_score=100))


def test_quality_score_below_range_rejected() -> None:
    with pytest.raises(ValidationError):
        TalentPoolDecision.model_validate(dict(VALID_DECISION, profile_quality_score=-1))


def test_quality_score_above_range_rejected() -> None:
    with pytest.raises(ValidationError):
        TalentPoolDecision.model_validate(dict(VALID_DECISION, profile_quality_score=101))


def test_passed_strict_bool_rejects_string() -> None:
    with pytest.raises(ValidationError):
        TalentPoolDecision.model_validate(dict(VALID_DECISION, passed="true"))


def test_passed_strict_bool_rejects_int() -> None:
    with pytest.raises(ValidationError):
        TalentPoolDecision.model_validate(dict(VALID_DECISION, passed=1))


def test_reason_required_non_empty() -> None:
    with pytest.raises(ValidationError):
        TalentPoolDecision.model_validate(
            {"passed": True, "profile_quality_score": 80, "reason": ""}
        )


def test_reason_blank_rejected() -> None:
    with pytest.raises(ValidationError):
        TalentPoolDecision.model_validate(
            {"passed": True, "profile_quality_score": 80, "reason": "   "}
        )


# --- TalentPoolDecision: модель не решает о Talent Pool (ADR-0006/0007) ------


def test_decision_forbids_model_recommendation() -> None:
    # Ни модель, ни её поля не решают — extra="forbid" отвергает такие поля.
    for extra in ({"talent_pool_recommended": True}, {"candidate_confidence": 0.9}):
        with pytest.raises(ValidationError):
            TalentPoolDecision.model_validate(dict(VALID_DECISION, **extra))


def test_decision_is_frozen() -> None:
    decision = TalentPoolDecision.model_validate(VALID_DECISION)
    with pytest.raises(ValidationError):
        decision.passed = False  # type: ignore[misc]


# --- Стабильная сериализация -------------------------------------------------


def test_scoring_serialization_stable() -> None:
    result = ScoringResult.model_validate(VALID_SCORING)
    assert result.model_dump_json() == result.model_dump_json()
    # Ключи в детерминированном порядке объявления полей.
    assert list(result.model_dump().keys()) == [
        "vacancy_id",
        "scoring_version",
        "relevance",
        "coverage",
        "matched",
        "conflicts",
        "unknown",
    ]


def test_decision_serialization_stable() -> None:
    decision = TalentPoolDecision.model_validate(VALID_DECISION)
    assert decision.model_dump_json() == decision.model_dump_json()
    assert list(decision.model_dump().keys()) == [
        "passed",
        "gate_version",
        "profile_quality_score",
        "reason",
    ]
