"""Analysis-воркер: claim/attempt/resolve для `pending_analysis` (Phase 5, второй шаг).

Симметричен `services/ingestion.py` (`IngestionPipeline`/`retry_received_
messages`), но управляет ДРУГИМ, полностью независимым конвейером состояний:

```text
pending_analysis --[claim]--> analyzing --[completed]--> analysis_completed (+ analysis_result)
                                  \\
                                   --[failed]--> analysis_failed (терминально, немедленно)
                                  \\
                                   --[retry, попытки остались]--> pending_analysis (attempts+1)
                                  \\
                                   --[retry, попытки исчерпаны]--> analysis_failed (терминально)
```

Требование задачи (Phase 5, второй шаг): НЕ смешивать analysis attempts/
status/error_code с ingestion-retry. Поэтому:

* другая пара claim-статусов (`pending_analysis`/`analyzing`, не
  `received`/`processing`);
* другие колонки (`analysis_attempts`/`analysis_error_code`, не
  `attempts`/`error_code`, `migrations/008_analysis_claim_status.sql`);
* намеренно ОТДЕЛЬНЫЙ от `IngestionPipeline` класс — не общий generic-
  механизм над обоими конвейерами. `IngestionPipeline` уже протестирован
  (Phase 3/4) против СВОЕЙ пары статусов; обобщение его сейчас потребовало
  бы трогать код с историей регрессионных тестов ради задачи, которая этого
  не просит (и рисковало бы тихо связать два независимых конвейера общим
  механизмом там, где независимость — это и есть требование).

В отличие от ingestion (`ingest()` — «горячий путь» сразу после записи
нового сообщения), у analysis нет горячего пути: строки `pending_analysis`
появляются асинхронно, из СОВСЕМ ДРУГОГО процесса (downstream префильтра,
Phase 4, уже закоммитил и вернул управление) в непредсказуемый момент —
единственный способ их найти — периодический скан
(`run_pending_analysis_once`), симметричный `retry_received_messages`, но без
парного «горячего» пути.

## Единый write/transaction coordinator (ADR-0004, hardening-шаг)

`AnalysisPipeline` и `IngestionPipeline` — независимые конвейеры состояний
над ОДНОЙ и той же таблицей `processed_messages`, и оба когда-нибудь могут
работать на ОДНОМ `aiosqlite.Connection` (общий процесс, общий writer).
Раньше каждый заводил СВОЙ `asyncio.Lock()` — верно в изоляции, но недостаточно
при совместном запуске: два независимых лока не сериализуют транзакции друг
против друга, и гарантия ADR-0004 («один writer на соединение») нарушилась
бы молча, без исключения.

Поэтому `AnalysisPipeline.__init__` требует `coordinator: storage.repositories.
WriteCoordinator` явно, без запасного варианта по умолчанию: сам класс не
строит свой лок, а всегда сериализует запись через координатор, которым
вызывающий код (composition root) обязан поделиться и с `IngestionPipeline`,
если оба когда-нибудь окажутся на одном соединении. Обязательность параметра
(не `| None = None` с тихим fallback) — намеренная: необязательный параметр с
дефолтом воспроизвёл бы тот же риск на уровень выше (тот, кто забыл передать
общий инстанс, узнал бы об этом только по факту гонки, а не по сигнатуре).

Backoff между попытками — сам интервал периодического опроса (тот же
аргумент, что и в `services/ingestion.py` про ingestion-retry): отдельное
поле расписания под экспоненциальный backoff не заводилось бы без
объективной необходимости, которой сейчас нет.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import aiosqlite

from candidate_parser.domain.analysis import PrefilterResult
from candidate_parser.domain.enums import PrefilterDecision
from candidate_parser.domain.models import SourceMessage
from candidate_parser.services.analysis_downstream import AnalysisHandler
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    StoredMessage,
    UnitOfWork,
    WriteCoordinator,
    to_source_message,
)

_LOGGER = logging.getLogger(__name__)

SleepFunc = Callable[[float], Awaitable[None]]
NowFunc = Callable[[], datetime]

# Событие в `system_events` (`docs/COST_MODEL.md §6`: «Срабатывание лимита
# пишется в system_events») — по одному типу события на каждый из двух
# независимых лимитов, чтобы отличать причину без парсинга payload.
RATE_LIMIT_DAILY_EVENT = "analysis_rate_limit_daily_triggered"
RATE_LIMIT_SOURCE_HOURLY_EVENT = "analysis_rate_limit_source_hourly_triggered"

# ADR-0015, `docs/COST_MODEL.md §3.2`: единственный способ заметить, что
# cache-префикс сломался, — не видно без метрики. Payload — `AnalysisUsage`
# как JSON (счётчики токенов, не PII), пишется в той же транзакции, что и
# `mark_analysis_succeeded`, ровно один раз на успешный анализ — не на
# каждый проход воркера (в отличие от rate-limit событий, здесь нет
# повторяющегося "зависшего" состояния, которое могло бы задедуплицировать).
USAGE_RECORDED_EVENT = "analysis_usage_recorded"

# "Ограниченный retry" называет ARCHITECTURE.md §5.1 («DeepSeek недоступен →
# ограниченный retry, затем analysis_failed»), но ни SECURITY.md, ни
# ADR-0011, ни ARCHITECTURE.md, ни PROJECT_LOGIC не называют ЧИСЛО для
# внешнего (across-tick) analysis-retry — только для внутреннего повтора
# самого `N8nAnalysisClient` (upstream retry — свои 2, response retry —
# ровно 1, уже зафиксировано в integrations/n8n_client.py). Значение ниже —
# ПРЯМАЯ аналогия с `services.ingestion.DEFAULT_MAX_DOWNSTREAM_ATTEMPTS`
# (тот же класс решения: сколько раз периодический воркер подбирает
# застрявшую строку, прежде чем считать её терминально неудачной), а НЕ
# число, взятое из спецификации. Открытый вопрос, зафиксированный явно (как
# и требует задача) — подлежит подтверждению/переопределению владельцем
# проекта, а не тихому принятию по умолчанию.
DEFAULT_MAX_ANALYSIS_ATTEMPTS = 5

# error_code для строк, восстановленных `AnalysisPipeline.recover_interrupted`
# при старте — отличим от реального класса исключения, сама по себе
# фиксированная строка без текста/PII (SECURITY.md §5). Значение совпадает по
# смыслу (не по импорту) с `services.ingestion.PROCESS_INTERRUPTED_ERROR_CODE`:
# два независимых конвейера, совпадение имени — не повод делить константу.
PROCESS_INTERRUPTED_ERROR_CODE = "ProcessInterrupted"


def _prefilter_result_from_stored(stored: StoredMessage) -> PrefilterResult | None:
    """Восстанавливает `PrefilterResult`, сохранённый Phase 4, БЕЗ пересчёта.

    Требование 4 задачи: использовать СОХРАНЁННЫЙ результат
    (`prefilter_decision`/`prefilter_signals`), не вызывать
    `filtering.evaluate_prefilter` заново — у этого слоя и нет доступа к
    `FiltersConfig`, а пересчёт мог бы разойтись с тем, что реально привело
    строку в `pending_analysis`.

    `None`, если строка почему-то дошла до `pending_analysis` без сохранённого
    решения или с повреждённым значением — не ожидается при нормальной работе
    `services/prefilter_downstream.py` (он пишет решение и статус ОДНИМ
    атомарным `UPDATE`), но это не повод пересчитывать вместо восстановления,
    только повод пропустить строку (симметрично тому, как `run_pending_
    analysis_once` пропускает строку, для которой `to_source_message` вернул
    `None` — retention, а не баг этого кода). `pydantic.ValidationError`
    — подкласс `ValueError`, поэтому один `except` покрывает и битый enum
    (`prefilter_decision`), и невалидные `signals`.
    """
    if stored.prefilter_decision is None:
        return None
    try:
        decision = PrefilterDecision(stored.prefilter_decision)
        return PrefilterResult(decision=decision, signals=stored.prefilter_signals or [])
    except ValueError:
        return None


class AnalysisPipeline:
    """Claim/attempt/resolve для `pending_analysis` (см. докстринг модуля)."""

    def __init__(
        self,
        *,
        coordinator: WriteCoordinator,
        handler: AnalysisHandler,
        max_analysis_attempts: int = DEFAULT_MAX_ANALYSIS_ATTEMPTS,
        max_analyses_per_day: int | None = None,
        max_analyses_per_source_per_hour: int | None = None,
        now: NowFunc = lambda: datetime.now(UTC),
    ) -> None:
        """`max_analyses_per_day`/`max_analyses_per_source_per_hour` — `None`
        (дефолт, сохраняет поведение всех существующих вызывающих без
        изменений, тот же приём, что `dry_run: bool = False` в
        `ReportDeliveryService`, Defect B fix) означает «лимит отключён» —
        реальный процесс (`bootstrap.py`) всегда передаёт настоящие значения
        из `MAX_ANALYSES_PER_DAY`/`MAX_ANALYSES_PER_SOURCE_PER_HOUR`
        (`.env.example`, `docs/COST_MODEL.md §6`), fail-fast провалидированные
        как положительные целые (`ConfigError` иначе) — молчаливого
        «отключить лимит в проде опечаткой в `.env`» не предусмотрено:
        единственный способ отключить лимит — явно передать `None` в код,
        не через переменную окружения.
        """
        self._coordinator = coordinator
        self._handler = handler
        self._max_analysis_attempts = max_analysis_attempts
        self._max_analyses_per_day = max_analyses_per_day
        self._max_analyses_per_source_per_hour = max_analyses_per_source_per_hour
        self._now = now

    @property
    def max_analysis_attempts(self) -> int:
        return self._max_analysis_attempts

    async def recover_interrupted(self) -> int:
        """Восстанавливает `analyzing`-строки, оставшиеся от прерванного процесса.

        Вызывать один раз при старте воркера, до первого прохода
        `run_pending_analysis_once` (требование 3). Безопасно без
        произвольного lease-timeout по тому же аргументу, что
        `IngestionPipeline.recover_interrupted`: single writer (ADR-0004)
        гарантирует, что на момент старта нового процесса ни один claim
        `analyzing` не может быть активным — единственный источник таких
        строк это предыдущий процесс, которого уже нет. Возвращает число
        восстановленных строк — только для лога-счётчика.
        """
        async with self._coordinator.transaction() as uow:
            return await uow.messages.recover_interrupted_analysis(
                max_attempts=self._max_analysis_attempts,
                error_code=PROCESS_INTERRUPTED_ERROR_CODE,
            )

    async def _consume_rate_limit(self, uow: UnitOfWork, source_id: str) -> str | None:
        """Проверяет И расходует бюджет ОБОИХ лимитов атомарно, либо не трогает ни один.

        Возвращает `None` (разрешено, оба счётчика инкрементированы) либо имя
        сработавшего лимита (`"daily"`/`"source_hourly"`, ничего не
        инкрементировано вообще — ни разу не «наполовину списано»). Дневной
        проверяется ПЕРВЫМ и без побочных эффектов до решения: если он уже
        исчерпан, часовой-на-источник счётчик другого, возможно ещё не
        исчерпанного источника не должен расходоваться зря на отклонённую
        попытку — оба чтения выполняются ДО любой записи (см. докстринг
        `AnalysisRateLimitRepository`, атомарность даёт единая транзакция
        вызывающего кода — `attempt_analysis` ниже, не эта функция сама по
        себе). Отсутствие лимита (`None` в конструкторе) пропускает
        соответствующую проверку целиком — не создаёт и не трогает
        соответствующую таблицу счётчиков.

        `now = self._now()` вызывается РОВНО ОДИН раз за попытку (requirement
        задачи) — `window_date`/`window_hour` оба вычислены из одного и того
        же захваченного момента, переход через полночь/границу часа МЕЖДУ
        двумя вызовами `self._now()` структурно невозможен, потому что
        второго вызова просто нет.

        `system_events` пишется НЕ на каждую блокировку, а один раз на окно
        (`try_mark_daily_event_logged`/`try_mark_source_hourly_event_logged`,
        `AnalysisRateLimitRepository`, исправлено 2026-07-22 — заблокированное
        сообщение остаётся `pending_analysis` и рассматривается заново
        каждым проходом воркера, пока лимит не сброшен; без дедупа это
        писало бы одно и то же событие на каждый такой проход, не
        ограниченный рост).
        """
        now = self._now()
        if self._max_analyses_per_day is not None:
            window_date = now.strftime("%Y-%m-%d")
            day_count = await uow.rate_limits.get_daily_count(window_date)
            if day_count >= self._max_analyses_per_day:
                if await uow.rate_limits.try_mark_daily_event_logged(window_date):
                    await uow.events.record(
                        RATE_LIMIT_DAILY_EVENT,
                        json.dumps(
                            {
                                "window": window_date,
                                "limit": self._max_analyses_per_day,
                                "count": day_count,
                            }
                        ),
                    )
                return "daily"

        if self._max_analyses_per_source_per_hour is not None:
            window_hour = now.strftime("%Y-%m-%dT%H")
            hour_count = await uow.rate_limits.get_source_hourly_count(source_id, window_hour)
            if hour_count >= self._max_analyses_per_source_per_hour:
                if await uow.rate_limits.try_mark_source_hourly_event_logged(
                    source_id, window_hour
                ):
                    await uow.events.record(
                        RATE_LIMIT_SOURCE_HOURLY_EVENT,
                        json.dumps(
                            {
                                "window": window_hour,
                                "source_id": source_id,
                                "limit": self._max_analyses_per_source_per_hour,
                                "count": hour_count,
                            }
                        ),
                    )
                return "source_hourly"

        if self._max_analyses_per_day is not None:
            await uow.rate_limits.increment_daily(now.strftime("%Y-%m-%d"))
        if self._max_analyses_per_source_per_hour is not None:
            await uow.rate_limits.increment_source_hourly(source_id, now.strftime("%Y-%m-%dT%H"))
        return None

    async def attempt_analysis(
        self, row_id: int, message: SourceMessage, prefilter: PrefilterResult
    ) -> None:
        """Один claim + rate-limit gate + один вызов `handler` + атомарное разрешение исхода.

        Единственная точка, где `handler` (а значит, и `N8nAnalysisClient.
        analyze`) вообще вызывается для этой строки за один проход — claim
        атомарен (`WHERE status = 'pending_analysis'`), конкурентная попытка
        над той же строкой получает `claimed=False` и не делает ничего
        (защита от двойного вызова, требование 7).

        Rate-limit gate (`docs/COST_MODEL.md §6`) идёт СРАЗУ ПОСЛЕ успешного
        claim'а, ДО вызова `handler` — только победитель гонки за claim тратит
        бюджет счётчиков (ровно один раз на реально предпринятую попытку, то
        же свойство, что уже даёт `claim_for_analysis` для `analysis_attempts`/
        HTTP-вызовов, требование 7). Если лимит сработал — claim откатывается
        (`mark_analysis_rate_limited`: `analyzing` → `pending_analysis`, БЕЗ
        инкремента `analysis_attempts`/`analysis_error_code` — не ошибка, а
        отсрочка) и `handler` не вызывается вообще: ни одного HTTP-вызова к
        n8n/DeepSeek этой попыткой не сделано.
        """
        async with self._coordinator.transaction() as uow:
            claimed = await uow.messages.claim_for_analysis(row_id)
        if not claimed:
            return  # строка уже в работе у другого вызова прямо сейчас

        async with self._coordinator.transaction() as uow:
            blocked_by = await self._consume_rate_limit(uow, message.source_id)
        if blocked_by is not None:
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_analysis_rate_limited(row_id)
            _LOGGER.info(
                "analysis deferred: rate limit reached, no n8n/DeepSeek call made, "
                "message stays pending_analysis for a later pass",
                extra={"source_id": message.source_id, "limit": blocked_by},
            )
            return

        try:
            outcome = await self._handler(message, prefilter)
        except Exception as exc:
            # Верхняя граница цикла обработки (PROJECT_RULES §6): `handler`
            # уже перехватывает все типизированные `N8n*Error` и превращает
            # их в `AnalysisOutcome` — сюда попадает только НЕПРЕДВИДЕННАЯ
            # ошибка (баг). Не проглатываем молча, но и не роняем поток:
            # строка возвращается в очередь по обычной ограниченной политике,
            # тем же путём, что и распознанные временные ошибки.
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_analysis_retry_or_failed(
                    row_id,
                    error_code=type(exc).__name__,
                    max_attempts=self._max_analysis_attempts,
                )
            _LOGGER.warning(
                "analysis handler raised an unexpected exception; message returned to "
                "a retryable or terminal state (attempts bounded by max_analysis_attempts)",
                extra={"error_code": type(exc).__name__},
            )
            return

        async with self._coordinator.transaction() as uow:
            if outcome.status == "analysis_completed":
                if outcome.analysis_result_json is None:
                    raise RuntimeError(
                        "AnalysisOutcome: status='analysis_completed' без analysis_result_json"
                    )
                await uow.messages.mark_analysis_succeeded(
                    row_id, analysis_result_json=outcome.analysis_result_json
                )
                if outcome.usage_json is not None:
                    await uow.events.record(USAGE_RECORDED_EVENT, outcome.usage_json)
            elif outcome.status == "analysis_failed":
                if outcome.error_code is None:
                    raise RuntimeError("AnalysisOutcome: status='analysis_failed' без error_code")
                await uow.messages.mark_analysis_failed(
                    row_id,
                    error_code=outcome.error_code,
                    error_detail=outcome.error_detail,
                )
            else:  # "pending_analysis" — временная ошибка, вернуть в очередь
                if outcome.error_code is None:
                    raise RuntimeError(
                        "AnalysisOutcome: status='pending_analysis' без error_code"
                    )
                await uow.messages.mark_analysis_retry_or_failed(
                    row_id,
                    error_code=outcome.error_code,
                    error_detail=outcome.error_detail,
                    max_attempts=self._max_analysis_attempts,
                )


async def run_pending_analysis_once(
    pipeline: AnalysisPipeline,
    conn: aiosqlite.Connection,
    *,
    batch_size: int = 100,
) -> int:
    """Один проход: подбирает `pending_analysis`-строки и пытается их анализировать.

    Симметрична `services.ingestion.retry_received_messages`, но нет парного
    «горячего» пути (см. докстринг модуля) — это единственная точка входа
    analysis-конвейера. Возвращает число строк, для которых была
    предпринята попытка (не обязательно успешная); одна ошибка не
    останавливает проход остальных (`PROJECT_RULES §6`).
    """
    candidates = await ProcessedMessageRepository(conn).list_analysis_retryable(
        max_attempts=pipeline.max_analysis_attempts, limit=batch_size
    )
    attempted = 0
    for stored in candidates:
        message = to_source_message(stored)
        if message is None:
            continue  # содержимое уже вычищено retention — нечего анализировать
        prefilter = _prefilter_result_from_stored(stored)
        if prefilter is None:
            continue  # нет сохранённого решения префильтра — восстанавливать нечего
        await pipeline.attempt_analysis(stored.id, message, prefilter)
        attempted += 1
    return attempted


async def _run_periodic_analysis(
    pipeline: AnalysisPipeline,
    conn: aiosqlite.Connection,
    *,
    interval_seconds: float,
    sleep: SleepFunc,
) -> None:
    """Периодический опрос `pending_analysis` (симметрично `services.ingestion.
    _run_periodic_maintenance`). У этого конвейера нет отдельного «горячего»
    пути (см. докстринг модуля) — единственная работа периодики: один проход
    `run_pending_analysis_once` за тик. Отмена (`task.cancel()`) прерывает цикл
    на текущей точке `await`, безопасно в любой момент — тот же аргумент, что
    и у `_run_periodic_maintenance` (ни один вызов внутри прохода не держит
    блокировку дольше одного сообщения).
    """
    while True:
        await run_pending_analysis_once(pipeline, conn)
        await sleep(interval_seconds)


class AnalysisWorkerHandle:
    """Дескриптор запущенного `run_analysis_worker`.

    Симметричен `services.ingestion.IngestionHandle`, но держит одну задачу,
    не две — у analysis-воркера нет отдельного live-пути (см. докстринг
    модуля). `shutdown()` отменяет периодическую задачу и дожидается её
    завершения; `asyncio.CancelledError` — ожидаемый исход отмены и
    подавляется, любое другое исключение (баг цикла) пробрасывается наружу,
    как и в `IngestionHandle.shutdown()`.
    """

    def __init__(self, *, task: asyncio.Task[None]) -> None:
        self._task = task

    @property
    def task(self) -> asyncio.Task[None]:
        return self._task

    async def shutdown(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


async def run_analysis_worker(
    *,
    coordinator: WriteCoordinator,
    handler: AnalysisHandler,
    conn: aiosqlite.Connection,
    interval_seconds: float,
    max_analysis_attempts: int = DEFAULT_MAX_ANALYSIS_ATTEMPTS,
    max_analyses_per_day: int | None = None,
    max_analyses_per_source_per_hour: int | None = None,
    now: NowFunc = lambda: datetime.now(UTC),
    sleep: SleepFunc = asyncio.sleep,
) -> AnalysisWorkerHandle:
    """Запускает analysis-воркер: recovery, затем периодический опрос `pending_analysis`.

    Симметрична `services.ingestion.run_ingestion`, но без live-пути — единственная
    работа этого конвейера уже существует как `run_pending_analysis_once`, эта
    функция лишь заводит её как отменяемую фоновую задачу на интервале
    (composition root — `bootstrap.py` — вызывает её вместо того, чтобы писать
    свой цикл опроса).

    `recover_interrupted()` вызывается один раз здесь, ДО первого прохода —
    тот же аргумент безопасности, что и `IngestionPipeline.recover_interrupted`
    (single writer, ADR-0004): на момент старта нового процесса не может быть
    активного `analyzing`-claim от кого-то ещё, единственный источник таких
    строк — предыдущий процесс, которого уже нет.

    `max_analyses_per_day`/`max_analyses_per_source_per_hour` — `None` по
    умолчанию (лимит отключён, сохраняет поведение всех существующих
    вызывающих), `bootstrap.py` передаёт настоящие значения из `AppConfig`.
    """
    pipeline = AnalysisPipeline(
        coordinator=coordinator,
        handler=handler,
        max_analysis_attempts=max_analysis_attempts,
        max_analyses_per_day=max_analyses_per_day,
        max_analyses_per_source_per_hour=max_analyses_per_source_per_hour,
        now=now,
    )
    recovered = await pipeline.recover_interrupted()
    if recovered:
        _LOGGER.warning(
            "recovered analyzing rows left by an interrupted process",
            extra={"recovered_count": recovered},
        )
    task = asyncio.create_task(
        _run_periodic_analysis(pipeline, conn, interval_seconds=interval_seconds, sleep=sleep)
    )
    return AnalysisWorkerHandle(task=task)
