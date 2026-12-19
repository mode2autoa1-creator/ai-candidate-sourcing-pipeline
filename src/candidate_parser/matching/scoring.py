"""Детерминированный скоринг вакансии: `relevance` + `coverage` (ADR-0005).

Чистые функции (`PROJECT_RULES §3`): вход — enum-вердикты модели
(`VacancyAssessment`) и настройки вакансии (`VacancyConfig`), выход —
`ScoringResult` и вспомогательное решение о пороге уведомления. Не знает про
сеть, SQLite и n8n.

Формула (ADR-0005 / `PROJECT_LOGIC §8.1`, дословно):

    available = сумма весов осей, где состояние != unknown
    earned    = сумма весов осей, где состояние == match
    relevance = 100 * earned / available   (0, если available == 0)
    coverage  = available

`unknown` исключён из знаменателя. `conflict` остаётся в знаменателе — это
настоящее несоответствие и обязано снижать `relevance`, а не исчезать из счёта.
Наивная сумма баллов запрещена (`PROJECT_RULES §5`) — здесь её нет.

Ось `role` — особый случай (ADR-0006, `PROJECT_LOGIC §11.2`). Модель отдаёт
для неё не только `axes.role` (общий трёхзначный формат всех осей), но и более
точный `role_verdict` (`exact`/`related`/`unrelated`/`unknown`), потому что
«похожая роль» — это не то же самое, что «точно такая же», а трёхзначная ось
не может выразить частичный вес. ADR-0006 задаёт фиксированную таблицу
перевода в баллы, и её применяет код, а не модель:

    exact     → earned += вес role,       available += вес role
    related   → earned += вес role * 0.6, available += вес role
    unrelated → earned += 0,              available += вес role  (hard conflict)
    unknown   → earned += 0,              available += 0

Поэтому для оси `role` формула ниже читает `role_verdict`, а не `axes.role`:
`role_verdict` строго более информативен (несёт различие exact/related,
которое `axes.role` огрубляет до одного `match`) и однозначно задаёт то же
match/conflict/unknown деление, что и остальные пять осей. Обе величины
до сих пор — часть контракта ответа модели (`axes.role` остаётся в схеме и не
трогается), но численную формулу считает `role_verdict`.

Disqualifiers (Phase 6.1) — отдельный канал, не смешанный с осями. Раньше
(Phase 6) единственным способом просигналить disqualifier вакансии считался
любой axis conflict — допущение, зафиксированное как открытый вопрос.
Контракт получил явное поле `VacancyAssessment.triggered_disqualifiers`
(список `{disqualifier_id, evidence}`, ссылающийся на пронумерованные
`VacancyPromptView.disqualifiers`), поэтому обычный конфликт оси (`§18`,
несовпадение по known-данным) и сработавший disqualifier (`§7`, явно
заданное рекрутером исключающее условие) теперь различимы и проверяются
раздельно (`has_hard_conflict` / `has_triggered_disqualifier`).
"""

from dataclasses import dataclass
from fractions import Fraction

from candidate_parser.domain.analysis import AnalysisResponse, VacancyAssessment
from candidate_parser.domain.enums import AxisState, RoleVerdict
from candidate_parser.domain.models import VacancyConfig
from candidate_parser.domain.results import ScoringResult

# Веса осей (`PROJECT_LOGIC §8`, таблица «Веса критериев» — совпадает с
# `tests/fixtures/scoring_profiles.json::_weights`). `VacancyConfig` не несёт
# переопределения весов по вакансии — текущие контракты (Phase 1) такого поля
# не заводят, поэтому таблица фиксированная, а не настраиваемая.
AXIS_WEIGHTS: dict[str, int] = {
    "role": 35,
    "must_have": 25,
    "experience": 15,
    "industry": 10,
    "location": 10,
    "language": 5,
}

# Оси, которые считаются напрямую по `axes.<name>` (все, кроме `role` —
# у неё отдельная, более точная таблица через `role_verdict`, см. докстринг
# модуля и ADR-0006).
_DIRECT_AXES = tuple(name for name in AXIS_WEIGHTS if name != "role")

# ADR-0006, буквально: множитель заработанных баллов оси `role` по вердикту.
# `Fraction`, а не `float`: 35 * 0.6 в двоичной floating-point арифметике не
# обязано быть ровно 21 — точная рациональная арифметика убирает этот риск,
# `float` появляется только один раз, в самом конце деления на `available`.
_ROLE_VERDICT_MULTIPLIER: dict[RoleVerdict, Fraction] = {
    RoleVerdict.EXACT: Fraction(1, 1),
    RoleVerdict.RELATED: Fraction(3, 5),
    RoleVerdict.UNRELATED: Fraction(0, 1),
}


def score_assessment(assessment: VacancyAssessment) -> ScoringResult:
    """Считает `ScoringResult` одной вакансии из осевых вердиктов модели.

    `matched`/`conflicts`/`unknown` копируются из ответа модели в
    каноническом (отсортированном) порядке: воспроизводимость результата не
    должна зависеть от порядка, в котором модель перечислила строки
    (детерминированный порядок причин, requirement 4).
    """
    axes = assessment.axes
    available = 0
    earned = Fraction(0)

    role_weight = AXIS_WEIGHTS["role"]
    if assessment.role_verdict != RoleVerdict.UNKNOWN:
        available += role_weight
        earned += role_weight * _ROLE_VERDICT_MULTIPLIER[assessment.role_verdict]

    for axis_name in _DIRECT_AXES:
        weight = AXIS_WEIGHTS[axis_name]
        state = getattr(axes, axis_name)
        if state == AxisState.UNKNOWN:
            continue
        available += weight
        if state == AxisState.MATCH:
            earned += weight

    relevance = 0.0 if available == 0 else float(100 * earned / available)

    return ScoringResult(
        vacancy_id=assessment.vacancy_id,
        relevance=relevance,
        coverage=available,
        matched=sorted(assessment.matched),
        conflicts=sorted(assessment.conflicts),
        unknown=sorted(assessment.unknown),
    )


def score_response(response: AnalysisResponse) -> list[ScoringResult]:
    """Считает `ScoringResult` для каждой оценённой вакансии из ответа модели.

    Порядок результатов — по `vacancy_id` (детерминированный порядок
    результатов, requirement 4), а не по порядку `vacancy_assessments` в
    ответе модели.
    """
    ordered = sorted(response.vacancy_assessments, key=lambda a: a.vacancy_id)
    return [score_assessment(assessment) for assessment in ordered]


def has_hard_conflict(assessment: VacancyAssessment) -> bool:
    """True, если хотя бы одна ОСЬ в состоянии `conflict` (ADR-0005, `§18`).

    Для `role` источник — `role_verdict == unrelated` (ADR-0006: это её
    конфликтное состояние), для остальных пяти осей — `axes.<name> ==
    conflict` напрямую.

    Это ОБЫЧНЫЙ конфликт оси (несовпадение по known-данным: локация, опыт,
    язык и т.п.) — он влияет на `relevance` через саму формулу (ось остаётся
    в знаменателе, earned не растёт) и на `NotificationEligibility` как
    отдельный hard gate. Он НЕ является и не подменяет собой disqualifier
    вакансии: для этого есть отдельный явный канал —
    `assessment.triggered_disqualifiers` (`TriggeredDisqualifier`, Phase 6.1,
    см. `has_triggered_disqualifier` ниже). Раньше (Phase 6) это различие не
    было проведено — единственным каналом для disqualifier считался любой
    axis conflict; исправлено, когда контракт получил отдельное поле.
    """
    if assessment.role_verdict == RoleVerdict.UNRELATED:
        return True
    axes = assessment.axes
    return any(getattr(axes, axis) == AxisState.CONFLICT for axis in _DIRECT_AXES)


def has_triggered_disqualifier(assessment: VacancyAssessment) -> bool:
    """True, если сработало хотя бы одно исключающее условие вакансии.

    Источник истины — `assessment.triggered_disqualifiers` (Phase 6.1):
    явный список `{disqualifier_id, evidence}`, а не вывод из состояния
    обычных осей. `disqualifier_id` каждого элемента уже проверен на
    принадлежность отправленному набору на границе `integrations/n8n_client.py`
    (requirement 5) — здесь достаточно проверить непустоту списка, решение о
    ЗНАЧЕНИИ конкретного `disqualifier_id` эта функция не принимает (их может
    быть несколько, разных вакансий не бывает — список уже отфильтрован по
    текущей вакансии моделью).
    """
    return bool(assessment.triggered_disqualifiers)


@dataclass(frozen=True, slots=True)
class NotificationEligibility:
    """«Прошла бы эта вакансия disqualifier/hard-gate/relevance/coverage» — без cooldown.

    Это НЕ полное решение об отправке отчёта (`PROJECT_LOGIC §8 шаг 11`): туда
    входят ещё `candidate_confidence` (величина уровня кандидата, а не
    вакансии — считается один раз для всех его вакансий) и
    `report_cooldown_days` (требует SQLite и дедупликации отправленных
    отчётов — Phase 7). Здесь — только та часть формулы, которая целиком
    вычислима из `ScoringResult` + `VacancyConfig`, без I/O.
    """

    eligible: bool
    # "disqualifier" | "conflict" | "coverage" | "relevance"; None, если eligible
    reason: str | None


def evaluate_notification_eligibility(
    assessment: VacancyAssessment, scoring: ScoringResult, vacancy: VacancyConfig
) -> NotificationEligibility:
    """Часть формулы `PROJECT_LOGIC §8 шаг 11`, вычислимая без SQLite.

    Порядок проверки детерминирован и приоритизирован (requirement 4):

    1. triggered disqualifier — явное, намеренно заданное рекрутером
       исключающее условие (`§7`); самый авторитетный сигнал из всех, не
       смешивается с обычным конфликтом оси (Phase 6.1: убрано допущение
       «любой axis conflict = disqualifier», см. `has_hard_conflict`);
    2. hard conflict оси — качественное несоответствие важнее любого порога;
    3. `coverage < min_coverage` — защита от «одного совпавшего слова»
       (ADR-0005/`§18`), проверяется раньше `relevance`, потому что именно
       она ловит этот случай (relevance может быть 100 при coverage 35);
    4. `relevance < notification_threshold` — достижимо и без hard conflict:
       `role_verdict == related` даёт `relevance < 100`, не будучи конфликтом.

    Проверяет `assessment` напрямую (не `scoring.conflicts`): `role_verdict`/
    `axes`/`triggered_disqualifiers` — источник истины (ADR-0006), а списки
    `matched`/`conflicts`/`unknown` в `ScoringResult` — вспомогательное
    текстовое пояснение, которое контракт не обязывает быть 1:1
    согласованным по числу с осями.
    """
    if has_triggered_disqualifier(assessment):
        return NotificationEligibility(eligible=False, reason="disqualifier")
    if has_hard_conflict(assessment):
        return NotificationEligibility(eligible=False, reason="conflict")
    if scoring.coverage < vacancy.min_coverage:
        return NotificationEligibility(eligible=False, reason="coverage")
    if scoring.relevance < vacancy.notification_threshold:
        return NotificationEligibility(eligible=False, reason="relevance")
    return NotificationEligibility(eligible=True, reason=None)
