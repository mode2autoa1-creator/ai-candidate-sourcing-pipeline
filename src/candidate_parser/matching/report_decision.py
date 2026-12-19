"""Гейтящая часть формулы отправки отчёта, вычислимая без SQLite (`PROJECT_LOGIC
§8 шаг 11`):

    send_report =
            candidate_confidence >= 0.75
        AND relevance/coverage/hard-conflict/disqualifier по вакансии   # matching/scoring.py
        AND report_cooldown_days (дедуп `sent_reports`)   # services/report_delivery.py

Эта функция считает первые два условия и строит `CandidateReport` (Phase 7.1,
`matching/report.py::build_candidate_report`) СРЕДИ ТОЛЬКО вакансий, прошедших
`evaluate_notification_eligibility` (Phase 6.1) — закрывает открытый вопрос,
зафиксированный в Phase 7.1 (`docs/phases/phase-7.md`): `build_candidate_report`
сам по себе НЕ гейтит содержимое (сознательно, «отчёт — не автоматический
судья»), а эта функция — тот самый гейтящий вызывающий код, который Phase 7.1
явно предвидела и не строила. Вакансия со сработавшим disqualifier или прямым
конфликтом никогда не станет `best_match`/`additional_match` результата этой
функции, даже если у неё формально самый высокий `relevance`.

`report_cooldown_days` (третье условие формулы) сюда сознательно НЕ входит —
не только потому что требует SQLite (обычная причина слоения в этом проекте),
но и потому что для него есть неразрешённое противоречие между текстом
`PROJECT_LOGIC`/ADR-0008 и схемой `sent_reports.UNIQUE(candidate_id,
vacancy_id)` (см. докстринг `services/report_delivery.py` и отчёт задачи
Phase 7.2) — не решено здесь молча.
"""

from dataclasses import dataclass

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.models import SourceMessage, VacancyConfig
from candidate_parser.domain.report import CandidateReport
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.matching.report import build_candidate_report
from candidate_parser.matching.scoring import evaluate_notification_eligibility, score_response

# `PROJECT_LOGIC §8 шаг 11` / `§9.3` «для отправки отчёта» — кандидатский
# порог, один на ВСЕ вакансии кандидата (в отличие от per-vacancy
# `notification_threshold`, который проверяет `evaluate_notification_eligibility`).
# Не путать с `matching.gate.MIN_CANDIDATE_CONFIDENCE` (0.85, Talent Pool) —
# три разные шкалы одной величины для трёх разных решений (§9.3).
MIN_CANDIDATE_CONFIDENCE_FOR_REPORT = 0.75

NOT_A_CANDIDATE = "not_a_candidate"
LOW_CANDIDATE_CONFIDENCE = "low_candidate_confidence"
NO_ELIGIBLE_VACANCY = "no_eligible_vacancy"


@dataclass(frozen=True, slots=True)
class SendDecision:
    """Итог гейтящей части формулы `§8 шаг 11` (без cooldown/дедупа).

    Ровно один из двух: `report is not None` при `reason is None`, либо
    `report is None` при `reason` из `NOT_A_CANDIDATE`/`LOW_CANDIDATE_CONFIDENCE`/
    `NO_ELIGIBLE_VACANCY`.
    """

    report: CandidateReport | None
    reason: str | None


def build_eligible_candidate_report(
    response: AnalysisResponse,
    vacancies: dict[str, VacancyConfig],
    talent_pool: TalentPoolDecision,
    message: SourceMessage,
    source_name: str,
) -> SendDecision:
    """Строит `CandidateReport`, гейтя по `candidate_confidence` и eligibility.

    Порядок проверки, детерминированный:

    1. не кандидат / нет ни одной оценённой вакансии → `NOT_A_CANDIDATE`
       (то же условие, что и `build_candidate_report`'s `None`);
    2. `candidate_confidence < 0.75` → `LOW_CANDIDATE_CONFIDENCE` — не
       перебирается ни одна вакансия: это кандидатский, не вакансийный порог;
    3. фильтр `evaluate_notification_eligibility` по каждой оценённой
       вакансии; если ни одна не прошла → `NO_ELIGIBLE_VACANCY` — обычный
       отчёт не строится вовсе (requirement 1 задачи Phase 7.2);
    4. иначе — `build_candidate_report` над ТОЛЬКО eligible-подмножеством
       (`response.model_copy(update=...)`, `AnalysisResponse` frozen, но
       `model_copy` — штатный способ получить изменённую копию неизменяемой
       модели): `best`/`additional` ранжируются заново среди eligible, вторая
       по рангу eligible-вакансия становится `best`, если первая по общему
       рангу не прошла гейт.
    """
    if response.candidate is None or not response.vacancy_assessments:
        return SendDecision(report=None, reason=NOT_A_CANDIDATE)
    if response.candidate_confidence < MIN_CANDIDATE_CONFIDENCE_FOR_REPORT:
        return SendDecision(report=None, reason=LOW_CANDIDATE_CONFIDENCE)

    scoring_by_vacancy = {s.vacancy_id: s for s in score_response(response)}
    eligible_ids = {
        assessment.vacancy_id
        for assessment in response.vacancy_assessments
        if evaluate_notification_eligibility(
            assessment,
            scoring_by_vacancy[assessment.vacancy_id],
            vacancies[assessment.vacancy_id],
        ).eligible
    }
    if not eligible_ids:
        return SendDecision(report=None, reason=NO_ELIGIBLE_VACANCY)

    eligible_response = response.model_copy(
        update={
            "vacancy_assessments": [
                a for a in response.vacancy_assessments if a.vacancy_id in eligible_ids
            ]
        }
    )
    report = build_candidate_report(eligible_response, vacancies, talent_pool, message, source_name)
    if report is None:  # pragma: no cover - защитный инвариант, не бизнес-ветка
        raise RuntimeError("build_candidate_report returned None despite an eligible vacancy")
    return SendDecision(report=report, reason=None)
