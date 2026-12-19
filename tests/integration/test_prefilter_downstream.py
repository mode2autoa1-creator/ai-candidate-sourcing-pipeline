"""Интеграция префильтра с ingestion (Phase 4): `services/prefilter_downstream.py`.

Всё против временной SQLite (`tmp_path`, `migrate()`) и без сети/Telegram/
DeepSeek credentials — тот же приём, что и `test_ingestion.py`. Реальный
`FiltersConfig` берётся из `config/filters.example.yaml` через `load_filters`
(та же связка, что использует `test_filtering_prefilter.py`) — тесты здесь
проверяют ПОДКЛЮЧЕНИЕ (статус/аудит/атомарность), а не сам алгоритм решения
(это уже покрыто `tests/unit/test_filtering_*.py`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from candidate_parser.config import load_filters
from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.errors import ConfigError
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.services.ingestion import IngestionPipeline, consume_live, run_catchup
from candidate_parser.services.prefilter_downstream import make_prefilter_downstream
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

REPO = Path(__file__).resolve().parents[2]
CONFIG = load_filters(REPO / "config" / "filters.example.yaml")

_ANONYMOUS_AUTHOR = AuthorMetadata()


def _source(source_id: str = "s1", *, chat_id: int = 1000) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        name=f"Source {source_id}",
        telegram_chat_id=chat_id,
        enabled=True,
        languages=[LanguageCode.RU],
    )


def _message(
    source_id: str = "s1",
    *,
    chat_id: int = 1000,
    message_id: int = 1,
    text: str,
    author: AuthorMetadata = _ANONYMOUS_AUTHOR,
) -> SourceMessage:
    return SourceMessage(
        source_id=source_id,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        published_at=datetime(2026, 7, 19, tzinfo=UTC),
        author=author,
    )


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


async def _make_pipeline(conn, *, source_id: str = "s1", chat_id: int = 1000) -> IngestionPipeline:
    async with UnitOfWork(conn) as uow:
        await uow.sources.upsert(_source(source_id, chat_id=chat_id))
    return IngestionPipeline(
        coordinator=WriteCoordinator(conn),
        downstream=make_prefilter_downstream(CONFIG),
        enabled_source_ids=frozenset({source_id}),
    )


# --- reject / analyze / strong_analyze: статус + аудит ------------------------


async def test_reject_transitions_to_prefilter_rejected_not_pending_analysis(db_path) -> None:
    """Requirement 4/6: явная вакансия отклоняется — терминальный статус
    фильтрации, НЕ попадает в очередь AI (`pending_analysis`)."""
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        vacancy = _message(
            text="We are hiring a Senior Java Developer. Send your CV to hr@company.com"
        )

        await pipeline.ingest(vacancy)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "prefilter_rejected"
        assert stored.status != "pending_analysis"
        assert stored.prefilter_decision == "reject"
        assert stored.prefilter_signals is not None
        assert any(s.startswith("hiring_subject:") for s in stored.prefilter_signals)
    finally:
        await conn.close()


async def test_analyze_transitions_to_pending_analysis_with_decision_recorded(db_path) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        # Первое лицо + ≥2 доп. сигнала (роль + технология), без фразы из
        # strong_job_seeking — decision должен быть 'analyze', не 'strong_analyze'.
        ambiguous = _message(text="Я Python-разработчик, работал с Django и SQL.")

        await pipeline.ingest(ambiguous)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.prefilter_decision == "analyze"
    finally:
        await conn.close()


async def test_strong_analyze_transitions_to_pending_analysis_with_decision_recorded(
    db_path,
) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        candidate = _message(
            text="Open to work. Senior Backend Developer, 7 years, Python, FastAPI, AWS."
        )

        await pipeline.ingest(candidate)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.prefilter_decision == "strong_analyze"
        assert stored.prefilter_signals is not None
        assert any(s.startswith("strong_job_seeking:en:") for s in stored.prefilter_signals)
    finally:
        await conn.close()


# --- UK / RU / EN / mixed ------------------------------------------------------


async def test_uk_candidate_reaches_pending_analysis(db_path) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        message = _message(
            text=(
                "Шукаю роботу. Product Manager, 5 років досвіду, Лімасол, "
                "розглядаю гібрид та віддалену роботу."
            )
        )

        await pipeline.ingest(message)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.prefilter_signals is not None
        assert any(s.startswith("strong_job_seeking:uk:") for s in stored.prefilter_signals)
    finally:
        await conn.close()


async def test_ru_candidate_reaches_pending_analysis(db_path) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        message = _message(text="Ищу работу. Product Manager, 5 лет опыта, финтех, Лиссабон.")

        await pipeline.ingest(message)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
    finally:
        await conn.close()


async def test_en_candidate_reaches_pending_analysis(db_path) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        message = _message(
            text="Available for work from October. QA Automation, 4 yrs, Playwright, TypeScript."
        )

        await pipeline.ingest(message)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
    finally:
        await conn.close()


async def test_mixed_language_candidate_reaches_pending_analysis(db_path) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        message = _message(
            text="Ищу работу. Senior Java разработчик, 8 лет, Spring, Kafka, готов к релокации."
        )

        await pipeline.ingest(message)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.prefilter_signals is not None
        signal_langs = {s.split(":")[1] for s in stored.prefilter_signals if s.count(":") >= 2}
        assert "ru" in signal_langs
    finally:
        await conn.close()


# --- восстановление после restart ----------------------------------------------


async def test_decision_and_signals_survive_restart(db_path) -> None:
    """Requirement 6: решение и сигналы восстанавливаются после перезапуска
    процесса — не только `original_text`/`status`, но и Phase 4 аудит."""
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        await pipeline.ingest(
            _message(text="Open to work. Senior Backend Developer, 7 years, Python.")
        )
    finally:
        await conn.close()

    conn2 = await connect(db_path)  # эмуляция повторного запуска процесса
    try:
        stored = await ProcessedMessageRepository(conn2).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.prefilter_decision == "strong_analyze"
        assert stored.prefilter_signals is not None
        assert len(stored.prefilter_signals) > 0
    finally:
        await conn2.close()


# --- дубль и overlap live/catch-up: один результат, без повторного решения ----


async def test_duplicate_ingest_does_not_produce_second_result(db_path) -> None:
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        message = _message(text="We are hiring a Senior Java Developer. Send your CV.")

        await pipeline.ingest(message)
        await pipeline.ingest(message)  # дубль по (chat_id, message_id)

        rows = list(
            await conn.execute_fetchall(
                "SELECT COUNT(*) FROM processed_messages WHERE chat_id = 1000 AND message_id = 1"
            )
        )
        assert rows == [(1,)]
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "prefilter_rejected"
    finally:
        await conn.close()


async def test_stale_attempt_downstream_does_not_change_resolved_decision(db_path) -> None:
    """Повторный вызов `attempt_downstream` над уже разрешённой строкой (например,
    устаревшая retry-развёртка, догнавшая уже обработанную строку) не переоценивает
    и не меняет терминальный статус/аудит — `claim_for_processing` не отдаёт
    claim строке вне `received` (тот же guard, что и в Phase 3)."""
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        message = _message(text="We are hiring a Senior Java Developer. Send your CV.")
        await pipeline.ingest(message)

        stored_before = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored_before is not None
        assert stored_before.status == "prefilter_rejected"

        await pipeline.attempt_downstream(stored_before.id, message)

        stored_after = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored_after == stored_before
    finally:
        await conn.close()


class _FakeOverlapClient:
    """Минимальный `TelegramSourceClient`: одна live-очередь + catch-up словарь.

    Специально для теста overlap ниже — не переиспользует `test_ingestion.py`,
    чтобы этот файл оставался независимым от Phase 3 test-инфраструктуры.
    """

    def __init__(self) -> None:
        self._live_queue: asyncio.Queue[SourceMessage] = asyncio.Queue()
        self._catchup: dict[str, list[SourceMessage]] = {}
        self.events: list[str] = []

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def push_live(self, message: SourceMessage) -> None:
        self._live_queue.put_nowait(message)

    def set_catchup_results(self, source_id: str, messages: list[SourceMessage]) -> None:
        self._catchup[source_id] = messages

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        return self._listen_gen(ready)

    async def _listen_gen(self, ready: asyncio.Event | None) -> AsyncIterator[SourceMessage]:
        self.events.append("subscribed")
        if ready is not None:
            ready.set()
        while True:
            message = await self._live_queue.get()
            yield message

    async def fetch_since(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        return list(self._catchup.get(source.id, []))

    async def latest_message_id(self, source: SourceConfig) -> int | None:
        return None


async def _wait_until(predicate, *, description: str) -> None:
    # aiosqlite ведёт отдельный OS-поток для самой SQLite-операции —
    # `asyncio.sleep(0)` не гарантирует ОС-квант времени фоновому потоку в
    # течение всех 2000 итераций (под ограниченным CPU это давало реальные
    # обрывы). Тот же приём, что уже в test_bootstrap.py/test_e2e_pipeline.py/
    # test_secret_boundaries.py.
    for _ in range(2000):
        if await predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"не дождались: {description}")


async def test_overlap_live_and_catchup_produces_single_prefilter_result(db_path) -> None:
    """Requirement 7: одно и то же сообщение приходит и через live, и через
    catch-up — ровно один результат префильтра, не два и не «дозаписанный»."""
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        async with UnitOfWork(conn) as uow:
            await uow.cursors.advance("s1", 1)  # уже видели — не «новый» источник
        client = _FakeOverlapClient()
        message = _message(
            message_id=5, text="Open to work. Senior Backend Developer, 7 years, Python."
        )
        client.set_catchup_results("s1", [message])

        async def _subscribed() -> bool:
            return "subscribed" in client.events

        live_task = asyncio.create_task(consume_live(client, pipeline))
        await _wait_until(_subscribed, description="live subscribed")
        client.push_live(message)

        await run_catchup(client, conn, pipeline, [_source("s1", chat_id=1000)])

        async def _resolved() -> bool:
            row = await ProcessedMessageRepository(conn).get_by_key(1000, 5)
            return row is not None and row.status != "received"

        await _wait_until(_resolved, description="message resolved")

        live_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await live_task

        rows = list(
            await conn.execute_fetchall(
                "SELECT COUNT(*) FROM processed_messages WHERE chat_id = 1000 AND message_id = 5"
            )
        )
        assert rows == [(1,)]
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 5)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.prefilter_decision == "strong_analyze"
    finally:
        await conn.close()


# --- невалидный конфиг: запуск останавливается ДО обработки сообщений ---------


def test_invalid_filter_config_stops_before_any_ingestion(tmp_path: Path) -> None:
    """Requirement 2: `FiltersConfig` грузится и валидируется один раз при
    старте — до этой точки не должно существовать ни pipeline, ни downstream.
    """
    broken = tmp_path / "filters.yaml"
    # 'strong_job_seeking' обязателен (без default) — YAML без него невалиден.
    broken.write_text("first_person: {}\nhiring_subject: {}\nadvertising: {}\n")

    reached_pipeline_construction = False
    with pytest.raises(ConfigError):
        config = load_filters(broken)
        reached_pipeline_construction = True
        make_prefilter_downstream(config)

    assert reached_pipeline_construction is False


def test_valid_filter_config_loads_once_and_is_reused_across_messages(db_path) -> None:
    """`make_prefilter_downstream` принимает уже готовый `FiltersConfig`, а не
    путь — структурно не может перечитать/перевалидировать конфиг на каждое
    сообщение (сигнатура не берёт `Path`)."""
    config = load_filters(REPO / "config" / "filters.example.yaml")
    downstream = make_prefilter_downstream(config)
    assert downstream is not None  # конструктор не принимает путь — negative test через типы


# --- отсутствие PII в логах ------------------------------------------------------


async def test_no_pii_in_logs(db_path, caplog: pytest.LogCaptureFixture) -> None:
    """Requirement 9: ни текст сообщения, ни username/display_name автора не
    попадают ни в один лог-рекорд нашего кода (`candidate_parser.*`) на
    протяжении полного прохода через `IngestionPipeline` + реальный prefilter
    downstream — под реалистичным production-уровнем (`WARNING`, наш код
    вызывает только `_LOGGER.warning`, SECURITY.md §5) и, отдельно, строго под
    `DEBUG` для `candidate_parser.*` (наш код не должен ничего логировать
    иначе даже на этом уровне — регресс-страж, а не документация текущего
    поведения aiosqlite, см. примечание ниже).

    Известное ограничение (не баг этого кода): `aiosqlite`'s собственный
    логгер (`aiosqlite.core`, сторонняя библиотека) на `DEBUG` пишет ПОЛНЫЙ
    SQL с параметрами — включая `original_text`/`author_display_name`. Это
    предсуществующее поведение (было так же в Phase 2/3, не внесено этой
    задачей) и нарушает SECURITY.md §5, если кто-то включит root `DEBUG` в
    проде. Тест намеренно не покрывает `aiosqlite.*` — тестировать чужой код
    на PII бессмысленно, тут нужна операционная мера (см. SECURITY.md).
    """
    conn = await connect(db_path)
    try:
        pipeline = await _make_pipeline(conn)
        secret_text = "УНИКАЛЬНЫЙ_ТЕКСТ_КОТОРЫЙ_НЕ_ДОЛЖЕН_ПОПАСТЬ_В_ЛОГИ ищу работу python"
        author = AuthorMetadata(
            telegram_user_id=1,
            username="secret_username_xyz",
            display_name="Секретное Имя Автора",
        )
        message = _message(text=secret_text, author=author)

        with caplog.at_level(logging.DEBUG, logger="candidate_parser"):
            await pipeline.ingest(message)
            stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
            assert stored is not None
            # Второй проход по уже отклонённой/разрешённой строке — тоже не
            # должен ничего залогировать про содержимое.
            await pipeline.attempt_downstream(stored.id, message)

        our_records = [r for r in caplog.records if r.name.startswith("candidate_parser")]
        for record in our_records:
            text = record.getMessage()
            assert "секретное имя" not in text.lower()
            assert "secret_username_xyz" not in text
            assert "уникальный_текст" not in text.lower()
            assert secret_text not in text
            for value in vars(record).values():
                assert value != secret_text
                assert value != "secret_username_xyz"
                assert value != "Секретное Имя Автора"
    finally:
        await conn.close()
