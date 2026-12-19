"""Прогон префильтра на `tests/fixtures/messages_corpus.json` (Phase 4).

`PROJECT_RULES §8`: «контрпримеры префильтра из `PROJECT_LOGIC §8` шаг 4 →
проходят в анализ» — обязательный regression-тест, который не должен краснеть
никогда. Acceptance `docs/phases/phase-4.md`: потеря кандидатов ≤ 2 из 17.
"""

import json
from pathlib import Path

import pytest

from candidate_parser.config import load_filters
from candidate_parser.domain.enums import PrefilterDecision
from candidate_parser.filtering import evaluate_prefilter

REPO = Path(__file__).resolve().parents[2]
CONFIG = load_filters(REPO / "config" / "filters.example.yaml")
CORPUS = json.loads((REPO / "tests" / "fixtures" / "messages_corpus.json").read_text())["messages"]

MAX_CANDIDATE_LOSS = 2


def _decision(text: str) -> PrefilterDecision:
    return evaluate_prefilter(text, CONFIG).decision


def test_corpus_fixture_shape_is_intact() -> None:
    # Защита самой фикстуры от порчи, тем же приёмом, что и test_smoke.py для
    # scoring_profiles.json: 17 кандидатов, 5 из них — ловушки ADR-0009.
    candidates = [m for m in CORPUS if m["expect_analyze"]]
    traps = [m for m in CORPUS if m["trap"]]
    assert len(candidates) == 17
    assert len(traps) == 5
    assert all(m["trap"] and m["expect_analyze"] for m in traps)


@pytest.mark.regression
def test_candidate_loss_within_budget() -> None:
    """Потеря кандидатов на корпусе ≤ 2 из 17 (`docs/phases/phase-4.md` acceptance)."""
    candidates = [m for m in CORPUS if m["expect_analyze"]]
    lost = [m["id"] for m in candidates if _decision(m["text"]) == PrefilterDecision.REJECT]

    assert len(lost) <= MAX_CANDIDATE_LOSS, f"потеряны кандидаты: {lost}"


@pytest.mark.regression
def test_all_adr_0009_traps_are_not_rejected() -> None:
    """5 контрпримеров (`trap: true`) обязаны пройти в анализ, не быть отклонены.

    Это и есть содержание ADR-0009: `vacancy`/`обучение`/`курсы`/`агентство`/
    `резюме` — не veto. Трактовка негатива как veto теряла 4 из 17 (24%);
    здесь фиксируется, что регресс к этому поведению не пройдёт тесты.
    """
    traps = [m for m in CORPUS if m["trap"]]
    rejected = [m["id"] for m in traps if _decision(m["text"]) == PrefilterDecision.REJECT]

    assert rejected == []


def _by_label(label: str) -> list[object]:
    return [m for m in CORPUS if m["label"] == label]


@pytest.mark.parametrize("message", _by_label("vacancy"), ids=lambda m: m["id"])
def test_vacancies_are_rejected(message) -> None:
    assert _decision(message["text"]) == PrefilterDecision.REJECT


@pytest.mark.parametrize("message", _by_label("agency"), ids=lambda m: m["id"])
def test_agencies_are_rejected(message) -> None:
    assert _decision(message["text"]) == PrefilterDecision.REJECT


@pytest.mark.parametrize("message", _by_label("ad"), ids=lambda m: m["id"])
def test_ads_are_rejected(message) -> None:
    assert _decision(message["text"]) == PrefilterDecision.REJECT
