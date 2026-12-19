"""Единый ingestion-процесс: live listener + catch-up (Phase 3, offline resilience).

Всё против `FakeSourceClient` — реализует `TelegramSourceClient` без сети,
session и логина (требования задачи). База — временный SQLite (`tmp_path`,
`migrate()`), как и в `test_repositories.py`. Везде, где возможно, время не
ждём по-настоящему: `FakeSleep` записывает запрошенные задержки и возвращает
управление немедленно (требование 7).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.services.ingestion import (
    DownstreamOutcome,
    IngestionPipeline,
    ListenerNotReadyError,
    consume_live,
    retry_received_messages,
    run_catchup,
    run_ingestion,
)
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    SourceCursorRepository,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

# --- helpers -------------------------------------------------------------------

_ANONYMOUS_AUTHOR = AuthorMetadata()


def _source(source_id: str = "s1", *, chat_id: int = 1000, enabled: bool = True) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        name=f"Source {source_id}",
        telegram_chat_id=chat_id,
        enabled=enabled,
        languages=[LanguageCode.RU],
    )


def _message(
    source_id: str = "s1",
    *,
    chat_id: int = 1000,
    message_id: int = 1,
    text: str = "ищу работу python",
    published_at: datetime = datetime(2026, 7, 18, tzinfo=UTC),
    author: AuthorMetadata = _ANONYMOUS_AUTHOR,
    url: str | None = None,
    has_attachment: bool = False,
) -> SourceMessage:
    return SourceMessage(
        source_id=source_id,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        published_at=published_at,
        author=author,
        url=url,
        has_attachment=has_attachment,
    )


class DownstreamSpy:
    """Записывает вызовы; может «падать» N раз для выбранного message_id, потом успеть.

    Успешный исход — всегда `pending_analysis` без аудита (Phase 3-совместимое
    поведение генерик-downstream'а): реальное ветвление статуса — предмет
    отдельных Phase 4 тестов (`test_prefilter_downstream.py`), не этого файла.
    """

    def __init__(self, *, fail_times: dict[int, int] | None = None) -> None:
        self.calls: list[SourceMessage] = []
        self._remaining_failures = dict(fail_times or {})

    async def __call__(self, message: SourceMessage) -> DownstreamOutcome:
        remaining = self._remaining_failures.get(message.message_id, 0)
        if remaining > 0:
            self._remaining_failures[message.message_id] = remaining - 1
            raise RuntimeError("downstream boom")
        self.calls.append(message)
        return DownstreamOutcome(status="pending_analysis")


class FakeSleep:
    """Замена `asyncio.sleep`: не ждёт по-настоящему, только считает вызовы."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self._current = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        # Каждый вызов блокируется на СВОЁМ, свежем Event — без этого повторный
        # `advance()` мог бы отпустить сразу несколько будущих тиков одним махом
        # (уже установленный Event не блокирует), устроив бесконтрольный spin.
        gate = asyncio.Event()
        self._current = gate
        await gate.wait()

    def advance(self) -> None:
        """Отпускает ровно один текущий ожидающий вызов `sleep()`."""
        self._current.set()


class FakeSourceClient:
    """`TelegramSourceClient` без сети: живой поток — очередь, catch-up — словарь."""

    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.events: list[str] = []
        self.fetch_calls: list[tuple[str, int | None]] = []
        self._live_queue: asyncio.Queue[SourceMessage] = asyncio.Queue()
        self._catchup_results: dict[str, list[SourceMessage]] = {}
        self._on_fetch: dict[str, Callable[[], Awaitable[None]]] = {}
        self._subscribe_gate: asyncio.Event | None = None
        self._latest_message_id: dict[str, int | None] = {}
        self.latest_message_id_calls: list[str] = []

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def push_live(self, message: SourceMessage) -> None:
        self._live_queue.put_nowait(message)

    def set_catchup_results(self, source_id: str, messages: list[SourceMessage]) -> None:
        self._catchup_results[source_id] = messages

    def set_latest_message_id(self, source_id: str, value: int | None) -> None:
        self._latest_message_id[source_id] = value

    def on_fetch(self, source_id: str, hook: Callable[[], Awaitable[None]]) -> None:
        """Хук, который выполняется ВНУТРИ `fetch_since` до возврата результата —
        так тест может «доставить» live-событие ровно посреди catch-up."""
        self._on_fetch[source_id] = hook

    def delay_subscription_until(self, gate: asyncio.Event) -> None:
        """Подписка (`ready.set()`) произойдёт только после того, как `gate` будет
        установлен тестом — воспроизводит «подписка ещё не подтверждена»."""
        self._subscribe_gate = gate

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        return self._listen_gen(ready)

    async def _listen_gen(self, ready: asyncio.Event | None) -> AsyncIterator[SourceMessage]:
        if self._subscribe_gate is not None:
            await self._subscribe_gate.wait()
        self.events.append("subscribed")
        if ready is not None:
            ready.set()
        while True:
            message = await self._live_queue.get()
            self.events.append(f"live:{message.source_id}:{message.message_id}")
            yield message

    async def fetch_since(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        self.fetch_calls.append((source.id, last_message_id))
        self.events.append(f"fetch_since:{source.id}:{last_message_id}")
        hook = self._on_fetch.get(source.id)
        if hook is not None:
            await hook()
        return list(self._catchup_results.get(source.id, []))

    async def latest_message_id(self, source: SourceConfig) -> int | None:
        self.latest_message_id_calls.append(source.id)
        self.events.append(f"latest_message_id:{source.id}")
        return self._latest_message_id.get(source.id)


class NeverReadyFakeClient(FakeSourceClient):
    """`listen()` никогда не подтверждает подписку — для теста таймаута."""

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        return self._hang_forever()

    async def _hang_forever(self) -> AsyncIterator[SourceMessage]:
        await asyncio.Event().wait()  # никогда не завершится в рамках теста
        yield _message()  # pragma: no cover — недостижимо


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


async def _wait_until_subscribed(client: FakeSourceClient) -> None:
    # Подписке предшествуют две aiosqlite-операции в run_ingestion() (mirror
    # sources + recover_interrupted) — реальный OS-поток, тот же аргумент,
    # что у _wait_until ниже.
    for _ in range(1000):
        if "subscribed" in client.events:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("live listener так и не подписался")


async def _wait_until(predicate: Callable[[], bool], *, description: str) -> None:
    # aiosqlite ведёт отдельный OS-поток для самой SQLite-операции —
    # `asyncio.sleep(0)` не гарантирует ОС-квант времени фоновому потоку в
    # течение всех 2000 итераций (под ограниченным CPU это давало реальные
    # обрывы). Тот же приём, что уже в test_bootstrap.py/test_e2e_pipeline.py/
    # test_secret_boundaries.py.
    for _ in range(2000):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"не дождались: {description}")


# --- IngestionPipeline.ingest / attempt_downstream: общий storage-путь --------


async def test_ingest_records_advances_cursor_and_completes_downstream(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        await pipeline.ingest(_message("s1", chat_id=1000, message_id=5))

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 5)
        assert stored is not None
        assert stored.status == "pending_analysis"  # следующий статус по схеме
        assert stored.attempts == 0
        assert await SourceCursorRepository(conn).get("s1") == 5
        assert [m.message_id for m in downstream.calls] == [5]
    finally:
        await conn.close()


async def test_duplicate_message_ingested_once(db_path) -> None:
    """Дубль (например, повторная доставка live) обрабатывается один раз."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        message = _message("s1", chat_id=1000, message_id=7)

        await pipeline.ingest(message)
        await pipeline.ingest(message)

        assert len(downstream.calls) == 1
        assert await SourceCursorRepository(conn).get("s1") == 7
    finally:
        await conn.close()


async def test_cursor_advances_even_when_message_is_a_duplicate(db_path) -> None:
    """Курсор двигается на КАЖДОЕ увиденное сообщение, не только на новую строку
    (G-05): иначе catch-up, повторно увидевший то, что уже записал live, никогда
    не продвинул бы курсор дальше этой точки."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.messages.record(_message("s1", chat_id=1000, message_id=3))
            await uow.cursors.advance("s1", 3)

        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        await pipeline.ingest(_message("s1", chat_id=1000, message_id=3))

        assert await SourceCursorRepository(conn).get("s1") == 3
        assert downstream.calls == []  # дубль — downstream не вызывается повторно
    finally:
        await conn.close()


async def test_disabled_source_message_is_ignored(db_path) -> None:
    """Требование 3: сообщение источника вне `enabled_source_ids` не сохраняется
    и не идёт в downstream, даже если каким-то образом дошло до pipeline."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.sources.upsert(_source("s2_disabled", chat_id=2000, enabled=False))
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        await pipeline.ingest(_message("s2_disabled", chat_id=2000, message_id=1))

        assert downstream.calls == []
        assert await ProcessedMessageRepository(conn).get_by_key(2000, 1) is None
        assert await SourceCursorRepository(conn).get("s2_disabled") == 0
    finally:
        await conn.close()


async def test_rollback_on_storage_failure_does_not_stop_the_stream(db_path) -> None:
    """Отказ самой транзакции (здесь — нарушение FK на source_id, которого нет в
    `sources`) откатывается целиком, курсор не двигается, а следующее (валидное)
    сообщение всё равно обрабатывается — поток не встал."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1", "ghost_source"}),
        )

        # "ghost_source" прошёл бы проверку enabled_source_ids, но не существует
        # в таблице sources — запись упадёт на FK внутри UnitOfWork.
        await pipeline.ingest(_message("ghost_source", chat_id=9999, message_id=1))

        assert downstream.calls == []
        assert await ProcessedMessageRepository(conn).get_by_key(9999, 1) is None
        assert await SourceCursorRepository(conn).get("ghost_source") == 0

        await pipeline.ingest(_message("s1", chat_id=1000, message_id=2))
        assert [m.message_id for m in downstream.calls] == [2]
    finally:
        await conn.close()


async def test_rollback_does_not_partially_persist(db_path) -> None:
    """Явная проверка атомарности: запись и сдвиг курсора — одна транзакция."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))

        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=DownstreamSpy(),
            enabled_source_ids=frozenset({"unknown_source"}),
        )
        await pipeline.ingest(_message("unknown_source", chat_id=1, message_id=1))

        row = await (
            await conn.execute("SELECT COUNT(*) FROM processed_messages WHERE chat_id = 1")
        ).fetchone()
        assert row is not None
        assert row[0] == 0
    finally:
        await conn.close()


# --- Восстанавливаемая обработка `received` (требования 2-4) -------------------


async def test_downstream_failure_keeps_message_retryable_not_lost(db_path) -> None:
    """Требование 2/3: ошибка downstream не теряет сообщение навсегда — строка
    возвращается в 'received' с attempts=1, доступна для будущего повтора."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy(fail_times={9: 999})  # всегда падает пока что
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        await pipeline.ingest(_message("s1", chat_id=1000, message_id=9))

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 9)
        assert stored is not None
        assert stored.status == "received"  # существующий восстанавливаемый статус
        assert stored.attempts == 1
        assert stored.error_code == "RuntimeError"
        assert await SourceCursorRepository(conn).get("s1") == 9  # курсор всё равно продвинут

        # Поток не остановлен: следующее сообщение обрабатывается нормально.
        await pipeline.ingest(_message("s1", chat_id=1000, message_id=10))
        assert [m.message_id for m in downstream.calls] == [10]
    finally:
        await conn.close()


async def test_downstream_error_code_recorded_without_message_text(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))

        async def _boom(message: SourceMessage) -> DownstreamOutcome:
            raise ValueError("СЕКРЕТНЫЙ ТЕКСТ, НЕ ДОЛЖЕН ПОПАСТЬ В error_code")

        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=_boom,
            enabled_source_ids=frozenset({"s1"}),
        )
        await pipeline.ingest(_message("s1", chat_id=1000, message_id=1))

        row = await conn.execute_fetchall(
            "SELECT error_code FROM processed_messages WHERE chat_id = 1000 AND message_id = 1"
        )
        assert list(row) == [("ValueError",)]  # класс исключения, не текст
    finally:
        await conn.close()


async def test_no_double_dispatch_for_concurrent_attempt_downstream(db_path) -> None:
    """Требование 4: две одновременные попытки над одной строкой (свежая доставка
    и retry, гипотетически совпавшие) — downstream вызывается ровно один раз."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None

        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        message = _message("s1", chat_id=1000, message_id=1)

        await asyncio.gather(
            pipeline.attempt_downstream(row_id, message),
            pipeline.attempt_downstream(row_id, message),
        )

        assert len(downstream.calls) == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
    finally:
        await conn.close()


async def test_claim_already_processing_is_noop(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        claimed_by_someone_else = await ProcessedMessageRepository(conn).claim_for_processing(
            row_id
        )
        await conn.commit()
        assert claimed_by_someone_else is True

        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        await pipeline.attempt_downstream(row_id, _message("s1", chat_id=1000, message_id=1))

        assert downstream.calls == []  # claim не получен — downstream не вызван
    finally:
        await conn.close()


async def test_attempt_downstream_does_not_reclaim_terminal_row(db_path) -> None:
    """Требование 4/8: строка, уже ушедшая в `ingestion_failed`, не запускает
    downstream повторно, даже если её снова передали в `attempt_downstream`
    (например, устаревшая retry-развёртка, гонка с параллельным сбросом)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy(fail_times={1: 999})
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
            max_downstream_attempts=1,
        )
        message = _message("s1", chat_id=1000, message_id=1)
        await pipeline.ingest(message)  # единственная попытка — сразу ingestion_failed
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None and stored.status == "ingestion_failed"

        await pipeline.attempt_downstream(stored.id, message)

        assert len(downstream.calls) == 0  # claim не получен — downstream не вызван снова
    finally:
        await conn.close()


# --- восстановление автора и после краха процесса (требования 1, 3) -----------


async def test_retry_received_messages_reconstructs_author(db_path) -> None:
    """Требование 1: сообщение, восстановленное для retry, несёт того же автора,
    что был у исходного сообщения — не пустой AuthorMetadata()."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy(fail_times={1: 1})
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        author = AuthorMetadata(telegram_user_id=555, username="ivan", display_name="Иван")
        await pipeline.ingest(_message("s1", chat_id=1000, message_id=1, author=author))
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None and stored.status == "received"

        attempted = await retry_received_messages(pipeline, conn, max_attempts=5)

        assert attempted == 1
        assert len(downstream.calls) == 1
        assert downstream.calls[0].author == author
    finally:
        await conn.close()


async def test_retry_received_messages_reconstructs_url_and_attachment(db_path) -> None:
    """Требования 1/2/4: полный round-trip через retry — сообщение с вложением
    и ссылкой доходит до downstream таким же, каким было отправлено на ingest,
    через ту же каноническую `to_source_message`, что использует ingest-путь."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy(fail_times={1: 1})
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        original = _message(
            "s1",
            chat_id=1000,
            message_id=1,
            url="https://t.me/c/1000/1",
            has_attachment=True,
        )
        await pipeline.ingest(original)
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None and stored.status == "received"

        attempted = await retry_received_messages(pipeline, conn, max_attempts=5)

        assert attempted == 1
        assert len(downstream.calls) == 1
        assert downstream.calls[0].url == "https://t.me/c/1000/1"
        assert downstream.calls[0].has_attachment is True
        assert downstream.calls[0] == original
    finally:
        await conn.close()


async def test_pipeline_recover_interrupted_returns_claimed_row_to_received(db_path) -> None:
    """Требование 3: эмуляция краха — claim получен, исход не разрешён (процесс
    «упал» между claim и завершением downstream). `recover_interrupted` при
    следующем старте возвращает строку в `received`, не оставляя её вечно
    «в работе» без хозяина."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_processing(row_id)
        assert claimed is True  # downstream «упал бы» здесь — процесс считаем упавшим

        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=DownstreamSpy(),
            enabled_source_ids=frozenset({"s1"}),
        )
        recovered = await pipeline.recover_interrupted()

        assert recovered == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "received"
        assert stored.attempts == 1
        assert stored.error_code == "ProcessInterrupted"
    finally:
        await conn.close()


async def test_run_ingestion_recovers_interrupted_row_before_live_and_catchup(db_path) -> None:
    """Требование 3, интеграционно: строка `processing`, оставшаяся от
    «предыдущего процесса», восстанавливается `run_ingestion` при старте — до
    live-слушателя и catch-up — и затем дожимается периодической retry-развёрткой."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)  # «зависший» claim от краха

        client = FakeSourceClient()
        client.set_catchup_results("s1", [])
        downstream = DownstreamSpy()
        sleep = FakeSleep()

        handle = await run_ingestion(
            client=client,
            conn=conn,
            sources=[_source("s1", chat_id=1000)],
            downstream=downstream,
            catchup_interval_seconds=60,
            sleep=sleep,
        )
        await _wait_until(lambda: downstream.calls != [], description="recovered row retried")

        assert [m.message_id for m in downstream.calls] == [1]
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"

        await handle.shutdown()
    finally:
        await conn.close()


# --- retry_received_messages: восстановление после отказов/рестарта -----------


async def test_retry_received_messages_retries_and_succeeds(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy(fail_times={1: 999})
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        await pipeline.ingest(_message("s1", chat_id=1000, message_id=1))
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None and stored.status == "received" and stored.attempts == 1

        # Теперь downstream больше не падает — имитируем «проблема прошла».
        downstream._remaining_failures[1] = 0
        attempted = await retry_received_messages(pipeline, conn, max_attempts=5)

        assert attempted == 1
        assert len(downstream.calls) == 1
        stored_after = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored_after is not None
        assert stored_after.status == "pending_analysis"
    finally:
        await conn.close()


async def test_retry_received_messages_bounded_by_max_attempts(db_path) -> None:
    """Ограниченный повтор: строка, исчерпавшая попытки, уходит в терминальный
    `ingestion_failed` и больше не выбирается — не остаётся `received`
    (требование 5) под видом «ещё доступной»."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        downstream = DownstreamSpy(fail_times={1: 999})
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
            max_downstream_attempts=2,
        )
        await pipeline.ingest(_message("s1", chat_id=1000, message_id=1))  # attempts -> 1

        attempted_1 = await retry_received_messages(pipeline, conn, max_attempts=2)
        assert attempted_1 == 1  # attempts было 1 < 2 — попытка была
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.attempts == 2
        assert stored.status == "ingestion_failed"  # попытки исчерпаны — терминально, не received

        attempted_2 = await retry_received_messages(pipeline, conn, max_attempts=2)
        assert attempted_2 == 0  # status != 'received' — больше не подбирается
        assert len(downstream.calls) == 0  # ни разу не «прошёл» (всегда падает)
    finally:
        await conn.close()


async def test_retry_received_messages_skips_retention_cleared_rows(db_path) -> None:
    """Если retention уже стёр original_text (G-06), восстановить сообщение для
    повтора нечем — строка тихо пропускается, а не роняет весь проход."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        await conn.execute(
            "UPDATE processed_messages SET original_text = NULL WHERE id = ?", (row_id,)
        )
        await conn.commit()

        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )
        attempted = await retry_received_messages(pipeline, conn, max_attempts=5)

        assert attempted == 0
        assert downstream.calls == []
    finally:
        await conn.close()


# --- run_catchup: восстановление курсора, порядок, устойчивость к отказам ----


async def test_catchup_resumes_from_persisted_cursor_after_restart(db_path) -> None:
    """«Перезапуск с cursor»: catch-up использует УЖЕ сохранённый курсор, а не 0."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 100)

        client = FakeSourceClient()
        client.set_catchup_results("s1", [_message("s1", chat_id=1000, message_id=101)])
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        await run_catchup(client, conn, pipeline, [_source("s1", chat_id=1000)])

        assert client.fetch_calls == [("s1", 100)]
        assert await SourceCursorRepository(conn).get("s1") == 101
        assert [m.message_id for m in downstream.calls] == [101]
    finally:
        await conn.close()


async def test_catchup_seeds_cursor_to_latest_for_unseen_source_without_fetching_history(
    db_path,
) -> None:
    """Совершенно новый источник (курсор ещё не заведён) не тянет всю историю
    чата — курсор сразу продвигается до текущего последнего сообщения,
    `fetch_since` в этом проходе не вызывается вовсе (см. риск,
    задокументированный в DEPLOYMENT_RUNBOOK.md, Stage 8)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        client = FakeSourceClient()
        client.set_latest_message_id("s1", 500)
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=DownstreamSpy(),
            enabled_source_ids=frozenset({"s1"}),
        )

        await run_catchup(client, conn, pipeline, [_source("s1")])

        assert client.fetch_calls == []
        assert client.latest_message_id_calls == ["s1"]
        assert await SourceCursorRepository(conn).get("s1") == 500
    finally:
        await conn.close()


async def test_catchup_unseen_source_with_empty_chat_does_not_advance_cursor(db_path) -> None:
    """`latest_message_id` вернул `None` (пустой чат) — курсор остаётся 0,
    следующий проход попробует снова, `fetch_since` не вызывается."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
        client = FakeSourceClient()  # latest_message_id по умолчанию — None

        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=DownstreamSpy(),
            enabled_source_ids=frozenset({"s1"}),
        )

        await run_catchup(client, conn, pipeline, [_source("s1")])

        assert client.fetch_calls == []
        assert await SourceCursorRepository(conn).get("s1") == 0
    finally:
        await conn.close()


async def test_catchup_seeding_failure_for_one_source_does_not_block_others(db_path) -> None:
    """Отказ `latest_message_id` для одного нового источника (например, сетевая
    ошибка) не прерывает catch-up остальных — тот же принцип, что и для отказа
    `fetch_since` (`test_catchup_one_source_failure_does_not_block_others`)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.sources.upsert(_source("s2", chat_id=2000))

        class FailingSeedClient(FakeSourceClient):
            async def latest_message_id(self, source: SourceConfig) -> int | None:
                if source.id == "s1":
                    raise ConnectionError("simulated network failure")
                return await super().latest_message_id(source)

        client = FailingSeedClient()
        client.set_latest_message_id("s2", 10)
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=DownstreamSpy(),
            enabled_source_ids=frozenset({"s1", "s2"}),
        )

        await run_catchup(client, conn, pipeline, [_source("s1"), _source("s2", chat_id=2000)])

        assert await SourceCursorRepository(conn).get("s1") == 0
        assert await SourceCursorRepository(conn).get("s2") == 10
    finally:
        await conn.close()


async def test_catchup_skips_disabled_sources(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
            await uow.sources.upsert(_source("s2_disabled", chat_id=2000, enabled=False))
        client = FakeSourceClient()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=DownstreamSpy(),
            enabled_source_ids=frozenset({"s1"}),
        )

        disabled = _source("s2_disabled", chat_id=2000, enabled=False)
        await run_catchup(client, conn, pipeline, [_source("s1"), disabled])

        assert client.fetch_calls == [("s1", 1)]
    finally:
        await conn.close()


async def test_catchup_processes_messages_in_order_within_source(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results(
            "s1",
            [
                _message("s1", chat_id=1000, message_id=1),
                _message("s1", chat_id=1000, message_id=2),
                _message("s1", chat_id=1000, message_id=3),
            ],
        )
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        await run_catchup(client, conn, pipeline, [_source("s1")])

        assert [m.message_id for m in downstream.calls] == [1, 2, 3]
    finally:
        await conn.close()


async def test_catchup_one_source_failure_does_not_block_others(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
            await uow.sources.upsert(_source("s2", chat_id=2000))
            await uow.cursors.advance("s2", 1)

        class FailingFetchClient(FakeSourceClient):
            async def fetch_since(self, source, last_message_id):
                if source.id == "s1":
                    raise ConnectionError("simulated network failure")
                return await super().fetch_since(source, last_message_id)

        client = FailingFetchClient()
        client.set_catchup_results("s2", [_message("s2", chat_id=2000, message_id=1)])
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1", "s2"}),
        )

        await run_catchup(client, conn, pipeline, [_source("s1"), _source("s2", chat_id=2000)])

        assert [m.message_id for m in downstream.calls] == [1]
    finally:
        await conn.close()


# --- overlap live + catch-up ----------------------------------------------------


async def test_overlap_live_and_catchup_deduplicated(db_path) -> None:
    """Одно и то же сообщение приходит и через live, и через catch-up — сохраняется
    и обрабатывается ровно один раз, кто бы ни оказался первым."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results("s1", [_message("s1", chat_id=1000, message_id=5)])
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        live_task = asyncio.create_task(consume_live(client, pipeline))
        await _wait_until_subscribed(client)
        client.push_live(_message("s1", chat_id=1000, message_id=5))

        await run_catchup(client, conn, pipeline, [_source("s1", chat_id=1000)])
        await _wait_until(lambda: len(downstream.calls) >= 1, description="downstream call")

        live_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await live_task

        assert len(downstream.calls) == 1
        assert await SourceCursorRepository(conn).get("s1") == 5
        row = await (
            await conn.execute(
                "SELECT COUNT(*) FROM processed_messages WHERE chat_id = 1000 AND message_id = 5"
            )
        ).fetchone()
        assert row is not None
        assert row[0] == 1
    finally:
        await conn.close()


async def test_message_arrives_during_catchup_is_captured(db_path) -> None:
    """Сообщение приходит через live ПОКА идёт catch-up (не до и не после) —
    ничего не теряется, дубля тоже нет."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results("s1", [_message("s1", chat_id=1000, message_id=1)])
        downstream = DownstreamSpy()
        pipeline = IngestionPipeline(
            coordinator=WriteCoordinator(conn),
            downstream=downstream,
            enabled_source_ids=frozenset({"s1"}),
        )

        live_task = asyncio.create_task(consume_live(client, pipeline))
        await _wait_until_subscribed(client)

        async def _deliver_live_mid_fetch() -> None:
            client.push_live(_message("s1", chat_id=1000, message_id=2))
            await _wait_until(
                lambda: any("live:s1:2" in event for event in client.events),
                description="live event 2 dequeued",
            )

        client.on_fetch("s1", _deliver_live_mid_fetch)

        await run_catchup(client, conn, pipeline, [_source("s1", chat_id=1000)])
        await _wait_until(lambda: len(downstream.calls) >= 2, description="both messages processed")

        live_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await live_task

        assert sorted(m.message_id for m in downstream.calls) == [1, 2]
        assert await SourceCursorRepository(conn).get("s1") == 2
    finally:
        await conn.close()


# --- run_ingestion: порядок запуска, readiness, периодика, shutdown -----------


async def test_run_ingestion_waits_for_confirmed_subscription_before_catchup(db_path) -> None:
    """Требование 1: catch-up не начинается, пока listener не подтвердил подписку
    явным сигналом — не по количеству тактов event loop."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results("s1", [])
        gate = asyncio.Event()
        client.delay_subscription_until(gate)
        downstream = DownstreamSpy()

        run_task = asyncio.create_task(
            run_ingestion(
                client=client,
                conn=conn,
                sources=[_source("s1", chat_id=1000)],
                downstream=downstream,
                catchup_interval_seconds=1000,
            )
        )
        # Даём run_ingestion несколько тактов покрутиться: catch-up не должен
        # начаться, пока gate не открыт.
        for _ in range(50):
            await asyncio.sleep(0)
        assert client.fetch_calls == []
        assert "subscribed" not in client.events

        gate.set()
        handle = await run_task
        await _wait_until(lambda: client.fetch_calls != [], description="catch-up started")

        assert client.events.index("subscribed") < client.events.index("fetch_since:s1:1")

        await handle.shutdown()
    finally:
        await conn.close()


async def test_run_ingestion_raises_when_listener_never_confirms(db_path) -> None:
    conn = await connect(db_path)
    try:
        client = NeverReadyFakeClient()
        with pytest.raises(ListenerNotReadyError):
            await run_ingestion(
                client=client,
                conn=conn,
                sources=[_source("s1", chat_id=1000)],
                downstream=DownstreamSpy(),
                catchup_interval_seconds=1000,
                ready_timeout_seconds=0.05,  # маленький реальный таймаут — сам механизм таймаута
            )
    finally:
        await conn.close()


async def test_run_ingestion_only_processes_enabled_sources(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results("s1", [_message("s1", chat_id=1000, message_id=1)])
        downstream = DownstreamSpy()

        disabled = _source("s2_disabled", chat_id=2000, enabled=False)
        handle = await run_ingestion(
            client=client,
            conn=conn,
            sources=[_source("s1", chat_id=1000), disabled],
            downstream=downstream,
            catchup_interval_seconds=1000,
        )
        await _wait_until(lambda: downstream.calls != [], description="s1 message processed")

        fetched_ids = {source_id for source_id, _ in client.fetch_calls}
        assert fetched_ids == {"s1"}
        rows = list(await conn.execute_fetchall("SELECT id FROM sources WHERE id = 's2_disabled'"))
        assert rows == []
        assert [m.message_id for m in downstream.calls] == [1]

        await handle.shutdown()
    finally:
        await conn.close()


async def test_run_ingestion_resumes_from_cursor_on_restart(db_path) -> None:
    """Симулирует перезапуск процесса: курсор из прошлого запуска сохранён в базе,
    новый вызов `run_ingestion` продолжает от него, а не с нуля."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 42)

        client = FakeSourceClient()
        client.set_catchup_results("s1", [_message("s1", chat_id=1000, message_id=43)])
        downstream = DownstreamSpy()

        handle = await run_ingestion(
            client=client,
            conn=conn,
            sources=[_source("s1", chat_id=1000)],
            downstream=downstream,
            catchup_interval_seconds=1000,
        )
        # downstream.calls заполняется ПОСЛЕ записи и сдвига курсора (порядок
        # внутри ingest()) — надёжный сигнал, что обработка message_id=43
        # полностью завершилась, в отличие от одного лишь client.fetch_calls.
        await _wait_until(lambda: downstream.calls != [], description="message 43 processed")

        assert client.fetch_calls == [("s1", 42)]
        assert await SourceCursorRepository(conn).get("s1") == 43

        await handle.shutdown()
    finally:
        await conn.close()


async def test_run_ingestion_periodic_catchup_ticks_without_real_waiting(db_path) -> None:
    """Требование 5: периодический catch-up — несколько проходов без реального
    ожидания (`FakeSleep` не спит по-настоящему, только считает вызовы)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results("s1", [])
        sleep = FakeSleep()

        handle = await run_ingestion(
            client=client,
            conn=conn,
            sources=[_source("s1", chat_id=1000)],
            downstream=DownstreamSpy(),
            catchup_interval_seconds=180,
            sleep=sleep,
        )
        await _wait_until(lambda: sleep.calls != [], description="first tick completed")
        assert sleep.calls == [180]
        first_pass_calls = len(client.fetch_calls)
        assert first_pass_calls == 1

        sleep.advance()  # ровно один тик — второй sleep() блокируется на новом Event
        await _wait_until(
            lambda: len(client.fetch_calls) > first_pass_calls, description="second catch-up pass"
        )
        await _wait_until(lambda: len(sleep.calls) >= 2, description="second tick completed")

        await handle.shutdown()
        assert handle.live_task.done()
        assert handle.maintenance_task.done()
        assert client.stopped is True
    finally:
        await conn.close()


async def test_run_ingestion_periodic_sweep_retries_failed_downstream(db_path) -> None:
    """Периодическое обслуживание включает retry-развёртку: сообщение, у которого
    downstream дважды падал, успешно дожимается на следующем тике.

    Каждый тик выполняет и `run_catchup`, и `retry_received_messages` — сообщение
    с одним программированным сбоем дожималось бы уже в первом тике (catch-up
    попытка падает, retry-развёртка в том же тике сразу подбирает и добивает
    успехом), поэтому здесь два сбоя: и catch-up, и retry первого тика падают,
    третья попытка (retry второго тика) — успешна.
    """
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = FakeSourceClient()
        client.set_catchup_results("s1", [_message("s1", chat_id=1000, message_id=1)])
        downstream = DownstreamSpy(fail_times={1: 2})
        sleep = FakeSleep()

        handle = await run_ingestion(
            client=client,
            conn=conn,
            sources=[_source("s1", chat_id=1000)],
            downstream=downstream,
            catchup_interval_seconds=60,
            sleep=sleep,
        )
        await _wait_until(lambda: sleep.calls != [], description="first tick completed")
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "received"
        assert stored.attempts == 2  # catch-up попытка + retry-развёртка того же тика

        sleep.advance()  # ровно один тик

        async def _succeeded() -> bool:
            row = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
            return row is not None and row.status == "pending_analysis"

        for _ in range(2000):
            if await _succeeded():
                break
            await asyncio.sleep(0.001)
        else:
            raise AssertionError("retry-развёртка не дожала сообщение вторым тиком")

        await handle.shutdown()
    finally:
        await conn.close()


async def test_run_ingestion_shutdown_stops_both_tasks_cleanly(db_path) -> None:
    conn = await connect(db_path)
    try:
        client = FakeSourceClient()
        client.set_catchup_results("s1", [])
        sleep = FakeSleep()

        handle = await run_ingestion(
            client=client,
            conn=conn,
            sources=[_source("s1", chat_id=1000)],
            downstream=DownstreamSpy(),
            catchup_interval_seconds=1000,
            sleep=sleep,
        )
        await handle.shutdown()

        assert handle.live_task.done()
        assert handle.maintenance_task.done()
        assert handle.live_task.cancelled()
        assert handle.maintenance_task.cancelled()
        assert client.stopped is True
    finally:
        await conn.close()
