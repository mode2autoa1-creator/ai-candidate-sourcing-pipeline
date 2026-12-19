"""Собирает `CandidateReport` из уже посчитанных результатов (Phase 7.1).

Чистая функция (`PROJECT_RULES §3`): вход — уже провалидированный ответ
модели, конфиги вакансий, решение Talent Pool и исходное сообщение; выход —
данные для одного отчёта или `None`, если отчёт строить не из чего. Не знает
про сеть, SQLite, Telegram Bot API и рендеринг (`matching/formatter.py`) —
эта функция ничего не экранирует и не проверяет на лимит длины, это работа
рендерера.

Эта фаза НЕ решает, отправлять ли отчёт (`report_cooldown_days`/
`candidate_confidence >= 0.75`/дедуп `sent_reports` — ADR-0008, Phase 7.2,
нужен SQLite): здесь строится содержимое для ЛЮБОГО кандидата с хотя бы одной
оценённой вакансией, включая случаи со сработавшим disqualifier или hard
conflict — рекрутёр видит это как явную оговорку в отчёте (`conflicts`/
`triggered_disqualifiers`), а не как молчаливый пропуск. Проект — «помощник
рекрутера, а не автоматический судья» (project invariants): решение показать или не
показать конкретную вакансию внутри отчёта не эта функция принимает, кроме
самого факта «здесь вообще есть что показать» (нет кандидата/оценок → `None`).
"""

import hashlib

from candidate_parser.domain.analysis import AnalysisResponse, VacancyPromptView
from candidate_parser.domain.models import SourceMessage, VacancyConfig
from candidate_parser.domain.report import CandidateReport, ReportedDisqualifier, VacancyMatchView
from candidate_parser.domain.results import ScoringResult, TalentPoolDecision
from candidate_parser.matching.scoring import score_response


def _candidate_identity(message: SourceMessage, telegram_username: str | None) -> str:
    """Лучший доступный сигнал идентичности кандидата для fingerprint'а.

    Приоритет — `PROJECT_LOGIC §10` (Telegram user ID надёжнее username):
    `author.telegram_user_id` (структурный факт платформы) →
    `message.author.username` (тот же источник, что и отображаемый в отчёте
    контакт — требование консистентности: fingerprint не должен опираться на
    сигнал, отличный от того, что реально показан) → позиционный fallback
    `(chat_id, message_id)`, помеченный отдельным префиксом. Последний —
    заведомо СЛАБЫЙ сигнал (одно сообщение, не человек):
    два разных сообщения одного анонимного автора получат разные fingerprint'ы.
    Это не баг этой функции, а честная граница того, что вообще можно узнать
    без Candidate Index (Phase 2/9, SQLite) — не подключается в этой фазе.
    """
    if message.author.telegram_user_id is not None:
        return f"uid:{message.author.telegram_user_id}"
    if telegram_username is not None:
        return f"username:{telegram_username}"
    return f"msg:{message.chat_id}:{message.message_id}"


def _fingerprint(identity: str, vacancy_id: str, scoring_version: str, gate_version: str) -> str:
    """Стабильный отпечаток отчёта (требование 7): sha256 канонической строки.

    Считается по `best_match.vacancy_id` — тот же ключ, по которому в будущем
    (Phase 7.2, ADR-0008) `sent_reports` дедуплицирует `(candidate_id,
    vacancy_id)`; `additional_match`, если есть, во fingerprint не входит —
    это тот же отчёт для того же (кандидат, лучшая вакансия) независимо от
    того, нашлось ли для него ещё и дополнительное совпадение.
    """
    payload = "|".join((identity, vacancy_id, scoring_version, gate_version))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _match_view(
    scoring: ScoringResult,
    response: AnalysisResponse,
    vacancies: dict[str, VacancyConfig],
) -> VacancyMatchView:
    vacancy = vacancies[scoring.vacancy_id]
    assessment = next(a for a in response.vacancy_assessments if a.vacancy_id == scoring.vacancy_id)
    # Разрешает `dq_N` в текст условия тем же способом, каким модель его увидела
    # (`VacancyPromptView.from_config` — единственная точка генерации ID,
    # requirement 2 Phase 6.1), а не повторной сборкой `dq_{index}` здесь.
    disqualifier_text_by_id = {
        item.id: item.text for item in VacancyPromptView.from_config(vacancy).disqualifiers
    }
    triggered = [
        ReportedDisqualifier(
            text=disqualifier_text_by_id.get(t.disqualifier_id, t.disqualifier_id),
            evidence=t.evidence,
        )
        for t in assessment.triggered_disqualifiers
    ]
    return VacancyMatchView(
        vacancy_title=vacancy.title,
        scoring=scoring,
        axes=assessment.axes,
        triggered_disqualifiers=triggered,
    )


def build_candidate_report(
    response: AnalysisResponse,
    vacancies: dict[str, VacancyConfig],
    talent_pool: TalentPoolDecision,
    message: SourceMessage,
    source_name: str,
) -> CandidateReport | None:
    """Строит `CandidateReport`, либо `None`, если строить не из чего.

    `None` — когда сообщение не кандидат или ни одна вакансия не оценена
    (`response.candidate is None` или `vacancy_assessments` пуст): отклонённое
    сообщение не порождает отчёт (`docs/phases/phase-7.md` acceptance).

    Лучшее и дополнительное совпадение (`PROJECT_LOGIC §8` шаг 10) выбираются
    по рангу среди ВСЕХ оценённых вакансий — детерминированно, по `relevance`
    убыв., затем `coverage` убыв., затем `vacancy_id` возр. (requirement:
    один и тот же вход → один и тот же результат). Максимум одна
    дополнительная — вторая по рангу, если вакансий было больше одной.

    `source_name` — человекочитаемое имя источника (`RequestSource.name`/
    `SourceConfig.name`): `SourceMessage` несёт только `source_id`, поэтому
    вызывающий код обязан передать имя отдельно.
    """
    if response.candidate is None or not response.vacancy_assessments:
        return None

    ranked = sorted(
        score_response(response),
        key=lambda s: (-s.relevance, -s.coverage, s.vacancy_id),
    )

    best = _match_view(ranked[0], response, vacancies)
    additional = _match_view(ranked[1], response, vacancies) if len(ranked) > 1 else None

    candidate = response.candidate
    # Тот же источник, что и отображаемый контакт (`message.author`, не
    # `candidate.telegram_username`) — иначе идентичность для fingerprint'а и
    # контакт, реально показанный в отчёте, могли бы разойтись.
    identity = _candidate_identity(message, message.author.username)
    fingerprint = _fingerprint(
        identity, best.scoring.vacancy_id, best.scoring.scoring_version, talent_pool.gate_version
    )

    return CandidateReport(
        fingerprint=fingerprint,
        candidate_name=candidate.name,
        telegram_username=message.author.username,
        telegram_user_id=message.author.telegram_user_id,
        source_id=message.source_id,
        source_name=source_name,
        source_url=message.url,
        language=response.language,
        roles=candidate.roles,
        seniority=candidate.seniority,
        experience_years=candidate.experience_years,
        skills=candidate.skills,
        industries=candidate.industries,
        location=candidate.location,
        work_modes=candidate.work_modes,
        languages=candidate.languages,
        best_match=best,
        additional_match=additional,
        talent_pool=talent_pool,
    )
