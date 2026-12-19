"""Report Worker: claim/attempt/resolve для `candidate_indexed`.

Четвёртый, независимый конвейер состояний над той же строкой `processed_
messages`, симметричный `services/candidate_index_worker.py`, но поверх
`candidate_indexed` (не `analysis_completed`):

```text
candidate_indexed
    --[claim]--> reporting
        --[гейт: report is None]--> report_not_eligible (терминально)
        --[dry_run=True: гейт прошёл бы, но claim/send не вызывались]-->
            report_dry_run (терминально; requeue_dry_run — единственный путь
            назад в candidate_indexed, только явно и вручную, `migrations/012_...`)
        --[SentReportRepository.claim отклонил: pending/cooldown]-->
            report_suppressed (терминально)
        --[deliver() бросил исключение ПОСЛЕ своего claim]-->
            report_pending (терминально ДЛЯ ЭТОГО конвейера, БЕЗ auto-retry)
        --[deliver() вернул SENT]--> report_sent (терминально, успех)
        --[непредвиденный сбой ДО вызова deliver()]--> candidate_indexed
            (report_attempts + 1, безопасный неограниченный retry)
```

## Архитектурное решение владельца (2026-07-20, седьмой проход)

Задача явно развела предыдущий, шестой проход: «после успешной индексации
сообщение должно переходить из analysis_completed в явный статус
candidate_indexed, чтобы оно не выбиралось повторно и не смешивалось с уже
обработанными» — `services/candidate_index_worker.py::mark_candidate_indexed`
теперь пишет `candidate_indexed` (`migrations/011_...`), а этот модуль читает
ТОЛЬКО его, никогда `analysis_completed` напрямую. Report Worker — ОТДЕЛЬНЫЙ
воркер (не встроен в Candidate Index): у него свой claim-статус (`reporting`),
свои колонки аудита (`report_attempts`/`report_error_code`/`report_skip_
reason`/`reported_at`) и свой периодический цикл (`REPORT_INTERVAL_SECONDS`).

## Разбор существующих `report_*`-статусов (владелец явно попросил
## остановиться и показать противоречие ДО миграции, если оно есть)

`report_pending`/`report_sent` — точные эквиваленты уже зарезервированных с
`001_initial.sql` слотов, переиспользованы буквально. `report_failed` НЕ
переиспользован ни для чего: у него нет точного эквивалента ни для «не
подходит по gate», ни для «suppressed», а для «claim создан, исход не
подтверждён» это имя было бы прямо вводящим в заблуждение (подразумевает
безопасный auto-retry, а его здесь по requirement'у задачи нет и не может
быть — ADR-0008). Полный разбор — докстринг `migrations/011_
report_worker_claim_status.sql`.

## Не подключает бизнес-логику заново

Этот модуль НЕ пересчитывает гейт (`matching/report_decision.py::
build_eligible_candidate_report`) сам — гейт целиком внутри `ReportDeliveryService.
deliver` (`services/report_delivery.py`, Phase 7.2-7.4), вызывается как есть
(`применяет существующие... report-builder функции`, requirement задачи).
Единственная бизнес-функция, вызываемая здесь НАПРЯМУЮ — `matching/gate.py::
evaluate_talent_pool` (нужна `TalentPoolDecision` — обязательный аргумент
`deliver`, только для содержимого отчёта, не гейтит отправку).

`has_contact` — буквально формула из докстринга `matching/gate.py::
evaluate_talent_pool` (`candidate.telegram_username is not None or
author.telegram_user_id is not None`), давно задокументирована, не изобретена
здесь. `is_duplicate` («профиль не дублирует уже существующую запись», `§9.2`)
— единственный из двух аргументов gate.py, для которого в схеме нет прямого
факта (Candidate Index уже резолвит identity ДО этого шага — то, что могло
бы быть «дублем», здесь уже единый `candidate_id`); используется приближение
на уже существующих данных, без новой миграции: `candidates.first_seen_at !=
last_seen_at` — кандидат был замечен более одного раза. Это ПРОКСИ, не точный
факт «уже рекомендован в Talent Pool» (в схеме такого трекинга нет и не
запрошено этой задачей) — открыто задокументировано, не скрыто; влияет только
на информационное поле `CandidateReport.talent_pool`, не на решение
отправлять ли отчёт (`build_eligible_candidate_report` его не проверяет).

## `sent_reports` остаётся источником истины (requirement 5 задачи)

`processed_messages.status` — message-driven ЗЕРКАЛО одной попытки `deliver`
для этого воркера (что рассмотрено, что нет), не замена `sent_reports`.
`report_pending` НИКОГДА не запускает автоматический повтор — `list_report_
retryable` выбирает только `candidate_indexed`, `report_pending`-строка вне
этой выборки НАВСЕГДА, пока оператор не разрешит вручную соответствующую
попытку в `sent_reports` (`SentReportRepository.list_pending`/`scripts/
report_recovery.py`, Phase 7.3 — не меняется этим модулем).

## Восстановление после краха — см. `recover_interrupted_reporting`

Строка, застрявшая в `reporting`, ВСЕГДА восстанавливается в `report_pending`,
никогда обратно в `candidate_indexed`: `reporting` держится на всё время
вызова `deliver` (включая сетевой вызов n8n), поэтому дёшево отличить «крах
до claim в `sent_reports`» от «крах после» нельзя — выбирается безопасный
вариант (`services/report_delivery.py`: «пропущенный отчёт — восстановимая
проблема, дублирующий — нет»).

## Известное ограничение (то же, что у Candidate Index, не новое)

`to_source_message` требует непустых `original_text`/`published_at`
(retention их чистит, `MessageRetentionRepository.purge_content`) —
сегодня неактивный риск (`purge_content` не вызывается ни из одного воркера,
см. PROJECT_STATE.md). Если строка ОКАЗАЛАСЬ вычищена — `to_source_message`
вернёт `None`, `attempt_reporting` защитно пропустит её (без пометки,
останется в `candidate_indexed` навсегда — тот же документированный, не
новый компромисс, что и `run_pending_analysis_once` для `pending_analysis`).

## PII

Единственные логи — предупреждения о непредвиденном сбое (класс исключения)
и об исходе `deliver`, оставившем строку в `report_pending` (тоже только
класс исключения). `ReportDeliveryService`/`SentReportRepository` уже
логируют безопасно сами (Phase 7.2-7.4) — здесь нет второго лога того же
события с другим содержимым.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

import aiosqlite

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.models import SourceConfig, SourceMessage, VacancyConfig
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.matching.gate import evaluate_talent_pool
from candidate_parser.services.report_delivery import (
    SKIPPED_DRY_RUN,
    SKIPPED_DUPLICATE,
    SKIPPED_NOT_ELIGIBLE,
    ReportDeliveryService,
)
from candidate_parser.storage.repositories import (
    CandidateRepository,
    ProcessedMessageRepository,
    StoredMessage,
    WriteCoordinator,
    to_source_message,
)

_LOGGER = logging.getLogger(__name__)

SleepFunc = Callable[[float], Awaitable[None]]

# error_code для строк, восстановленных `ReportPipeline.recover_interrupted`
# при старте — своя константа (не импортируется из соседних воркеров),
# тот же принцип «совпадение имени не повод делить константу между
# независимыми конвейерами», что и в остальных *_worker.py этого проекта.
PROCESS_INTERRUPTED_ERROR_CODE = "ProcessInterrupted"


def _parse_analysis_response(analysis_result: str | None) -> AnalysisResponse | None:
    """Восстанавливает `AnalysisResponse`, сохранённый `AnalysisPipeline`
    (Phase 5), БЕЗ повторного вызова n8n/DeepSeek — тот же приём, что
    `services.candidate_index_worker._parse_decision`.

    `None` — если `analysis_result` отсутствует или повреждён (не ожидается,
    оборона в глубину). Вызывающий код обязан пропустить такую строку.
    """
    if analysis_result is None:
        return None
    try:
        return AnalysisResponse.model_validate_json(analysis_result)
    except ValueError:
        return None


class ReportPipeline:
    """Claim/attempt/resolve для `candidate_indexed` → Report Worker (см.
    докстринг модуля)."""

    def __init__(
        self,
        *,
        coordinator: WriteCoordinator,
        delivery: ReportDeliveryService,
        sources: Sequence[SourceConfig],
        vacancies: Sequence[VacancyConfig],
    ) -> None:
        self._coordinator = coordinator
        self._delivery = delivery
        # Тот же приём, что `services/analysis_downstream.py::
        # make_analysis_downstream`: конфигурация загружена и провалидирована
        # ОДИН раз вызывающим кодом, словари строятся один раз здесь, не на
        # каждое сообщение. `vacancies` НЕ фильтруются на `active` (в отличие
        # от `make_analysis_downstream`, которая готовит промпт ДЛЯ анализа):
        # `response.vacancy_assessments` уже содержит только те `vacancy_id`,
        # что были активны В МОМЕНТ анализа — эта фаза лишь ищет их
        # метаданные (title/cooldown/пороги) по уже сохранённым оценкам;
        # фильтрация здесь заново рисковала бы `KeyError`, если вакансию
        # деактивировали МЕЖДУ анализом и этим шагом (реалистичный сценарий
        # в async-пайплайне) — не изобретаем здесь новое правило «не
        # рекомендовать закрытую вакансию», `evaluate_notification_
        # eligibility` (Phase 6.1) уже не проверяет `active` ни для кого, это
        # существующий, не новый для этой задачи пробел.
        self._source_names = {source.id: source.name for source in sources}
        self._vacancies = {vacancy.id: vacancy for vacancy in vacancies}

    async def recover_interrupted(self) -> int:
        """Восстанавливает `reporting`-строки, оставшиеся от прерванного
        процесса. Вызывать один раз при старте воркера, до первого прохода
        `run_report_once`. Возвращает число восстановленных строк.
        """
        async with self._coordinator.transaction() as uow:
            return await uow.messages.recover_interrupted_reporting(
                error_code=PROCESS_INTERRUPTED_ERROR_CODE, now=datetime.now(UTC)
            )

    async def _talent_pool_decision(
        self, response: AnalysisResponse, message: SourceMessage, candidate_id: int
    ) -> TalentPoolDecision:
        has_contact = response.candidate is not None and (
            response.candidate.telegram_username is not None
            or message.author.telegram_user_id is not None
        )
        candidate = await CandidateRepository(self._coordinator.conn).get(candidate_id)
        is_duplicate = candidate is not None and candidate.first_seen_at != candidate.last_seen_at
        return evaluate_talent_pool(response, has_contact=has_contact, is_duplicate=is_duplicate)

    async def attempt_reporting(self, stored: StoredMessage) -> None:
        """Один claim + один вызов `ReportDeliveryService.deliver` + атомарное
        разрешение исхода (см. докстринг модуля для полной диаграммы).
        """
        response = _parse_analysis_response(stored.analysis_result)
        if response is None:
            return  # повреждённый/отсутствующий результат — пропустить, не решать вслепую

        if stored.candidate_id is None:
            # Не ожидается: `mark_candidate_indexed` всегда пишет candidate_id
            # вместе со статусом `candidate_indexed` в одном атомарном UPDATE.
            return

        message = to_source_message(stored)
        if message is None:
            return  # содержимое вычищено retention — см. «известное ограничение»

        async with self._coordinator.transaction() as uow:
            claimed = await uow.messages.claim_for_reporting(stored.id)
        if not claimed:
            return  # строка уже в работе у другого вызова прямо сейчас

        try:
            source_name = self._source_names.get(stored.source_id, stored.source_id)
            talent_pool = await self._talent_pool_decision(response, message, stored.candidate_id)
        except Exception as exc:
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_reporting_retry(stored.id, error_code=type(exc).__name__)
            _LOGGER.warning(
                "report worker raised an unexpected exception before delivery; "
                "message returned to candidate_indexed for a safe, unbounded retry",
                extra={"error_code": type(exc).__name__},
            )
            return

        try:
            outcome = await self._delivery.deliver(
                response, self._vacancies, talent_pool, message, source_name, stored.candidate_id
            )
        except Exception as exc:
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_report_pending(
                    stored.id, error_code=type(exc).__name__, now=datetime.now(UTC)
                )
            _LOGGER.warning(
                "report delivery raised after its own claim; message left in "
                "report_pending for manual recovery via sent_reports, no automatic retry",
                extra={"error_code": type(exc).__name__},
            )
            return

        now = datetime.now(UTC)
        async with self._coordinator.transaction() as uow:
            if outcome.status == SKIPPED_NOT_ELIGIBLE:
                await uow.messages.mark_report_not_eligible(
                    stored.id, reason=outcome.reason, now=now
                )
            elif outcome.status == SKIPPED_DUPLICATE:
                await uow.messages.mark_report_suppressed(stored.id, now=now)
            elif outcome.status == SKIPPED_DRY_RUN:
                await uow.messages.mark_report_dry_run(stored.id, now=now)
            else:
                await uow.messages.mark_report_sent(stored.id, now=now)


async def run_report_once(
    pipeline: ReportPipeline,
    conn: aiosqlite.Connection,
    *,
    batch_size: int = 100,
) -> int:
    """Один проход: подбирает `candidate_indexed`-строки и пытается их
    отчитать. Симметрична `run_candidate_index_once`. Одна ошибка не
    останавливает проход остальных (`PROJECT_RULES §6`).
    """
    candidates = await ProcessedMessageRepository(conn).list_report_retryable(limit=batch_size)
    attempted = 0
    for stored in candidates:
        await pipeline.attempt_reporting(stored)
        attempted += 1
    return attempted


async def _run_periodic_reporting(
    pipeline: ReportPipeline,
    conn: aiosqlite.Connection,
    *,
    interval_seconds: float,
    sleep: SleepFunc,
) -> None:
    """Периодический опрос `candidate_indexed` (симметрично
    `services.candidate_index_worker._run_periodic_candidate_indexing`)."""
    while True:
        await run_report_once(pipeline, conn)
        await sleep(interval_seconds)


class ReportWorkerHandle:
    """Дескриптор запущенного `run_report_worker`. Симметричен
    `CandidateIndexWorkerHandle`."""

    def __init__(self, *, task: asyncio.Task[None]) -> None:
        self._task = task

    @property
    def task(self) -> asyncio.Task[None]:
        return self._task

    async def shutdown(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


async def run_report_worker(
    *,
    coordinator: WriteCoordinator,
    delivery: ReportDeliveryService,
    sources: Sequence[SourceConfig],
    vacancies: Sequence[VacancyConfig],
    conn: aiosqlite.Connection,
    interval_seconds: float,
    sleep: SleepFunc = asyncio.sleep,
) -> ReportWorkerHandle:
    """Запускает Report Worker: recovery, затем периодический опрос
    `candidate_indexed`. Симметрична `run_candidate_index_worker`.
    """
    pipeline = ReportPipeline(
        coordinator=coordinator, delivery=delivery, sources=sources, vacancies=vacancies
    )
    recovered = await pipeline.recover_interrupted()
    if recovered:
        _LOGGER.warning(
            "recovered reporting rows left by an interrupted process into report_pending "
            "for manual review",
            extra={"recovered_count": recovered},
        )
    task = asyncio.create_task(
        _run_periodic_reporting(pipeline, conn, interval_seconds=interval_seconds, sleep=sleep)
    )
    return ReportWorkerHandle(task=task)
