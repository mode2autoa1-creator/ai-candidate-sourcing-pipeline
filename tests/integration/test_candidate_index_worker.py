"""`CandidateIndexPipeline`/`run_candidate_index_once` — offline Candidate
Index-воркер (интеграция Candidate Index в post-analysis pipeline).

Всё против реальной временной SQLite (`tmp_path`, `migrate()`), без Telegram/
n8n/DeepSeek — этот слой их не знает. Строки в `analysis_completed` заводятся
тем же путём, что и в проде: `record` → `claim_for_processing` →
`mark_processing_succeeded(pending_analysis)` → `claim_for_analysis` →
`mark_analysis_succeeded` — не прямым SQL, чтобы тесты оставались верны
реальному потоку данных Phase 3-5.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.logging_config import configure_logging
from candidate_parser.services.candidate_index import CandidateIndexService
from candidate_parser.services.candidate_index_worker import (
    CANDIDATE_INDEX_CONFIDENCE_THRESHOLD,
    PROCESS_INTERRUPTED_ERROR_CODE,
    CandidateIndexPipeline,
    run_candidate_index_once,
    run_candidate_index_worker,
)
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    CandidateRepository,
    ProcessedMessageRepository,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

SOURCE_ID = "s1"
CHAT_ID = 1000

SENTINEL_USERNAME = "sentinel_worker_username_do_not_leak"


def _response(
    *,
    message_class: str = "candidate",
    candidate_confidence: float = 0.9,
) -> dict:
    return {
        "message_class": message_class,
        "candidate_confidence": candidate_confidence,
        "language": "en",
        "candidate": None,
        "evidence": [],
        "vacancy_assessments": [],
    }


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


def _source(source_id: str = SOURCE_ID, *, chat_id: int = CHAT_ID) -> SourceConfig:
    from candidate_parser.domain.enums import LanguageCode

    return SourceConfig(
        id=source_id, name=f"Source {source_id}", telegram_chat_id=chat_id,
        enabled=True, languages=[LanguageCode.EN],
    )


def _message(
    *,
    message_id: int = 1,
    telegram_user_id: int | None = 1,
    username: str | None = None,
) -> SourceMessage:
    return SourceMessage(
        source_id=SOURCE_ID,
        chat_id=CHAT_ID,
        message_id=message_id,
        text="Open to work, Python developer",
        published_at=datetime(2026, 7, 20, tzinfo=UTC),
        author=AuthorMetadata(telegram_user_id=telegram_user_id, username=username),
    )


async def _seed_analysis_completed(
    conn,
    message: SourceMessage,
    *,
    response: dict | None = None,
) -> int:
    """Заводит строку в `analysis_completed` тем же путём, что и прод
    (Phase 3-5): record → processing → pending_analysis → analyzing →
    analysis_completed."""
    async with UnitOfWork(conn) as uow:
        await uow.sources.upsert(_source(message.source_id, chat_id=message.chat_id))
    async with UnitOfWork(conn) as uow:
        row_id = await uow.messages.record(message)
        assert row_id is not None
        await uow.messages.claim_for_processing(row_id)
        await uow.messages.mark_processing_succeeded(row_id, status="pending_analysis")
    async with UnitOfWork(conn) as uow:
        claimed = await uow.messages.claim_for_analysis(row_id)
        assert claimed is True
        await uow.messages.mark_analysis_succeeded(
            row_id, analysis_result_json=json.dumps(response or _response())
        )
    return row_id


def _pipeline(conn) -> CandidateIndexPipeline:
    coordinator = WriteCoordinator(conn)
    return CandidateIndexPipeline(
        coordinator=coordinator, candidate_index=CandidateIndexService(coordinator)
    )


# --- порог (PROJECT_LOGIC §9.3) ----------------------------------------------


async def test_below_confidence_threshold_is_marked_examined_without_creating_candidate(
    db_path,
) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_analysis_completed(
            conn, message, response=_response(candidate_confidence=0.1)
        )
        pipeline = _pipeline(conn)

        attempted = await run_candidate_index_once(pipeline, conn)

        assert attempted == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "analysis_completed"  # не терминальный, не тронут
        assert stored.candidate_id is None  # профиль не создан
        assert stored.candidate_indexed_at is not None  # но рассмотрена — не пересканируется
        count = await _count(conn, "candidates")
        assert count == 0
    finally:
        await conn.close()


async def test_non_candidate_message_class_is_marked_examined_without_creating_candidate(
    db_path,
) -> None:
    """Requirement (зафиксировано в PROJECT_STATE.md ДО этой сессии): порог —
    не только `candidate_confidence >= 0.60`, но и `message_class ==
    "candidate"` — высокая уверенность модели в том, что это, например,
    вакансия, не должна создать профиль кандидата."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_analysis_completed(
            conn, message, response=_response(message_class="vacancy", candidate_confidence=0.95)
        )
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.candidate_id is None
        assert stored.candidate_indexed_at is not None
        assert await _count(conn, "candidates") == 0
    finally:
        await conn.close()


async def test_confidence_exactly_at_threshold_is_indexed(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        await _seed_analysis_completed(
            conn,
            message,
            response=_response(candidate_confidence=CANDIDATE_INDEX_CONFIDENCE_THRESHOLD),
        )
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.candidate_id is not None
    finally:
        await conn.close()


# --- успех: существующий канонический success-статус ------------------------


async def test_meets_threshold_creates_candidate_and_stays_on_canonical_status(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42, username=SENTINEL_USERNAME)
        row_id = await _seed_analysis_completed(conn, message)
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        # Архитектурное решение седьмого прохода: успех уводит строку на
        # НОВЫЙ терминальный статус `candidate_indexed` (migrations/011_...),
        # а не оставляет её на `analysis_completed` — иначе Report Worker не
        # мог бы отличить «проиндексирована» от «ещё анализируется».
        assert stored.status == "candidate_indexed"
        assert stored.candidate_id is not None
        assert stored.candidate_indexed_at is not None

        candidate = await CandidateRepository(conn).get(stored.candidate_id)
        assert candidate is not None
        assert candidate.telegram_user_id == 42
    finally:
        await conn.close()


async def test_row_already_indexed_is_not_reprocessed(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        row_id = await _seed_analysis_completed(conn, message)
        pipeline = _pipeline(conn)

        first_pass = await run_candidate_index_once(pipeline, conn)
        second_pass = await run_candidate_index_once(pipeline, conn)

        assert first_pass == 1
        assert second_pass == 0  # candidate_indexed_at уже заполнен — вне выборки
        assert await _count(conn, "candidates") == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.candidate_id is not None
    finally:
        await conn.close()


async def test_run_candidate_index_once_skips_other_statuses(db_path) -> None:
    conn = await connect(db_path)
    try:
        indexed_message = _message(message_id=1, telegram_user_id=1)
        await _seed_analysis_completed(conn, indexed_message)

        still_pending = _message(message_id=2, telegram_user_id=2)
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(still_pending)
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)
            await uow.messages.mark_processing_succeeded(row_id, status="pending_analysis")

        pipeline = _pipeline(conn)
        attempted = await run_candidate_index_once(pipeline, conn)

        assert attempted == 1  # только analysis_completed строка
        pending_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 2)
        assert pending_stored is not None
        assert pending_stored.status == "pending_analysis"  # нетронуто
        assert pending_stored.candidate_id is None
    finally:
        await conn.close()


# --- identity policy: username reassignment / разные user_id при одном username --


async def test_username_reassignment_does_not_merge_new_person_into_old_owner(db_path) -> None:
    """Через полный воркер-путь (не напрямую сервис): кандидат A когда-то
    держал username. Совсем другой человек (новый `telegram_user_id`) теперь
    публикует сообщение с тем же username — обязан получить ОТДЕЛЬНОГО
    кандидата, а не смёрджиться в A (identity policy — username не должен сам
    объединять кандидатов при разных user_id)."""
    conn = await connect(db_path)
    try:
        original = _message(message_id=1, telegram_user_id=1, username=SENTINEL_USERNAME)
        reused = _message(message_id=2, telegram_user_id=999, username=SENTINEL_USERNAME)
        await _seed_analysis_completed(conn, original)
        await _seed_analysis_completed(conn, reused)
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        original_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        reused_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 2)
        assert original_stored is not None
        assert reused_stored is not None
        assert original_stored.candidate_id is not None
        assert reused_stored.candidate_id is not None
        assert original_stored.candidate_id != reused_stored.candidate_id
        assert await _count(conn, "candidates") == 2
    finally:
        await conn.close()


async def test_different_user_ids_sharing_username_produce_separate_candidates(db_path) -> None:
    conn = await connect(db_path)
    try:
        first = _message(message_id=1, telegram_user_id=10, username=SENTINEL_USERNAME)
        second = _message(message_id=2, telegram_user_id=20, username=SENTINEL_USERNAME)
        await _seed_analysis_completed(conn, first)
        await _seed_analysis_completed(conn, second)
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        assert await _count(conn, "candidates") == 2
    finally:
        await conn.close()


# --- requirement 3: identity_conflict, терминально, без автоматического разрешения --


async def test_identity_conflict_transitions_to_terminal_status_without_candidate_id(
    db_path,
) -> None:
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        service = CandidateIndexService(coordinator)
        candidate_a = await service.upsert(
            author=AuthorMetadata(telegram_user_id=1), now=datetime.now(UTC)
        )
        candidate_b = await service.upsert(
            author=AuthorMetadata(telegram_user_id=2, username=SENTINEL_USERNAME),
            now=datetime.now(UTC),
        )

        # Сообщение, чьи идентификаторы (user_id=1 → A, username → B)
        # затрагивают ДВУХ уже существующих разных кандидатов.
        conflicting = _message(telegram_user_id=1, username=SENTINEL_USERNAME)
        row_id = await _seed_analysis_completed(conn, conflicting)
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "identity_conflict"
        assert stored.candidate_id is None  # конфликт — это НЕ решение
        assert stored.candidate_index_error_code == "CandidateIdentityConflictError"
        assert stored.candidate_index_conflict_ids is not None
        assert set(stored.candidate_index_conflict_ids) == {
            candidate_a.candidate_id,
            candidate_b.candidate_id,
        }
        assert stored.candidate_indexed_at is not None
    finally:
        await conn.close()


async def test_identity_conflict_never_leaks_raw_identifier_values(db_path) -> None:
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        service = CandidateIndexService(coordinator)
        await service.upsert(author=AuthorMetadata(telegram_user_id=1), now=datetime.now(UTC))
        await service.upsert(
            author=AuthorMetadata(telegram_user_id=2, username=SENTINEL_USERNAME),
            now=datetime.now(UTC),
        )
        conflicting = _message(telegram_user_id=1, username=SENTINEL_USERNAME)
        row_id = await _seed_analysis_completed(conn, conflicting)
        pipeline = _pipeline(conn)

        await run_candidate_index_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.candidate_index_error_code is not None
        assert SENTINEL_USERNAME not in stored.candidate_index_error_code
        assert SENTINEL_USERNAME not in json.dumps(stored.candidate_index_conflict_ids)
    finally:
        await conn.close()


async def test_list_identity_conflicts_returns_only_safe_fields(db_path) -> None:
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        service = CandidateIndexService(coordinator)
        candidate_a = await service.upsert(
            author=AuthorMetadata(telegram_user_id=1), now=datetime.now(UTC)
        )
        candidate_b = await service.upsert(
            author=AuthorMetadata(telegram_user_id=2, username=SENTINEL_USERNAME),
            now=datetime.now(UTC),
        )
        conflicting = _message(telegram_user_id=1, username=SENTINEL_USERNAME)
        await _seed_analysis_completed(conn, conflicting)
        pipeline = _pipeline(conn)
        await run_candidate_index_once(pipeline, conn)

        rows = await ProcessedMessageRepository(conn).list_identity_conflicts()

        assert len(rows) == 1
        row = rows[0]
        assert row.chat_id == CHAT_ID
        assert row.message_id == 1
        assert row.error_code == "CandidateIdentityConflictError"
        assert row.conflict_candidate_ids is not None
        assert set(row.conflict_candidate_ids) == {
            candidate_a.candidate_id,
            candidate_b.candidate_id,
        }
    finally:
        await conn.close()


# --- requirement 4: сбой SQLite откатывается полностью, безопасный retry ----


@dataclass
class _FlakyCandidateIndex:
    """Оборачивает реальный `CandidateIndexService`, но бросает исключение на
    первых `fail_times` вызовах `upsert` — симулирует непредвиденный сбой
    ПОСЛЕ claim, ДО разрешения строки."""

    real: CandidateIndexService
    fail_times: int
    calls: int = field(default=0)

    async def upsert(self, **kwargs):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("simulated failure")
        return await self.real.upsert(**kwargs)


async def test_unexpected_failure_returns_row_to_analysis_completed_for_retry(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        row_id = await _seed_analysis_completed(conn, message)
        coordinator = WriteCoordinator(conn)
        flaky = _FlakyCandidateIndex(real=CandidateIndexService(coordinator), fail_times=1)
        pipeline = CandidateIndexPipeline(coordinator=coordinator, candidate_index=flaky)  # type: ignore[arg-type]

        await run_candidate_index_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        # requirement 4: полный откат — статус вернулся в analysis_completed,
        # candidate_id НЕ проставлен, кандидат НЕ создан.
        assert stored.status == "analysis_completed"
        assert stored.candidate_id is None
        assert stored.candidate_indexed_at is None  # снова видна следующему проходу
        assert stored.candidate_index_attempts == 1
        assert stored.candidate_index_error_code == "RuntimeError"
        assert await _count(conn, "candidates") == 0
    finally:
        await conn.close()


async def test_retry_after_transient_failure_succeeds_without_duplicate(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        row_id = await _seed_analysis_completed(conn, message)
        coordinator = WriteCoordinator(conn)
        flaky = _FlakyCandidateIndex(real=CandidateIndexService(coordinator), fail_times=1)
        pipeline = CandidateIndexPipeline(coordinator=coordinator, candidate_index=flaky)  # type: ignore[arg-type]

        await run_candidate_index_once(pipeline, conn)  # сбой
        await run_candidate_index_once(pipeline, conn)  # retry — успех

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.candidate_id is not None
        assert stored.candidate_indexed_at is not None
        assert await _count(conn, "candidates") == 1
    finally:
        await conn.close()


# --- restart: recover_interrupted --------------------------------------------


async def test_recover_interrupted_returns_indexing_row_to_analysis_completed(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        row_id = await _seed_analysis_completed(conn, message)
        pipeline = _pipeline(conn)

        # Симулируем крах прежнего процесса: claim получен, исход не разрешён.
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_candidate_indexing(row_id)
        assert claimed is True

        recovered = await pipeline.recover_interrupted()

        assert recovered == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "analysis_completed"
        assert stored.candidate_id is None
        assert stored.candidate_indexed_at is None  # снова видна воркеру
        assert stored.candidate_index_attempts == 1
        assert stored.candidate_index_error_code == PROCESS_INTERRUPTED_ERROR_CODE
    finally:
        await conn.close()


async def test_recover_interrupted_does_not_touch_analyzing_rows(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source())
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(message)
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)
            await uow.messages.mark_processing_succeeded(row_id, status="pending_analysis")
        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_analysis(row_id)  # -> analyzing, чужой конвейер

        pipeline = _pipeline(conn)
        recovered = await pipeline.recover_interrupted()

        assert recovered == 0
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analyzing"  # нетронуто
    finally:
        await conn.close()


# --- concurrency: не создавать дубль ------------------------------------------


async def test_concurrent_attempts_on_the_same_row_create_exactly_one_candidate(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42, username=SENTINEL_USERNAME)
        row_id = await _seed_analysis_completed(conn, message)
        pipeline = _pipeline(conn)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None

        await asyncio.gather(
            *(pipeline.attempt_candidate_indexing(stored) for _ in range(10))
        )

        assert await _count(conn, "candidates") == 1
        final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert final is not None
        assert final.candidate_id is not None
    finally:
        await conn.close()


async def test_concurrency_stress_many_rows(db_path) -> None:
    conn = await connect(db_path)
    try:
        rows: list[int] = []
        for i in range(1, 11):
            message = _message(message_id=i, telegram_user_id=i)
            rows.append(await _seed_analysis_completed(conn, message))
        pipeline = _pipeline(conn)

        stored_rows = [
            await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
            for row_id in rows
        ]
        tasks = []
        for stored in stored_rows:
            assert stored is not None
            for _ in range(5):
                tasks.append(pipeline.attempt_candidate_indexing(stored))
        await asyncio.gather(*tasks)

        assert await _count(conn, "candidates") == 10
        for row_id in rows:
            final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
            assert final is not None
            assert final.candidate_id is not None
    finally:
        await conn.close()


# --- run_candidate_index_worker / Handle (composition root, bootstrap.py) ----


class FakeSleep:
    """Замена `asyncio.sleep`: блокируется на своём `Event` до `advance()` —
    тот же приём, что `test_analysis_worker.py::FakeSleep`."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self._current = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        gate = asyncio.Event()
        self._current = gate
        await gate.wait()

    def advance(self) -> None:
        self._current.set()


async def _wait_until(predicate, *, description: str) -> None:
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


async def test_run_candidate_index_worker_processes_row_before_first_sleep(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        await _seed_analysis_completed(conn, message)
        coordinator = WriteCoordinator(conn)
        sleep = FakeSleep()

        handle = await run_candidate_index_worker(
            coordinator=coordinator,
            candidate_index=CandidateIndexService(coordinator),
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        try:
            await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
            assert sleep.calls == [60.0]
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
            assert stored is not None
            assert stored.candidate_id is not None
        finally:
            await handle.shutdown()
    finally:
        await conn.close()


async def test_run_candidate_index_worker_recovers_interrupted_rows_same_tick(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        row_id = await _seed_analysis_completed(conn, message)
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_candidate_indexing(row_id)
            assert claimed  # строка теперь "indexing_candidate" — как после краха процесса

        coordinator = WriteCoordinator(conn)
        sleep = FakeSleep()
        handle = await run_candidate_index_worker(
            coordinator=coordinator,
            candidate_index=CandidateIndexService(coordinator),
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        try:
            await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
            assert stored is not None
            assert stored.candidate_id is not None  # подхвачена и проиндексирована в этот же тик
        finally:
            await handle.shutdown()
    finally:
        await conn.close()


async def test_candidate_index_worker_handle_shutdown_cancels_the_periodic_task(db_path) -> None:
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        sleep = FakeSleep()
        handle = await run_candidate_index_worker(
            coordinator=coordinator,
            candidate_index=CandidateIndexService(coordinator),
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик до shutdown")

        await handle.shutdown()

        assert handle.task.cancelled()
    finally:
        await conn.close()


async def test_candidate_index_worker_handle_shutdown_propagates_unexpected_loop_exception(
    db_path,
) -> None:
    conn = await connect(db_path)
    try:

        async def _boom_sleep(_seconds: float) -> None:
            raise RuntimeError("boom")

        coordinator = WriteCoordinator(conn)
        handle = await run_candidate_index_worker(
            coordinator=coordinator,
            candidate_index=CandidateIndexService(coordinator),
            conn=conn,
            interval_seconds=60.0,
            sleep=_boom_sleep,
        )
        await _wait_until(lambda: handle.task.done(), description="задача упала")

        with pytest.raises(RuntimeError, match="boom"):
            await handle.shutdown()
    finally:
        await conn.close()


# --- requirement: отсутствие PII в логах --------------------------------------


async def test_no_pii_in_logs_across_threshold_success_conflict_and_retry_paths(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Тот же принцип, что `test_candidate_index.py`: `configure_logging()`
    вызывается явно, чтобы тест отражал реальный контракт `bootstrap()`
    (сторонние логгеры на DEBUG утекают PII через СВОИ логгеры, не через код
    этого модуля)."""
    conn = await connect(db_path)
    try:
        configure_logging(level=logging.INFO)
        coordinator = WriteCoordinator(conn)

        below_threshold = _message(message_id=1, telegram_user_id=1, username=SENTINEL_USERNAME)
        await _seed_analysis_completed(
            conn, below_threshold, response=_response(candidate_confidence=0.1)
        )
        success = _message(message_id=2, telegram_user_id=2, username=SENTINEL_USERNAME + "_2")
        await _seed_analysis_completed(conn, success)

        # Конфликт: третье сообщение делит user_id с #2, но несёт другой,
        # уже занятый третьим кандидатом username.
        other_owner = _message(message_id=3, telegram_user_id=3, username=SENTINEL_USERNAME + "_3")
        await _seed_analysis_completed(conn, other_owner)
        conflicting = _message(message_id=4, telegram_user_id=2, username=SENTINEL_USERNAME + "_3")
        await _seed_analysis_completed(conn, conflicting)

        flaky = _FlakyCandidateIndex(real=CandidateIndexService(coordinator), fail_times=0)
        pipeline = CandidateIndexPipeline(coordinator=coordinator, candidate_index=flaky)  # type: ignore[arg-type]

        with caplog.at_level(logging.DEBUG):
            await run_candidate_index_once(pipeline, conn)

        _assert_no_sentinel_leak(
            caplog.records,
            SENTINEL_USERNAME,
            SENTINEL_USERNAME + "_2",
            SENTINEL_USERNAME + "_3",
        )
    finally:
        await conn.close()


def _assert_no_sentinel_leak(records: list[logging.LogRecord], *sentinels: str) -> None:
    for record in records:
        haystack = record.getMessage()
        for key, value in record.__dict__.items():
            haystack += f" {key}={value!r}"
        for sentinel in sentinels:
            assert sentinel not in haystack, f"leaked {sentinel!r} in log record: {haystack!r}"


async def _count(conn, table: str) -> int:
    cur = await conn.execute(f"SELECT COUNT(*) FROM {table}")
    (count,) = await cur.fetchone()
    return int(count)
