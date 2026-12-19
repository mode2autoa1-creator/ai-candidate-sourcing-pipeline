"""Единый ingestion-процесс: live listener + catch-up → один и тот же storage-путь.

Allowlist и нормализация уже одинаковы для `listen()`/`fetch_since()` — оба
метода `TelegramSourceClient` внутри проходят через один `telegram.normalize.
parse_message` (см. `TelethonSourceClient`), так что здесь это не дублируется.
Этот модуль отвечает только за то, что относится к `services/` по
`PROJECT_RULES §3` — порядок шагов и storage-правила:

* `IngestionPipeline.ingest`/`attempt_downstream` — единственная точка, где
  нормализованное `SourceMessage` превращается в строку `processed_messages`,
  сдвиг курсора и (после COMMIT) попытку `downstream`. И свежая доставка
  (`ingest`), и периодический retry (`retry_received_messages`) вызывают
  именно `attempt_downstream` — гарантированно один и тот же путь.
* `run_ingestion` — порядок запуска: сначала ПОДТВЕРЖДЁННАЯ подписка
  live-слушателя (через `ready`-сигнал протокола, не такты event loop), потом
  периодический цикл catch-up + retry-развёртки. Пересечение сообщений между
  live и catch-up безопасно устраняет `UNIQUE(chat_id, message_id)` в
  `processed_messages` (`ARCHITECTURE §5.2`) — координации между путями нет и
  не должно быть.

**Один writer** (ADR-0004): все обращения к одному `aiosqlite.Connection` из
конкурентных источников (live-задача, периодическая задача) сериализуются
через `storage.repositories.WriteCoordinator` вокруг каждой отдельной
транзакции. `IngestionPipeline` требует `coordinator` явно (не строит свой
лок сам) — если `AnalysisPipeline` (Phase 5, второй шаг) когда-нибудь будет
работать на ТОМ ЖЕ соединении, оба обязаны получить один и тот же
`WriteCoordinator` от вызывающего кода (composition root), иначе гарантия
единственного writer'а нарушится молча. Порядок обработки *внутри одного
источника* предсказуем: catch-up идёт по возрастанию `message_id`
последовательным `for` с `await`, live обрабатывает события по одному в
порядке доставки Telethon.

## Восстанавливаемая обработка `received` (требования 2–5, четвёртый шаг)

Между вставкой строки и попыткой `downstream` строка проходит через явный
claim, чтобы исключить одновременную повторную передачу одного сообщения:

```text
received --[claim]--> processing --[downstream ok]--> DownstreamOutcome.status
                          \\           (Phase 4: prefilter_rejected | pending_analysis)
                           --[downstream упал, попытки остались]--> received (attempts+1)
                          \\
                           --[попытки исчерпаны]--> ingestion_failed (терминально)
```

`processing --[downstream ok]-->` больше не жёстко `pending_analysis`: с Phase 4
(`services/prefilter_downstream.py`) `downstream` — реальный детерминированный
префильтр, и решает САМ, куда вести строку (`DownstreamOutcome.status`,
`attempt_downstream` только пишет то, что вернул downstream — не выбирает
статус сам). `prefilter_rejected` — терминальный статус фильтрации, был в
CHECK `001_initial.sql` с самого начала, но до Phase 4 не использовался ни
одним downstream.

`processing` — статус из `migrations/004_processing_claim_status.sql`:
существующих статусов объективно не хватало, чтобы отличить «доступно для
попытки» от «прямо сейчас обрабатывается». `claim_for_processing` атомарен
(`UPDATE ... WHERE status='received'`) — вторая одновременная попытка (свежая
доставка и retry-развёртка над одной и той же строкой, гонка в окне между
COMMIT вставки и вызовом claim) получает `False` и просто ничего не делает.

`ingestion_failed` — новый терминальный статус (`migrations/
005_author_and_ingestion_failed_status.sql`): переход в него — часть того же
атомарного `UPDATE`, что и возврат в `received` (`CASE` в `SET`,
`ProcessedMessageRepository.mark_processing_failed`/`recover_interrupted`) —
нет окна, где `attempts` уже исчерпаны, а строка ещё выглядит как «доступна
для повтора» (требование 5). Отдельный от `analysis_failed` (Phase 4+:
контентная причина отказа модели) — `ingestion_failed` про транспорт
(downstream недоступен/падает), не про содержимое сообщения.

Ошибка транзакции (запись/сдвиг курсора, до claim) — курсор не продвинут,
строка не закоммичена: следующий catch-up увидит сообщение как ещё не
виденное и повторит сам, без специального кода.

Восстановление после краха процесса (требование 3): если процесс упал между
`claim_for_processing` и разрешением исхода, строка осталась в `processing`
навсегда бы не осталась — при следующем старте `IngestionPipeline.
recover_interrupted` (вызывается из `run_ingestion` один раз, до
live-слушателя) переводит все такие строки по тому же правилу, что и обычный
отказ downstream (`received` с `attempts+1`, либо сразу `ingestion_failed`,
если попытки уже исчерпаны). Безопасно без произвольного lease-timeout: один
writer (ADR-0004) — на момент старта нового процесса ничто не может держать
активный claim, единственный источник `processing`-строк — предыдущий
процесс, которого уже нет.

Backoff между попытками — это сам интервал periodic maintenance (требование 6
про backoff адресовано FloodWait/reconnect в `telegram/telethon_client.py`, а
не generic-downstream: экспоненциальный backoff на уровне отдельного
сообщения потребовал бы ещё одного поля расписания в схеме, что не оправдано —
детерминированный префильтр (Phase 4) практически не может упасть транспортно,
а если и упадёт — это баг конфигурации/кода, не временный сбой сети).

Все поля `SourceMessage` (включая `AuthorMetadata`, `url`, `has_attachment`)
сохраняются вместе со строкой (`ProcessedMessageRepository.record`,
`migrations/005_...`, `006_...`) и восстанавливаются обратно одной канонической
функцией — `storage/repositories.py::to_source_message` — а не собственной
логикой этого модуля: `retry_received_messages` вызывает её напрямую, поэтому
свежая доставка (объект как есть, из Telegram) и восстановленный после
retry/перезапуска объект не могут разойтись по формату (требование 4).

Retention (`storage/repositories.py::MessageRetentionRepository.purge_content`)
не трогает строки в `received`/`processing` — сообщение, ещё не прошедшее
ingestion-retry, не теряет `original_text`/`url` из-под работающей
retry-попытки.

Логи — только идентификаторы и класс исключения (`SECURITY.md §5`): никогда
текст сообщения, `username`, `display_name` (требование 7).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal

import aiosqlite

from candidate_parser.domain.models import SourceConfig, SourceMessage
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    SourceCursorRepository,
    UnitOfWork,
    WriteCoordinator,
    to_source_message,
)
from candidate_parser.telegram.client import TelegramSourceClient

_LOGGER = logging.getLogger(__name__)


# Допустимые значения `DownstreamOutcome.status` — подмножество CHECK на
# `processed_messages.status` (`migrations/001_initial.sql`, `004_...`,
# `005_...`), а именно те статусы, в которые строка может перейти из
# `processing` РЕШЕНИЕМ downstream (`mark_processing_succeeded`). `received`/
# `processing`/`ingestion_failed` сюда намеренно не входят — ими управляют
# `claim_for_processing`/`mark_processing_failed`/`recover_interrupted`
# (транспортный исход попытки, не решение downstream, см. докстринг модуля).
# `Literal`, а не `str`: узкий тип статически ловит опечатку/незаявленный
# статус в любом будущем `DownstreamHandler` (requirement 1), не меняя ни
# одного из уже используемых значений (Phase 4: `prefilter_rejected`/
# `pending_analysis`). Значения для Phase 5+ (`analysis_failed`,
# `analysis_completed`) и Phase 7 (`report_*`) уже в CHECK с самого начала —
# добавлены здесь заранее, потому что тип один на все будущие downstream, а
# не потому что их кто-то уже возвращает.
DownstreamStatus = Literal[
    "prefilter_rejected",
    "pending_analysis",
    "analysis_failed",
    "analysis_completed",
    "report_pending",
    "report_sent",
    "report_failed",
]


@dataclass(frozen=True, slots=True)
class DownstreamOutcome:
    """Итог успешного вызова ``downstream``: в какой статус переводить строку
    и что писать в ``processed_messages`` для аудита.

    Phase 3 downstream был заглушкой без решения — единственным исходом
    считался ``pending_analysis``, захардкоженный в ``attempt_downstream``.
    Phase 4 подключает первый настоящий downstream (детерминированный
    префильтр, ``services/prefilter_downstream.py``), который реально решает
    между ``prefilter_rejected`` (терминальный статус фильтрации, уже был в
    CHECK ``001_initial.sql``) и ``pending_analysis`` — решение теперь
    принимает downstream, а не эта функция.

    ``prefilter_decision``/``prefilter_signals`` соответствуют колонкам
    ``migrations/007_prefilter_result.sql``: ``None``/``()`` для downstream,
    которому нечего аудировать (значения по умолчанию сохраняют старое
    поведение любого будущего простого downstream).
    """

    status: DownstreamStatus
    prefilter_decision: str | None = None
    prefilter_signals: tuple[str, ...] = field(default_factory=tuple)


DownstreamHandler = Callable[[SourceMessage], Awaitable[DownstreamOutcome]]
SleepFunc = Callable[[float], Awaitable[None]]

# "Backoff" для retry — сам интервал periodic maintenance (см. докстринг
# модуля), поэтому единственная граница, нужная downstream-повтору — сколько
# всего попыток допустимо, прежде чем строка перестанет попадать в выборку.
DEFAULT_MAX_DOWNSTREAM_ATTEMPTS = 5

# Сколько ждём подтверждения подписки live-слушателя, прежде чем считать это
# поломкой контракта `TelegramSourceClient.listen` (а не просто медленным
# стартом) и остановить его.
DEFAULT_LISTENER_READY_TIMEOUT_SECONDS = 30.0

# error_code для строк, восстановленных IngestionPipeline.recover_interrupted
# при старте (см. докстринг модуля) — отличим от реального класса исключения,
# сама по себе фиксированная строка без текста/PII (SECURITY.md §5).
PROCESS_INTERRUPTED_ERROR_CODE = "ProcessInterrupted"


class ListenerNotReadyError(Exception):
    """Live-слушатель не подтвердил подписку (`ready.set()`) за отведённое время.

    Либо реализация `TelegramSourceClient.listen` не соблюдает контракт
    (подписка синхронно, до первого `await`), либо сама подписка виснет —
    в обоих случаях запускать catch-up без гарантии «live раньше catch-up»
    небезопасно (требование 1), поэтому `run_ingestion` останавливается явно,
    а не тихо продолжает с сомнительной гарантией.
    """


class IngestionPipeline:
    """Общий storage-путь для сообщений из live и catch-up (требование 1)."""

    def __init__(
        self,
        *,
        coordinator: WriteCoordinator,
        downstream: DownstreamHandler,
        enabled_source_ids: frozenset[str],
        max_downstream_attempts: int = DEFAULT_MAX_DOWNSTREAM_ATTEMPTS,
    ) -> None:
        self._coordinator = coordinator
        self._downstream = downstream
        self._enabled_source_ids = enabled_source_ids
        self._max_downstream_attempts = max_downstream_attempts

    @property
    def max_downstream_attempts(self) -> int:
        return self._max_downstream_attempts

    async def recover_interrupted(self) -> int:
        """Восстанавливает `processing`-строки, оставшиеся от прерванного процесса.

        Вызывать один раз при старте (см. `run_ingestion`), до live-слушателя
        и catch-up: `ProcessedMessageRepository.recover_interrupted` — single
        writer гарантирует, что на момент старта активных claim нет (требование
        3). Возвращает число восстановленных строк — только для лога-счётчика,
        не идентификаторов сообщений.
        """
        async with self._coordinator.transaction() as uow:
            return await uow.messages.recover_interrupted(
                max_attempts=self._max_downstream_attempts,
                error_code=PROCESS_INTERRUPTED_ERROR_CODE,
            )

    async def ingest(self, message: SourceMessage) -> None:
        """Точка входа для свежей доставки (live или catch-up).

        `enabled_source_ids` — защита в глубину (требование 3): и `listen()`,
        и `fetch_since()` уже обязаны отдавать только allowlisted/enabled
        источники, но `ingest()` не доверяет этому вслепую.
        """
        if message.source_id not in self._enabled_source_ids:
            return  # выключенный/несконфигурированный источник — игнорируем

        try:
            async with self._coordinator.transaction() as uow:
                row_id = await uow.messages.record(message)
                # Курсор двигается на КАЖДОЕ увиденное сообщение, а не только
                # на новое: catch-up, повторно увидевший уже записанный live
                # строкой message_id, всё равно обязан продвинуть курсор мимо
                # него — иначе он никогда не сдвинется дальше (G-05).
                await uow.cursors.advance(message.source_id, message.message_id)
            # COMMIT завершён здесь (выход из `async with UnitOfWork`) — до
            # любого обращения к downstream (требование 4 предыдущего шага).
        except Exception:
            _LOGGER.warning(
                "ingestion transaction failed; not committed, cursor unchanged — "
                "next catch-up will see this message again",
                extra={
                    "source_id": message.source_id,
                    "chat_id": message.chat_id,
                    "message_id": message.message_id,
                },
            )
            return

        if row_id is None:
            return  # дубль live/catch-up: строка уже существует

        await self.attempt_downstream(row_id, message)

    async def seed_cursor(self, source_id: str, message_id: int) -> None:
        """Продвигает курсор источника напрямую, без обработки сообщений.

        Единственный вызывающий — `run_catchup` для СОВЕРШЕННО нового
        источника: вместо `fetch_since(source, None)` (вся история чата)
        курсор сразу ставится на текущее последнее сообщение (см.
        `TelegramSourceClient.latest_message_id`), через тот же
        `_coordinator`, что и остальные writes (единственный writer, ADR-0004).
        """
        async with self._coordinator.transaction() as uow:
            await uow.cursors.advance(source_id, message_id)

    async def attempt_downstream(self, row_id: int, message: SourceMessage) -> None:
        """Один claim + одна попытка `downstream` + атомарное разрешение исхода.

        Единственная точка, где `downstream` вообще вызывается — используется
        и `ingest()` (свежая доставка), и `retry_received_messages` (периодический
        повтор), поэтому обе гарантированно не могут обработать одну строку
        одновременно (требование 4): `claim_for_processing` атомарен, вторая
        параллельная попытка просто получает `False` и не делает ничего.
        """
        async with self._coordinator.transaction() as uow:
            claimed = await uow.messages.claim_for_processing(row_id)
        if not claimed:
            return  # строка уже в работе у другого вызова прямо сейчас

        try:
            outcome = await self._downstream(message)
        except Exception as exc:
            async with self._coordinator.transaction() as uow:
                await uow.messages.mark_processing_failed(
                    row_id,
                    error_code=type(exc).__name__,
                    max_attempts=self._max_downstream_attempts,
                )
            _LOGGER.warning(
                "downstream handler failed; message returned to a retryable or "
                "terminal state (attempts bounded by max_downstream_attempts)",
                extra={
                    "source_id": message.source_id,
                    "chat_id": message.chat_id,
                    "message_id": message.message_id,
                    "error_code": type(exc).__name__,
                },
            )
            return

        async with self._coordinator.transaction() as uow:
            await uow.messages.mark_processing_succeeded(
                row_id,
                status=outcome.status,
                prefilter_decision=outcome.prefilter_decision,
                prefilter_signals=outcome.prefilter_signals,
            )


async def retry_received_messages(
    pipeline: IngestionPipeline,
    conn: aiosqlite.Connection,
    *,
    max_attempts: int,
    batch_size: int = 100,
) -> int:
    """Один проход: подбирает застрявшие `received`-строки и повторяет `downstream`.

    Возвращает число строк, для которых была предпринята попытка (не
    обязательно успешная). Одна строка — одна ошибка не останавливает проход
    остальных (`PROJECT_RULES §6`).
    """
    candidates = await ProcessedMessageRepository(conn).list_retryable(
        max_attempts=max_attempts, limit=batch_size
    )
    attempted = 0
    for stored in candidates:
        message = to_source_message(stored)
        if message is None:
            continue
        await pipeline.attempt_downstream(stored.id, message)
        attempted += 1
    return attempted


async def consume_live(
    client: TelegramSourceClient,
    pipeline: IngestionPipeline,
    *,
    ready: asyncio.Event | None = None,
) -> None:
    """Живой поток: каждое нормализованное сообщение идёт в общий pipeline.

    Работает, пока не отменят (`listen()` не завершается сам). Останов клиента
    — при выходе из цикла в любом случае (нормальном или через отмену), чтобы
    не оставить соединение открытым без потребителя.
    """
    try:
        async for message in client.listen(ready=ready):
            await pipeline.ingest(message)
    finally:
        await client.stop()


async def run_catchup(
    client: TelegramSourceClient,
    conn: aiosqlite.Connection,
    pipeline: IngestionPipeline,
    sources: Iterable[SourceConfig],
) -> None:
    """Один проход catch-up по источникам: возобновляется от сохранённого курсора.

    Курсор читается из storage (не с нуля) — перезапуск процесса продолжает с
    того же места, а не заново. Источники обрабатываются по одному
    последовательно; сообщения внутри источника — тоже последовательно, в
    порядке `message_id` (его отдаёт `fetch_since`, `reverse=True` у
    `TelethonSourceClient`), что даёт предсказуемый порядок обработки внутри
    источника.

    Отказ `fetch_since` для одного источника (например, сетевая ошибка) не
    прерывает catch-up остальных источников — тот же принцип «одно сообщение/
    источник не останавливает поток» (`PROJECT_RULES §6`), применённый на
    уровень выше сообщения. Ограниченный backoff на FloodWait/reconnect — уже
    внутри `TelethonSourceClient.fetch_since`/`start` (требование 6); здесь
    просто вызывающий код, который не знает о Telethon вообще.

    Выключенные источники пропускаются даже если попали в `sources` (требование
    3, защита в глубину — как и в `IngestionPipeline.ingest`).

    Источник, у которого курсор ещё не заведён (`SourceCursorRepository.get()
    == 0`), НЕ обрабатывается через `fetch_since` в этом проходе — см. ветку
    ниже, `client.latest_message_id`/`pipeline.seed_cursor`: полная история
    чата больше не тянется автоматически.
    """
    cursors = SourceCursorRepository(conn)
    for source in sources:
        if not source.enabled:
            continue
        last_seen = await cursors.get(source.id)
        if last_seen == 0:
            # Совершенно новый источник (курсор ещё не заведён): не тянем всю
            # историю чата одним проходом — курсор сразу продвигается до
            # текущего последнего сообщения, `fetch_since` в этом проходе не
            # вызывается вовсе. Риск неограниченного backfill был
            # задокументирован в DEPLOYMENT_RUNBOOK.md (Stage 8) как ручной
            # шаг оператора — 2026-08-04 он был пропущен при добавлении
            # нескольких источников разом, отсюда и автоматизация здесь.
            try:
                latest = await client.latest_message_id(source)
            except Exception:
                _LOGGER.warning(
                    "catch-up cursor seeding failed for new source; "
                    "will retry on next catch-up pass",
                    extra={"source_id": source.id},
                )
                continue
            if latest is not None:
                await pipeline.seed_cursor(source.id, latest)
            continue
        try:
            messages = await client.fetch_since(source, last_seen)
        except Exception:
            _LOGGER.warning(
                "catch-up fetch failed for source; will retry on next catch-up pass",
                extra={"source_id": source.id},
            )
            continue
        for message in messages:
            await pipeline.ingest(message)


async def _run_periodic_maintenance(
    client: TelegramSourceClient,
    conn: aiosqlite.Connection,
    pipeline: IngestionPipeline,
    sources: Iterable[SourceConfig],
    *,
    interval_seconds: float,
    sleep: SleepFunc,
) -> None:
    """catch-up + retry-развёртка на одном и том же интервале (требование 5).

    Один и тот же тик обслуживает оба (не заводим отдельный конфигурационный
    интервал под retry — его не было в задаче, а catch-up-интервал уже есть
    в `.env.example: CATCHUP_INTERVAL_SECONDS`). Отмена (`task.cancel()`)
    прерывает цикл на текущей точке `await` — безопасно в любой момент:
    `run_catchup`/`retry_received_messages` не держат блокировку дольше
    одного сообщения (требование про graceful shutdown).
    """
    while True:
        await run_catchup(client, conn, pipeline, sources)
        await retry_received_messages(
            pipeline, conn, max_attempts=pipeline.max_downstream_attempts
        )
        await sleep(interval_seconds)


class IngestionHandle:
    """Дескриптор запущенного `run_ingestion`: live-задача + периодическое обслуживание.

    Единственный способ остановить процесс — `shutdown()`: отменяет обе задачи
    и дожидается их завершения, распространяя наружу любое исключение, не
    являющееся отменой (`asyncio.CancelledError` подавляется — это ожидаемый
    результат самого `shutdown()`). `client.stop()` вызывается ровно один раз,
    изнутри `consume_live`, при завершении live-задачи.
    """

    def __init__(
        self, *, live_task: asyncio.Task[None], maintenance_task: asyncio.Task[None]
    ) -> None:
        self._live_task = live_task
        self._maintenance_task = maintenance_task

    @property
    def live_task(self) -> asyncio.Task[None]:
        return self._live_task

    @property
    def maintenance_task(self) -> asyncio.Task[None]:
        return self._maintenance_task

    async def shutdown(self) -> None:
        self._maintenance_task.cancel()
        self._live_task.cancel()
        results = await asyncio.gather(
            self._maintenance_task, self._live_task, return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                raise result


async def run_ingestion(
    *,
    client: TelegramSourceClient,
    conn: aiosqlite.Connection,
    sources: Iterable[SourceConfig],
    downstream: DownstreamHandler,
    catchup_interval_seconds: float,
    max_downstream_attempts: int = DEFAULT_MAX_DOWNSTREAM_ATTEMPTS,
    sleep: SleepFunc = asyncio.sleep,
    ready_timeout_seconds: float = DEFAULT_LISTENER_READY_TIMEOUT_SECONDS,
    coordinator: WriteCoordinator | None = None,
) -> IngestionHandle:
    """Запускает ingestion-процесс: live раньше catch-up, затем периодика (требования 1–5).

    Только `enabled` источники (требование 3) — как для регистрации в
    `sources` (FK для `processed_messages`/`source_cursors`), так и для
    catch-up. `client` уже должен быть построен с allowlist, включающим ровно
    те же источники (`telegram.allowlist.SourceAllowlist`) — это
    ответственность вызывающего кода, а не этой функции.

    Порядок:

    1. Зеркалим `enabled`-источники в таблицу `sources` одной транзакцией —
       до неё `processed_messages`/`source_cursors` не могут ссылаться на
       источник (FK).
    2. `pipeline.recover_interrupted()` — до сети и до первого claim этого
       процесса переводит строки, оставшиеся в `processing` от прерванного
       предыдущего процесса, обратно в `received`/`ingestion_failed`
       (требование 3). Single writer (ADR-0004) делает это безопасным: на
       этом этапе ни один claim ещё не мог быть открыт текущим процессом.
    3. `client.start()` — подключение (с ограниченным reconnect-backoff внутри
       `TelethonSourceClient`) и проверка авторизации, без интерактивного login.
    4. Запускаем `consume_live` как фоновую задачу и ждём ПОДТВЕРЖДЁННОЙ
       подписки (`ready.wait()`, контракт `TelegramSourceClient.listen`) —
       не такт event loop, а явный сигнал (требование 1). Таймаут —
       `ready_timeout_seconds`; если слушатель падает раньше подтверждения,
       его исключение поднимается сразу, не через таймаут.
    5. Запускаем периодическое обслуживание (`catch-up` + retry-развёртка,
       требование 5) как отдельную фоновую задачу на интервале
       `catchup_interval_seconds` (значение — из конфигурации вызывающего
       кода, например `.env.example: CATCHUP_INTERVAL_SECONDS`; сам модуль
       переменные окружения не читает).

    Возвращает `IngestionHandle`: обе задачи продолжают работать после
    возврата (в этом и смысл live listener и периодики). Управляемая остановка
    — `await handle.shutdown()`.

    `coordinator` — `WriteCoordinator`, которым `IngestionPipeline` сериализует
    запись на `conn` (см. докстринг модуля, «Один writer»). По умолчанию `None`:
    эта функция строит СВОЙ для одиночного ingestion-процесса на этом
    соединении — верно всегда, когда на `conn` не работает ничего другого.
    Если в будущем `AnalysisPipeline` будет делить это же соединение, вызывающий
    код (composition root) обязан построить один `WriteCoordinator(conn)` и
    передать его СЮДА и в `AnalysisPipeline` явно — этот параметр существует
    именно для такого случая.
    """
    enabled_sources = [source for source in sources if source.enabled]

    async with UnitOfWork(conn) as uow:
        for source in enabled_sources:
            await uow.sources.upsert(source)

    write_coordinator = coordinator if coordinator is not None else WriteCoordinator(conn)

    pipeline = IngestionPipeline(
        coordinator=write_coordinator,
        downstream=downstream,
        enabled_source_ids=frozenset(source.id for source in enabled_sources),
        max_downstream_attempts=max_downstream_attempts,
    )

    recovered = await pipeline.recover_interrupted()
    if recovered:
        _LOGGER.warning(
            "recovered processing rows left by an interrupted process",
            extra={"recovered_count": recovered},
        )

    await client.start()

    ready = asyncio.Event()
    live_task = asyncio.create_task(consume_live(client, pipeline, ready=ready))
    ready_waiter = asyncio.create_task(ready.wait())
    done, _pending = await asyncio.wait(
        {ready_waiter, live_task},
        timeout=ready_timeout_seconds,
        return_when=asyncio.FIRST_COMPLETED,
    )

    if live_task in done:
        # Слушатель завершился (упал) раньше, чем подтвердил подписку —
        # поднимаем настоящую причину, а не ждём таймаут вхолостую.
        ready_waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ready_waiter
        live_task.result()

    if ready_waiter not in done:
        ready_waiter.cancel()
        live_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await live_task
        raise ListenerNotReadyError(
            f"live listener didn't confirm subscription within {ready_timeout_seconds}s"
        )

    maintenance_task = asyncio.create_task(
        _run_periodic_maintenance(
            client,
            conn,
            pipeline,
            enabled_sources,
            interval_seconds=catchup_interval_seconds,
            sleep=sleep,
        )
    )

    return IngestionHandle(live_task=live_task, maintenance_task=maintenance_task)
