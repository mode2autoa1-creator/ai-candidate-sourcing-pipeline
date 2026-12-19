"""Выходные контракты ДЕТЕРМИНИРОВАННОГО КОДА: результат скоринга и решение gate'а.

Это НЕ ответ модели. Разделение обязанностей (ADR-0006):
- модель отдаёт enum-вердикты и evidence (`domain/analysis.py`);
- относительность и покрытие (ADR-0005) и прохождение quality gate (ADR-0007)
  считает и решает КОД.

Поэтому здесь нет ни одного поля, которым DeepSeek мог бы назначить score или решить
судьбу кандидата: `relevance`/`coverage`/`profile_quality_score` — числа кода, `passed`
ставит код. `message_class = candidate` сам по себе в Talent Pool не отправляет.

Строгие frozen-модели (`_StrictModel`), `extra="forbid"`, диапазоны на местах.
Ошибки валидации форматируются общим `sanitized_validation_message` (`domain/errors.py`)
— входные значения не утекают. Саму формулу скоринга и сам gate тут НЕ реализуем
(Phase 6) — только контракты их результатов.
"""

from typing import Annotated, Self

from pydantic import Field, StrictBool, model_validator

from candidate_parser import GATE_VERSION, SCORING_VERSION
from candidate_parser.domain.base import IdStr, NonEmptyStr, Percent, _StrictModel

# «Насколько подходит по ИЗВЕСТНЫМ осям», 0..100. Float, потому что это
# `100 * earned / available` (ADR-0005) — не обязательно целое.
RelevanceScore = Annotated[float, Field(ge=0.0, le=100.0)]


class ScoringResult(_StrictModel):
    """Результат детерминированного скоринга одной вакансии (ADR-0005).

    Две РАЗДЕЛЬНЫЕ величины, не одна (наивная сумма запрещена):
    - `relevance` — `100 * earned / available` по осям, где состояние != `unknown`;
    - `coverage`  — сколько вообще известно (Σ весов осей != `unknown`), 0..100.

    `unknown` — вне знаменателя, `conflict` — в знаменателе (это реальное
    несоответствие). Поэтому это РАЗНЫЕ списки с разным вкладом в числа, схлопывать
    нельзя. Решение об отчёте (`relevance >= notification_threshold` И
    `coverage >= min_coverage`) принимает Phase 6 — здесь только результат.
    `scoring_version` версионирует формулу (меняется вместе с regression-тестами).
    """

    vacancy_id: IdStr
    scoring_version: str = SCORING_VERSION
    relevance: RelevanceScore
    coverage: Percent
    matched: list[NonEmptyStr] = Field(default_factory=list)
    conflicts: list[NonEmptyStr] = Field(default_factory=list)
    unknown: list[NonEmptyStr] = Field(default_factory=list)

    @model_validator(mode="after")
    def _relevance_zero_when_nothing_known(self) -> Self:
        # Инвариант ADR-0005: при `available == 0` (coverage == 0) relevance = 0.
        # Это не формула скоринга, а защита контракта от бессмысленного результата
        # «relevance = 100 при coverage = 0», который иначе прошёл бы по типам.
        if self.coverage == 0 and self.relevance != 0:
            raise ValueError("relevance must be 0 when coverage is 0")
        return self


class TalentPoolDecision(_StrictModel):
    """Решение quality gate о попадании кандидата в Talent Pool (ADR-0007).

    Решает КОД, не модель (ADR-0006): `message_class = candidate` не означает
    попадания. `profile_quality_score` считает код по таблице `§9.4` из полей,
    подтверждённых evidence (поле без evidence — 0 баллов).

    Здесь только результат гейта: прошёл ли (`passed`) и объяснимая `reason`. Сам
    gate (пороги `candidate_confidence >= 0.85` и `profile_quality_score >= 75` плюс
    обязательные условия `§9.2`) — Phase 6. Полей, которыми модель могла бы назначить
    score или самостоятельно решить о Talent Pool, здесь намеренно нет (требование 4).

    `gate_version` — аудит будущих изменений политики Talent Pool (пороги/
    обязательные условия) независимо от `scoring_version`, который
    версионирует только формулу `relevance`/`coverage` (Phase 6.1). Как и
    `scoring_version` в `ScoringResult`, ставится кодом по умолчанию, не
    моделью.
    """

    passed: StrictBool
    gate_version: str = GATE_VERSION
    profile_quality_score: Percent
    reason: NonEmptyStr
