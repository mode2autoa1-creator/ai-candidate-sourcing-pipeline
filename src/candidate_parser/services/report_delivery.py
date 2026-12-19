"""Оркестрация отправки отчёта (Phase 7.2 + Phase 7.3 cooldown/восстановление +
Phase 7.4 sender/диагностика ошибок, ADR-0003/0008/0011): решение → COMMIT
дедупа → отправка → запись `telegram_message_id`.

`ReportDeliveryService.deliver` — единственное место, которое видит одновременно
гейтящую чистую функцию (`matching/report_decision.py::build_eligible_candidate_report`),
рендерер (`matching/formatter.py::render_report`) и SQLite
(`storage/repositories.py::SentReportRepository`/`WriteCoordinator`) — порядок
шагов только здесь (`docs/CONTEXT_MAP.md`: «services/ — оркестрация»).

Честная гарантия доставки — **не exactly-once** (Telegram Bot API его не
даёт, requirement 4 задачи Phase 7.2):

* дубль-отправка ОДНОВРЕМЕННО (конкурентно) для одной и той же пары
  `(candidate_id, vacancy_id)` НЕВОЗМОЖНА — `SentReportRepository.claim` —
  атомарный `INSERT ... ON CONFLICT DO NOTHING` на частичном `UNIQUE`-индексе
  `idx_sent_reports_one_pending` (Phase 7.3, `migrations/009_...`), закоммиченный
  ДО вызова `sender.send` (ADR-0008: «решение → COMMIT → отправка»).
  Конкурентные попытки для одной пары сериализует `WriteCoordinator.
  transaction()` — ровно один вызов заклеймит строку, остальные получат `None`
  и ничего не отправят;
* если `sender.send` бросает исключение ПОСЛЕ успешного `claim` — исключение
  по-прежнему пробрасывается вызывающему коду как есть (эта функция не решает
  за оператора и не переводит строку в `abandoned` сама). Единственное, что
  добавила Phase 7.4: ПЕРЕД тем, как пробросить исключение, `deliver`
  сохраняет его САНИТИЗИРОВАННЫЙ класс (`type(exc).__name__`, requirement 6/7
  задачи Phase 7.4 — никогда текст/причину/сырое тело) в `sent_reports.
  error_code` через `SentReportRepository.record_send_error`, НЕ меняя статус
  строки — она остаётся `pending`. Это чистая диагностика для оператора
  (`scripts/report_recovery.py` теперь показывает, ПОЧЕМУ строка зависла — таймаут
  транспорта, 5xx/4xx у n8n или невалидный ответ, — до того, как он решит
  `mark_sent`/`mark_abandoned`), а не решение: строка НИКОГДА не повторяется
  автоматически (requirement 5/8 задачи Phase 7.3/7.4): следующий `claim` для
  той же пары будет отклонён тем же частичным индексом, пока оператор явно не
  разрешит её вручную. Автоматического recovery здесь сознательно нет
  (requirement 8 обеих задач: «автоматический recovery не подключай»);
* тот же исход при падении процесса МЕЖДУ закоммиченным `claim` и вызовом
  `sender.send`: строка остаётся `pending`, ждёт того же ручного решения;
* если `mark_sent` не выполнится после успешного `sender.send` (падение между
  отправкой и записью `telegram_message_id`) — сообщение УЖЕ дошло до
  рекрутёра, только аудит `sent_reports.telegram_message_id`/`sent_at`
  остаётся пустым, а строка — `pending` (дубля это не создаёт: частичный
  индекс блокирует новый `claim` для пары, пока строка не разрешена; оператор,
  вручную убедившись, что отчёт дошёл, обязан вызвать `mark_sent`, а не
  `mark_abandoned`, иначе следующий `claim` пошлёт его заново).

Из двух зол (ADR-0008, «Последствия»/минусы) этот сервис осознанно выбирает
то же, что и ADR: пропущенный или неподтверждённый отчёт — восстановимая
проблема (виден через `SentReportRepository.list_pending()`, разрешается
оператором вручную, `scripts/report_recovery.py`, Phase 7.3), а дублирующий
отчёт рекрутёру — нет.

**Phase 7.3 закрыла расхождение schema/policy для `report_cooldown_days`**,
зафиксированное в Phase 7.2 (`docs/phases/phase-7.md`, «Открытый вопрос Phase
7.2»; было: и `PROJECT_LOGIC §8`, и ADR-0008 описывают «после истечения
cooldown можно снова», но `sent_reports.UNIQUE(candidate_id, vacancy_id)` не
допускал второй строки для пары НИКОГДА). `sent_reports` теперь append-only
история (`migrations/009_sent_reports_history.sql`): `SentReportRepository.
claim` буквально реализует формулу `PROJECT_LOGIC §8 шаг 11` — повторная
отправка для пары становится возможной, когда `sent_at` последней успешной
попытки старше `vacancy.report_cooldown_days` от текущего момента. `deliver`
теперь читает `vacancy.report_cooldown_days` (в Phase 7.2 сознательно не
читался — см. докстринг `matching/report_decision.py`, где остальная часть
формулы `§8 шаг 11` вычисляется).

**Defect B fix (2026-07-21, аудит «Продолжи проект», `migrations/012_...`)**:
`DRY_RUN`/`MAX_ANALYSES_*` были в `.env.example`/`docs/COST_MODEL.md §6` как
документированная защита, но ни один код их не читал — первый же eligible-
кандидат при живом запуске получил бы настоящую отправку независимо от
`DRY_RUN=true`. `dry_run` (новый keyword-only параметр конструктора,
по умолчанию `False` — сохраняет поведение всех существующих вызывающих без
изменений) останавливает `deliver` сразу после гейта, ДО `claim`/`sender.send`
(`SKIPPED_DRY_RUN`, см. `DeliveryOutcome`). Rate-limit (`MAX_ANALYSES_*`) —
отдельный от DRY_RUN гэп, не входил в эту задачу; реализован отдельно,
2026-07-22, в `services/analysis_worker.py::AnalysisPipeline`
(`migrations/013_...`, `docs/COST_MODEL.md §6`) — не здесь, потому что он
защищает вызов анализа (n8n workflow 1), а не отправку отчёта (workflow 2),
которую оркеструет этот модуль.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.models import SourceMessage, VacancyConfig
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.matching.formatter import render_report
from candidate_parser.matching.report_decision import build_eligible_candidate_report
from candidate_parser.storage.repositories import WriteCoordinator

_LOGGER = logging.getLogger(__name__)

SENT = "sent"
SKIPPED_NOT_ELIGIBLE = "skipped_not_eligible"
SKIPPED_DUPLICATE = "skipped_duplicate"
SKIPPED_DRY_RUN = "skipped_dry_run"


class TelegramReportSender(Protocol):
    """Отправляет уже отрендеренный текст отчёта, возвращает `telegram_message_id`.

    Реальная реализация — `integrations.n8n_report_client.N8nReportSender`
    (Phase 7.4): HMAC-подписанный вызов n8n workflow 2 `send_candidate_report`
    (ADR-0003/0011), НЕ прямой Bot API. Прямой `TelegramBotApiSender`,
    принимающий `bot_token` в parser'е, был явно рассмотрен в Phase 7.4 и
    отклонён: parser не должен знать токен бота (project invariants, ADR-0003,
    ADR-0011 — все три источника говорят об этом дословно). Здесь и в тестах
    (`services/report_delivery.py`) — Protocol и fake-реализация; ни один
    реальный n8n workflow/bootstrap этой фазой не создавался.
    """

    async def send(self, report_text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """Исход одного вызова `ReportDeliveryService.deliver`.

    `status` — `SENT` | `SKIPPED_NOT_ELIGIBLE` | `SKIPPED_DUPLICATE` |
    `SKIPPED_DRY_RUN`. `SKIPPED_DUPLICATE` покрывает обе причины отказа `claim`
    (requirement 3 Phase 7.3: уже есть незакрытая `pending`-попытка ЛИБО
    `sent`-попытка свежее cooldown) — сама эта функция не обязана различать их
    для вызывающего кода: в обоих случаях новый отчёт не отправляется этим
    вызовом. Различие видно в самой таблице (`SentReportRepository.get`/
    `list_pending`), если понадобится. `SKIPPED_DRY_RUN` (Defect B fix,
    `migrations/012_...`) — гейт прошёл бы, но `dry_run=True` остановил ДО
    `claim`/`sender.send`; в отличие от `SKIPPED_DUPLICATE`, здесь `claim`
    вообще не вызывался — cooldown/duplicate неизвестны и не проверялись.
    `reason` заполнен только у `SKIPPED_NOT_ELIGIBLE`
    (`matching.report_decision.SendDecision.reason`).
    """

    status: str
    reason: str | None = None
    telegram_message_id: int | None = None


class ReportDeliveryService:
    """Один вызов `deliver` = одно сообщение кандидата: гейт → claim → send → mark_sent.

    `dry_run` (Defect B fix, 2026-07-21, `migrations/012_...`): когда `True`,
    `deliver` останавливается СРАЗУ ПОСЛЕ гейта, ДО `SentReportRepository.claim`
    и ДО `sender.send` — ни строка в `sent_reports`, ни сетевой вызов не
    создаются этим вызовом (`DeliveryOutcome(status=SKIPPED_DRY_RUN)`).
    `AppConfig.dry_run` — единственный источник этого флага в реальном
    процессе (`bootstrap.py`), по умолчанию `True`, если `DRY_RUN` не задан в
    окружении (fail-safe: неопределённость трактуется как «не отправлять»).
    """

    def __init__(
        self,
        coordinator: WriteCoordinator,
        sender: TelegramReportSender,
        *,
        dry_run: bool = False,
    ) -> None:
        self._coordinator = coordinator
        self._sender = sender
        self._dry_run = dry_run

    async def deliver(
        self,
        response: AnalysisResponse,
        vacancies: dict[str, VacancyConfig],
        talent_pool: TalentPoolDecision,
        message: SourceMessage,
        source_name: str,
        candidate_id: int,
    ) -> DeliveryOutcome:
        """`candidate_id` — id из Candidate Index (`storage.repositories.CandidateRepository`).

        Разрешение telegram-идентичности сообщения в `candidate_id` (upsert по
        `§9.1`, `candidate_confidence >= 0.60`) — отдельная, ещё не подключённая
        часть Candidate Index (см. отчёт задачи Phase 7.2); эта функция
        принимает уже готовый `candidate_id` от вызывающего кода — тем же
        приёмом, что `matching.gate.evaluate_talent_pool(has_contact=...,
        is_duplicate=...)` в Phase 6: факт, не вычислимый из одного
        `AnalysisResponse`, передаётся аргументом, а не придумывается здесь.

        Следствие: `CandidateReport.fingerprint` (Phase 7.1, слабый суррогат
        идентичности без Candidate Index) теперь и ПИШЕТСЯ в `sent_reports`
        (Phase 7.3, аудит), но дедуп-ключ по-прежнему `(candidate_id,
        vacancy_id)` — `fingerprint` не сверяется с историей и не участвует в
        решении `claim`, только сопровождает строку для будущей диагностики.
        """
        decision = build_eligible_candidate_report(
            response, vacancies, talent_pool, message, source_name
        )
        if decision.report is None:
            _LOGGER.info(
                "report not sent: not eligible",
                extra={
                    "candidate_id": candidate_id,
                    "source_id": message.source_id,
                    "message_id": message.message_id,
                    "reason": decision.reason,
                },
            )
            return DeliveryOutcome(status=SKIPPED_NOT_ELIGIBLE, reason=decision.reason)

        vacancy_id = decision.report.best_match.scoring.vacancy_id

        if self._dry_run:
            # Гейт решил бы отправить — но `dry_run=True` останавливает ЗДЕСЬ,
            # ДО claim и ДО sender.send: ни строки в `sent_reports`, ни
            # сетевого вызова эта попытка не создаёт (requirement Defect B).
            # Cooldown/duplicate НЕ проверяются (это работа `claim`, которую мы
            # намеренно не вызываем) — под dry_run нет смысла отличать «было бы
            # suppressed» от «было бы отправлено», раз ни то, ни другое не
            # происходит по-настоящему.
            _LOGGER.info(
                "report not sent: dry-run active, no sender call, no sent_reports claim",
                extra={"candidate_id": candidate_id, "vacancy_id": vacancy_id},
            )
            return DeliveryOutcome(status=SKIPPED_DRY_RUN)

        cooldown_days = vacancies[vacancy_id].report_cooldown_days
        now = datetime.now(UTC)
        async with self._coordinator.transaction() as uow:
            claim_id = await uow.reports.claim(
                candidate_id,
                vacancy_id,
                message.message_id,
                decision.report.fingerprint,
                cooldown_days=cooldown_days,
                now=now,
            )
        if claim_id is None:
            _LOGGER.info(
                "report not sent: pending attempt exists or cooldown not elapsed",
                extra={"candidate_id": candidate_id, "vacancy_id": vacancy_id},
            )
            return DeliveryOutcome(status=SKIPPED_DUPLICATE)

        report_text = render_report(decision.report)
        try:
            telegram_message_id = await self._sender.send(report_text)
        except Exception as exc:
            error_code = type(exc).__name__
            async with self._coordinator.transaction() as uow:
                await uow.reports.record_send_error(claim_id, error_code)
            _LOGGER.warning(
                "report send failed after claim; row left pending for manual review",
                extra={
                    "candidate_id": candidate_id,
                    "vacancy_id": vacancy_id,
                    "error_code": error_code,
                },
            )
            raise

        async with self._coordinator.transaction() as uow:
            await uow.reports.mark_sent(claim_id, telegram_message_id, datetime.now(UTC))
        _LOGGER.info(
            "report sent",
            extra={
                "candidate_id": candidate_id,
                "vacancy_id": vacancy_id,
                "telegram_message_id": telegram_message_id,
            },
        )
        return DeliveryOutcome(status=SENT, telegram_message_id=telegram_message_id)
