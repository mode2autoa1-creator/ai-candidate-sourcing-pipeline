"""Candidate Index-воркер: claim/attempt/resolve для `analysis_completed`
(интеграция Candidate Index в post-analysis pipeline).

Симметричен `services/analysis_worker.py` (`AnalysisPipeline`/
`run_pending_analysis_once`), но управляет ТРЕТЬИМ, независимым конвейером
состояний над той же строкой `processed_messages`:

```text
analysis_completed (candidate_indexed_at IS NULL)
    --[claim, только если порог пройден]--> indexing_candidate
        --[CandidateIndexService.upsert успешен]--> analysis_completed
            (candidate_id заполнен, candidate_indexed_at заполнен)
        --[CandidateIdentityConflictError]--> identity_conflict (терминально)
        --[непредвиденный сбой]--> analysis_completed
            (candidate_indexed_at ОСТАЁТСЯ NULL — безопасный retry)
analysis_completed (порог не пройден: message_class != "candidate" ИЛИ
    candidate_confidence < 0.60, PROJECT_LOGIC §9.3)
    --[один атомарный UPDATE, БЕЗ claim]--> analysis_completed
        (candidate_indexed_at заполнен, candidate_id остаётся NULL)
```

## Почему успех НЕ уводит в новый статус

Задача явно потребовала: «перевести сообщение в существующий канонический
success-статус», не изобретать новый терминальный статус успеха.
`analysis_completed` уже ЕСТЬ канонический «анализ успешно завершён» —
Candidate Index обогащает эту же строку (`candidate_id`), не переопределяет её
смысл. Маркер «эта строка уже прошла Candidate Index» — не статус, а
`candidate_indexed_at IS NOT NULL` (см. `migrations/010_...` и
`storage/repositories.py::ProcessedMessageRepository.list_candidate_index_
retryable`).

## Почему `identity_conflict` — единственный НОВЫЙ терминальный статус

`CandidateIdentityConflictError` (`services/candidate_index.py`) — типизированное
исключение по требованию «конфликт идентификаторов никогда не разрешается
автоматически»: два и более идентификатора одного сообщения указывают на
разных уже существующих кандидатов. Ни один статус из уже существующего CHECK
не описывает «нужен человек, чтобы решить, к какому кандидату это относится» —
поэтому это единственный новый статус, который задача называет по имени явно.
`candidate_id` при этом остаётся `NULL`: конфликт — это НЕ решение, а его
явное отсутствие.

## Порог отбора (`PROJECT_LOGIC §9.3`)

`candidate_confidence >= 0.60` — уже задокументированный порог Candidate
Index, не изобретён здесь. `message_class == "candidate"` добавлен тем же
условием, которое уже зафиксировано в `PROJECT_STATE.md` («Следующий шаг»,
записано ДО этой сессии): индексировать сообщение, которое модель сама
классифицировала как вакансию/рекламу/etc с случайно высоким
`candidate_confidence`, было бы нарушением смысла индекса, а не буквальным
прочтением порога. Строка, не прошедшая порог, НЕ создаёт кандидата и НЕ
получает `rejected_noise` (это статус профиля в `candidates`, PROJECT_LOGIC
§9.3, — здесь профиль не создаётся вообще, значит и статуса присваивать
нечему) — она просто помечается рассмотренной и пропускается.

## Идентификатор без пересчёта содержимого

В отличие от `AnalysisPipeline`, этому конвейеру не нужен восстановленный
`SourceMessage` (текст/URL) — только `AuthorMetadata`, который читается
напрямую из уже сохранённых `author_*` колонок `StoredMessage`, а не через
`storage.repositories.to_source_message` (та функция требует ещё не
вычищенных retention `original_text`/`published_at` и вернула бы `None` для
строк, чей текст уже удалён — но идентичность кандидата не зависит от текста
сообщения). Если `author_*` тоже оказались вычищены retention (сегодня
`purge_content` не исключает `analysis_completed` из чистки, см.
PROJECT_STATE.md, «известное ограничение») — `CandidateIndexService.upsert`
корректно обработает это как «нет ни одного идентификатора» (`status=
"uncertain"`), не как ошибку.

## PII

Ничего в этом модуле не логирует email/телефон/username/текст. Единственный
лог — предупреждение о непредвиденном сбое, несёт только `error_code` (класс
исключения). `CandidateIndexService.upsert` уже логирует конфликт безопасно
сам (`services/candidate_index.py`) — здесь нет второго лога того же события.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import aiosqlite

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.enums import MessageClass
from candidate_parser.domain.models import AuthorMetadata
from candidate_parser.services.candidate_index import (
    CandidateIdentityConflictError,
    CandidateIndexService,
)
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    StoredMessage,
    WriteCoordinator,
)

_LOGGER = logging.getLogger(__name__)

SleepFunc = Callable[[float], Awaitable[None]]

# PROJECT_LOGIC §9.3: порог Candidate Index, уже задокументирован, не изобретён
# здесь. Ниже порога сообщение не создаёт профиль вообще (см. докстринг модуля).
CANDIDATE_INDEX_CONFIDENCE_THRESHOLD = 0.60

# error_code для строк, восстановленных `CandidateIndexPipeline.
# recover_interrupted` при старте — тот же принцип (фиксированная строка без
# текста/PII), что `services.analysis_worker.PROCESS_INTERRUPTED_ERROR_CODE`
# и `services.ingestion.PROCESS_INTERRUPTED_ERROR_CODE`; совпадение имени не
# повод делить константу между независимыми конвейерами (см. их докстринги).
PROCESS_INTERRUPTED_ERROR_CODE = "ProcessInterrupted"


def _parse_decision(analysis_result: str | None) -> AnalysisResponse | None:
    """Восстанавливает `AnalysisResponse`, сохранённый `AnalysisPipeline`
    (Phase 5), БЕЗ повторного вызова n8n/DeepSeek — тот же приём, что
    `services.analysis_worker._prefilter_result_from_stored` восстанавливает
    решение префильтра без пересчёта.

    `None` — если `analysis_result` отсутствует или повреждён (не ожидается:
    `mark_analysis_succeeded` пишет его атомарно вместе со статусом, но
    оборона в глубину важнее падения всего прохода воркера на одной плохой
    строке). Вызывающий код ОБЯЗАН пропустить такую строку, а не помечать её
    "ниже порога" — это разные вещи: одно означает "решение принято, не
    подходит", другое — "решение восстановить не удалось".
    """
    if analysis_result is None:
        return None
    try:
        return AnalysisResponse.model_validate_json(analysis_result)
    except ValueError:
        return None


def _meets_candidate_index_threshold(response: AnalysisResponse) -> bool:
    return (
        response.message_class == MessageClass.CANDIDATE
        and response.candidate_confidence >= CANDIDATE_INDEX_CONFIDENCE_THRESHOLD
    )


def _author_from_stored(stored: StoredMessage) -> AuthorMetadata:
    """`AuthorMetadata` напрямую из колонок `processed_messages` (см. докстринг
    модуля — сознательно не через `to_source_message`)."""
    return AuthorMetadata(
        telegram_user_id=stored.author_telegram_user_id,
        username=stored.author_username,
        display_name=stored.author_display_name,
    )


class CandidateIndexPipeline:
    """Claim/attempt/resolve для `analysis_completed` → Candidate Index (см.
    докстринг модуля)."""

    def __init__(
        self,
        *,
        coordinator: WriteCoordinator,
        candidate_index: CandidateIndexService,
    ) -> None:
        self._coordinator = coordinator
        self._candidate_index = candidate_index

    async def recover_interrupted(self) -> int:
        """Восстанавливает `indexing_candidate`-строки, оставшиеся от
        прерванного процесса. Вызывать один раз при старте воркера, до
        первого прохода `run_candidate_index_once` (симметрично
        `AnalysisPipeline.recover_interrupted`). Возвращает число
        восстановленных строк — только для лога-счётчика.
        """
        async with self._coordinator.transaction() as uow:
            return await uow.messages.recover_interrupted_candidate_indexing(
                error_code=PROCESS_INTERRUPTED_ERROR_CODE,
            )

    async def attempt_candidate_indexing(self, stored: StoredMessage) -> None:
        """Один claim (если порог пройден) + один вызов `CandidateIndexService.
        upsert` + атомарное разрешение исхода.

        `stored` — уже прочитанная вызывающим кодом строка
        (`list_candidate_index_retryable`) — эта функция не перечитывает её
        заново перед принятием решения о пороге (то же значение, что видел
        листинг), только claim атомарно защищает от повторной обработки
        параллельным вызовом (требование «не создавать дубль при
        concurrency»).
        """
        decision = _parse_decision(stored.analysis_result)
        if decision is None:
            return  # повреждённый/отсутствующий результат — пропустить, не решать вслепую

        if not _meets_candidate_index_threshold(decision):
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_candidate_below_threshold(
                    stored.id, now=datetime.now(UTC)
                )
            return

        async with self._coordinator.transaction() as uow:
            claimed = await uow.messages.claim_for_candidate_indexing(stored.id)
        if not claimed:
            return  # строка уже в работе у другого вызова прямо сейчас

        author = _author_from_stored(stored)
        try:
            result = await self._candidate_index.upsert(author=author, now=datetime.now(UTC))
        except CandidateIdentityConflictError as exc:
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_candidate_identity_conflict(
                    stored.id,
                    conflict_candidate_ids=exc.candidate_ids,
                    now=datetime.now(UTC),
                )
            return
        except Exception as exc:
            # Верхняя граница цикла обработки (PROJECT_RULES §6, тот же приём,
            # что `AnalysisPipeline.attempt_analysis`): непредвиденный сбой
            # (например, SQLite) откатывается целиком объемлющим `UnitOfWork`
            # внутри `upsert()` — здесь только фиксируем безопасный retry, без
            # terminal-предела (см. докстринг модуля/миграции 010).
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_candidate_indexing_retry(
                    stored.id, error_code=type(exc).__name__
                )
            _LOGGER.warning(
                "candidate indexing raised an unexpected exception; message "
                "returned to analysis_completed for a safe, unbounded retry",
                extra={"error_code": type(exc).__name__},
            )
            return

        async with self._coordinator.transaction() as uow:
            await uow.messages.mark_candidate_indexed(
                stored.id, candidate_id=result.candidate_id, now=datetime.now(UTC)
            )


async def run_candidate_index_once(
    pipeline: CandidateIndexPipeline,
    conn: aiosqlite.Connection,
    *,
    batch_size: int = 100,
) -> int:
    """Один проход: подбирает `analysis_completed`-строки, ещё не прошедшие
    Candidate Index, и пытается их проиндексировать.

    Симметрична `run_pending_analysis_once`. Возвращает число строк, для
    которых была предпринята попытка (порог пройден и не пройден — оба
    считаются "попыткой": оба атомарно проставляют `candidate_indexed_at`
    или claim); одна ошибка не останавливает проход остальных
    (`PROJECT_RULES §6`).
    """
    candidates = await ProcessedMessageRepository(conn).list_candidate_index_retryable(
        limit=batch_size
    )
    attempted = 0
    for stored in candidates:
        await pipeline.attempt_candidate_indexing(stored)
        attempted += 1
    return attempted


async def _run_periodic_candidate_indexing(
    pipeline: CandidateIndexPipeline,
    conn: aiosqlite.Connection,
    *,
    interval_seconds: float,
    sleep: SleepFunc,
) -> None:
    """Периодический опрос `analysis_completed` (симметрично
    `services.analysis_worker._run_periodic_analysis`)."""
    while True:
        await run_candidate_index_once(pipeline, conn)
        await sleep(interval_seconds)


class CandidateIndexWorkerHandle:
    """Дескриптор запущенного `run_candidate_index_worker`. Симметричен
    `AnalysisWorkerHandle`."""

    def __init__(self, *, task: asyncio.Task[None]) -> None:
        self._task = task

    @property
    def task(self) -> asyncio.Task[None]:
        return self._task

    async def shutdown(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


async def run_candidate_index_worker(
    *,
    coordinator: WriteCoordinator,
    candidate_index: CandidateIndexService,
    conn: aiosqlite.Connection,
    interval_seconds: float,
    sleep: SleepFunc = asyncio.sleep,
) -> CandidateIndexWorkerHandle:
    """Запускает Candidate Index-воркер: recovery, затем периодический опрос
    `analysis_completed`. Симметрична `run_analysis_worker`.
    """
    pipeline = CandidateIndexPipeline(coordinator=coordinator, candidate_index=candidate_index)
    recovered = await pipeline.recover_interrupted()
    if recovered:
        _LOGGER.warning(
            "recovered indexing_candidate rows left by an interrupted process",
            extra={"recovered_count": recovered},
        )
    task = asyncio.create_task(
        _run_periodic_candidate_indexing(
            pipeline, conn, interval_seconds=interval_seconds, sleep=sleep
        )
    )
    return CandidateIndexWorkerHandle(task=task)
