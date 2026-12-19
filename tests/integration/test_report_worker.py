"""`ReportPipeline`/`run_report_once` — offline Report Worker (интеграция
`ReportDeliveryService` в post-Candidate-Index pipeline, седьмой проход).

Всё против реальной временной SQLite (`tmp_path`, `migrate()`), без Telegram/
n8n/DeepSeek — только `TelegramReportSender` подменён fake-реализацией (тот
же приём, что `tests/integration/test_report_delivery.py`). Строки в
`candidate_indexed` заводятся тем же путём, что и в проде: `record` →
`claim_for_processing` → `mark_processing_succeeded(pending_analysis)` →
`claim_for_analysis` → `mark_analysis_succeeded` → реальный
`CandidateIndexPipeline`/`run_candidate_index_once` — не прямым SQL.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import (
    AuthorMetadata,
    SourceConfig,
    SourceMessage,
    VacancyConfig,
)
from candidate_parser.logging_config import configure_logging
from candidate_parser.matching.report_decision import (
    LOW_CANDIDATE_CONFIDENCE,
    NOT_A_CANDIDATE,
)
from candidate_parser.services.candidate_index import CandidateIndexService
from candidate_parser.services.candidate_index_worker import (
    CandidateIndexPipeline,
    run_candidate_index_once,
)
from candidate_parser.services.report_delivery import ReportDeliveryService
from candidate_parser.services.report_worker import (
    PROCESS_INTERRUPTED_ERROR_CODE,
    ReportPipeline,
    run_report_once,
    run_report_worker,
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
SOURCE_NAME = "Test Source"
VACANCY_ID = "v1"

SENTINEL_USERNAME = "sentinel_report_worker_username_do_not_leak"
SENTINEL_CANDIDATE_NAME = "Sentinel Report Worker Candidate Name"

ALL_MATCH_AXES = {
    "role": "match",
    "must_have": "match",
    "experience": "match",
    "industry": "match",
    "location": "match",
    "language": "match",
}


class FakeTelegramReportSender:
    """Fake `TelegramReportSender`: без сети, считает вызовы."""

    def __init__(self, *, fail_first_n: int = 0) -> None:
        self.sent_texts: list[str] = []
        self._fail_first_n = fail_first_n
        self._next_message_id = 1000

    async def send(self, report_text: str) -> int:
        if self._fail_first_n > 0:
            self._fail_first_n -= 1
            raise RuntimeError("simulated Telegram Bot API failure")
        self.sent_texts.append(report_text)
        self._next_message_id += 1
        return self._next_message_id


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


def _source() -> SourceConfig:
    return SourceConfig(
        id=SOURCE_ID, name=SOURCE_NAME, telegram_chat_id=CHAT_ID,
        enabled=True, languages=[LanguageCode.EN],
    )


def _vacancy(
    vacancy_id: str = VACANCY_ID,
    *,
    notification_threshold: int = 70,
    min_coverage: int = 40,
    report_cooldown_days: int = 30,
) -> VacancyConfig:
    return VacancyConfig.model_validate(
        {
            "id": vacancy_id,
            "title": f"Title {vacancy_id}",
            "notification_threshold": notification_threshold,
            "min_coverage": min_coverage,
            "report_cooldown_days": report_cooldown_days,
        }
    )


def _assessment(vacancy_id: str = VACANCY_ID, axes: dict[str, str] | None = None) -> dict:
    axes = axes if axes is not None else ALL_MATCH_AXES
    return {
        "vacancy_id": vacancy_id,
        "role_verdict": "exact" if axes.get("role") == "match" else "unknown",
        "axes": axes,
        "matched": ["signal"] if axes.get("role") == "match" else [],
        "conflicts": [],
        "unknown": [],
        "triggered_disqualifiers": [],
    }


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


def _response(
    *,
    candidate_confidence: float = 0.9,
    candidate_name: str = SENTINEL_CANDIDATE_NAME,
    vacancy_assessments: list[dict] | None = None,
) -> dict:
    return {
        "message_class": "candidate",
        "candidate_confidence": candidate_confidence,
        "language": "en",
        "candidate": {"name": candidate_name, "roles": ["BDM"]},
        "evidence": [],
        "vacancy_assessments": vacancy_assessments or [],
    }


async def _seed_candidate_indexed(
    conn, message: SourceMessage, *, response: dict | None = None
) -> int:
    """record → processing → pending_analysis → analyzing → analysis_completed
    → indexing_candidate → candidate_indexed — реальным путём, тот же приём,
    что `test_candidate_index_worker.py::_seed_analysis_completed`, плюс
    реальный `CandidateIndexPipeline` для последнего шага."""
    async with UnitOfWork(conn) as uow:
        await uow.sources.upsert(_source())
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
    coordinator = WriteCoordinator(conn)
    ci_pipeline = CandidateIndexPipeline(
        coordinator=coordinator, candidate_index=CandidateIndexService(coordinator)
    )
    await run_candidate_index_once(ci_pipeline, conn)
    stored = await ProcessedMessageRepository(conn).get_by_key(message.chat_id, message.message_id)
    assert stored is not None
    assert stored.status == "candidate_indexed"
    assert stored.candidate_id is not None
    return row_id


def _pipeline(
    conn, sender: FakeTelegramReportSender, *, vacancies=None, dry_run: bool = False
) -> ReportPipeline:
    coordinator = WriteCoordinator(conn)
    return ReportPipeline(
        coordinator=coordinator,
        delivery=ReportDeliveryService(coordinator, sender, dry_run=dry_run),
        sources=[_source()],
        vacancies=vacancies if vacancies is not None else [_vacancy()],
    )


# --- eligibility (gate) -------------------------------------------------------


async def test_not_a_candidate_marks_terminal_report_not_eligible(db_path) -> None:
    """`candidate: None` (message_class=candidate, но модель не построила
    профиль) — гейт отклоняет как `NOT_A_CANDIDATE`, sender не вызывается."""
    conn = await connect(db_path)
    try:
        message = _message()
        response = _response(vacancy_assessments=[_assessment()])
        response["candidate"] = None
        await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        attempted = await run_report_once(pipeline, conn)

        assert attempted == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "report_not_eligible"
        assert stored.report_skip_reason == NOT_A_CANDIDATE
        assert stored.reported_at is not None
        assert sender.sent_texts == []
    finally:
        await conn.close()


async def test_low_report_confidence_marks_terminal_report_not_eligible(db_path) -> None:
    """`candidate_confidence` проходит порог Candidate Index (0.60), но не
    порог отчёта (0.75) — `LOW_CANDIDATE_CONFIDENCE`, разные шкалы `§9.3`."""
    conn = await connect(db_path)
    try:
        message = _message()
        response = _response(candidate_confidence=0.65, vacancy_assessments=[_assessment()])
        await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        await run_report_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "report_not_eligible"
        assert stored.report_skip_reason == LOW_CANDIDATE_CONFIDENCE
        assert sender.sent_texts == []
    finally:
        await conn.close()


# --- успех: отправлено ---------------------------------------------------------


async def test_eligible_report_is_sent_and_marked_report_sent(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        await run_report_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "report_sent"
        assert stored.reported_at is not None
        assert len(sender.sent_texts) == 1
        assert stored.candidate_id is not None
        async with WriteCoordinator(conn).transaction() as uow:
            report = await uow.reports.get(stored.candidate_id, VACANCY_ID)
            assert report is not None
            assert report.status == "sent"
    finally:
        await conn.close()


# --- suppressed: cooldown / duplicate -----------------------------------------


async def test_cooldown_not_elapsed_marks_second_attempt_report_suppressed(db_path) -> None:
    """Второй кандидат — то же лицо (тот же `telegram_user_id`, Candidate
    Index сливает во ОДНОГО кандидата), та же вакансия — второе сообщение
    попадает под cooldown уже отправленного отчёта."""
    conn = await connect(db_path)
    try:
        response = _response(vacancy_assessments=[_assessment()])
        first = _message(message_id=1, telegram_user_id=42)
        second = _message(message_id=2, telegram_user_id=42)
        await _seed_candidate_indexed(conn, first, response=response)
        await _seed_candidate_indexed(conn, second, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        attempted = await run_report_once(pipeline, conn)

        assert attempted == 2
        first_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        second_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 2)
        assert first_stored is not None
        assert second_stored is not None
        assert first_stored.status == "report_sent"
        assert second_stored.status == "report_suppressed"
        assert second_stored.reported_at is not None
        assert len(sender.sent_texts) == 1  # второй раз sender не вызывался
    finally:
        await conn.close()


async def test_existing_pending_claim_marks_report_suppressed(db_path) -> None:
    """Уже есть незакрытая `pending`-попытка для той же пары (например,
    зависшая от предыдущего краха) — `SentReportRepository.claim` отклоняет
    новую попытку немедленно, `deliver` не вызывает sender вовсе."""
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        candidate_id = stored.candidate_id
        assert candidate_id is not None

        coordinator = WriteCoordinator(conn)
        async with coordinator.transaction() as uow:
            claim_id = await uow.reports.claim(
                candidate_id, VACANCY_ID, 999, "external-fingerprint",
                cooldown_days=30, now=datetime.now(UTC),
            )
            assert claim_id is not None

        sender = FakeTelegramReportSender()
        pipeline = ReportPipeline(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, sender),
            sources=[_source()],
            vacancies=[_vacancy()],
        )

        await run_report_once(pipeline, conn)

        final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert final is not None
        assert final.status == "report_suppressed"
        assert sender.sent_texts == []
    finally:
        await conn.close()


# --- claim создан, отправка не подтверждена: report_pending, без auto-retry ---


async def test_send_failure_after_claim_leaves_row_report_pending_without_retry(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender(fail_first_n=1)
        pipeline = _pipeline(conn, sender)

        await run_report_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "report_pending"
        assert stored.report_error_code == "RuntimeError"
        assert stored.reported_at is not None

        # requirement 5 задачи: sent_reports остаётся источником истины,
        # строка там pending, error_code записан record_send_error (Phase 7.4).
        assert stored.candidate_id is not None
        async with WriteCoordinator(conn).transaction() as uow:
            report = await uow.reports.get(stored.candidate_id, VACANCY_ID)
            assert report is not None
            assert report.status == "pending"
            assert report.error_code == "RuntimeError"

        # requirement: без автоматического retry — строка больше не в
        # candidate_indexed, следующий проход её не подбирает вовсе.
        second_pass_attempted = await run_report_once(pipeline, conn)
        assert second_pass_attempted == 0
        still_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert still_stored is not None
        assert still_stored.status == "report_pending"
        assert sender.sent_texts == []  # sender больше ни разу не вызывался
    finally:
        await conn.close()


# --- сбой ДО вызова deliver(): безопасный неограниченный retry ---------------


async def test_unexpected_failure_before_delivery_returns_row_for_safe_retry(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        async def _boom(self, candidate_id):
            raise RuntimeError("simulated repository failure")

        monkeypatch.setattr(CandidateRepository, "get", _boom)

        await run_report_once(pipeline, conn)

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        # Полный откат: deliver НИКОГДА не вызывался — sent_reports пуст,
        # sender не вызывался, строка снова видна следующему проходу.
        assert stored.status == "candidate_indexed"
        assert stored.report_attempts == 1
        assert stored.report_error_code == "RuntimeError"
        assert sender.sent_texts == []

        monkeypatch.undo()
        await run_report_once(pipeline, conn)

        recovered = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert recovered is not None
        assert recovered.status == "report_sent"
        assert len(sender.sent_texts) == 1
    finally:
        await conn.close()


# --- restart: recover_interrupted ---------------------------------------------


async def test_recover_interrupted_moves_reporting_rows_to_report_pending(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        # Симулируем крах прежнего процесса: claim получен, исход не разрешён.
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_reporting(row_id)
        assert claimed is True

        recovered = await pipeline.recover_interrupted()

        assert recovered == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        # НЕ candidate_indexed (авто-retry небезопасен — claim мог успеть
        # закоммититься в sent_reports), а report_pending, ручное разрешение.
        assert stored.status == "report_pending"
        assert stored.report_error_code == PROCESS_INTERRUPTED_ERROR_CODE
        assert stored.reported_at is not None
        assert sender.sent_texts == []
    finally:
        await conn.close()


async def test_recover_interrupted_does_not_touch_other_statuses(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        recovered = await pipeline.recover_interrupted()

        assert recovered == 0
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "candidate_indexed"  # нетронуто
    finally:
        await conn.close()


# --- concurrency: не создавать дубль отправки ----------------------------------


async def test_concurrent_attempts_on_the_same_row_call_sender_once(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None

        await asyncio.gather(*(pipeline.attempt_reporting(stored) for _ in range(10)))

        assert len(sender.sent_texts) == 1
        final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert final is not None
        assert final.status == "report_sent"
    finally:
        await conn.close()


async def test_concurrency_stress_many_rows(db_path) -> None:
    conn = await connect(db_path)
    try:
        rows: list[int] = []
        response = _response(vacancy_assessments=[_assessment()])
        for i in range(1, 11):
            message = _message(message_id=i, telegram_user_id=1000 + i)
            rows.append(await _seed_candidate_indexed(conn, message, response=response))
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender)

        stored_rows = [
            await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id) for row_id in rows
        ]
        tasks = []
        for stored in stored_rows:
            assert stored is not None
            for _ in range(5):
                tasks.append(pipeline.attempt_reporting(stored))
        await asyncio.gather(*tasks)

        assert len(sender.sent_texts) == 10  # 10 разных кандидатов, каждый ровно раз
        for row_id in rows:
            final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
            assert final is not None
            assert final.status == "report_sent"
    finally:
        await conn.close()


# --- run_report_worker / Handle (composition root, bootstrap.py) -------------


class FakeSleep:
    """Замена `asyncio.sleep`: блокируется на своём `Event` до `advance()` —
    тот же приём, что `test_candidate_index_worker.py::FakeSleep`."""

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


async def test_run_report_worker_processes_row_before_first_sleep(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        await _seed_candidate_indexed(conn, message, response=response)
        coordinator = WriteCoordinator(conn)
        sender = FakeTelegramReportSender()
        sleep = FakeSleep()

        handle = await run_report_worker(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, sender),
            sources=[_source()],
            vacancies=[_vacancy()],
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        try:
            await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
            assert sleep.calls == [60.0]
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
            assert stored is not None
            assert stored.status == "report_sent"
        finally:
            await handle.shutdown()
    finally:
        await conn.close()


async def test_run_report_worker_recovers_interrupted_rows_same_tick(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_reporting(row_id)
            assert claimed  # строка теперь "reporting" — как после краха процесса

        coordinator = WriteCoordinator(conn)
        sender = FakeTelegramReportSender()
        sleep = FakeSleep()
        handle = await run_report_worker(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, sender),
            sources=[_source()],
            vacancies=[_vacancy()],
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        try:
            await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
            assert stored is not None
            assert stored.status == "report_pending"  # восстановлена в этот же тик
            assert stored.report_error_code == PROCESS_INTERRUPTED_ERROR_CODE
        finally:
            await handle.shutdown()
    finally:
        await conn.close()


async def test_report_worker_handle_shutdown_cancels_the_periodic_task(db_path) -> None:
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        sender = FakeTelegramReportSender()
        sleep = FakeSleep()
        handle = await run_report_worker(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, sender),
            sources=[_source()],
            vacancies=[_vacancy()],
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик до shutdown")

        await handle.shutdown()

        assert handle.task.cancelled()
    finally:
        await conn.close()


async def test_report_worker_handle_shutdown_propagates_unexpected_loop_exception(
    db_path,
) -> None:
    conn = await connect(db_path)
    try:

        async def _boom_sleep(_seconds: float) -> None:
            raise RuntimeError("boom")

        coordinator = WriteCoordinator(conn)
        sender = FakeTelegramReportSender()
        handle = await run_report_worker(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, sender),
            sources=[_source()],
            vacancies=[_vacancy()],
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


async def test_no_pii_in_logs_across_not_eligible_suppressed_pending_and_sent_paths(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Тот же принцип, что `test_candidate_index_worker.py`: `configure_logging()`
    вызывается явно, чтобы тест отражал реальный контракт `bootstrap()`."""
    conn = await connect(db_path)
    try:
        configure_logging(level=logging.INFO)
        coordinator = WriteCoordinator(conn)

        # Порядок посева = порядок `created_at` = порядок обработки одним
        # проходом `run_report_once` (`ORDER BY created_at`) — важен для
        # `fail_first_n=1` ниже: он обязан упасть на ПЕРВЫЙ реальный вызов
        # `sender.send`, то есть на кандидата "pending", посеянного ДО
        # кандидата "sent".
        not_eligible = _message(message_id=1, telegram_user_id=1, username=SENTINEL_USERNAME)
        await _seed_candidate_indexed(
            conn, not_eligible,
            response=_response(candidate_confidence=0.65, vacancy_assessments=[_assessment()]),
        )

        pending = _message(message_id=2, telegram_user_id=4, username=SENTINEL_USERNAME + "_4")
        await _seed_candidate_indexed(
            conn, pending,
            response=_response(
                candidate_name=SENTINEL_CANDIDATE_NAME + "_4",
                vacancy_assessments=[_assessment()],
            ),
        )

        sent = _message(message_id=3, telegram_user_id=2, username=SENTINEL_USERNAME + "_2")
        await _seed_candidate_indexed(
            conn, sent,
            response=_response(
                candidate_name=SENTINEL_CANDIDATE_NAME + "_2",
                vacancy_assessments=[_assessment()],
            ),
        )

        # Тот же кандидат (telegram_user_id=2), та же вакансия — подпадает
        # под cooldown только что отправленного отчёта выше → suppressed.
        suppressed = _message(message_id=4, telegram_user_id=2, username=SENTINEL_USERNAME + "_2")
        await _seed_candidate_indexed(
            conn, suppressed,
            response=_response(
                candidate_name=SENTINEL_CANDIDATE_NAME + "_2",
                vacancy_assessments=[_assessment()],
            ),
        )

        sender = FakeTelegramReportSender(fail_first_n=1)
        pipeline = ReportPipeline(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, sender),
            sources=[_source()],
            vacancies=[_vacancy()],
        )

        with caplog.at_level(logging.DEBUG):
            await run_report_once(pipeline, conn)

        _assert_no_sentinel_leak(
            caplog.records,
            SENTINEL_USERNAME,
            SENTINEL_USERNAME + "_2",
            SENTINEL_USERNAME + "_4",
            SENTINEL_CANDIDATE_NAME,
            SENTINEL_CANDIDATE_NAME + "_2",
            SENTINEL_CANDIDATE_NAME + "_4",
        )
    finally:
        await conn.close()


# --- Defect B fix: DRY_RUN gates the Report Worker (2026-07-21) --------------


async def test_dry_run_marks_terminal_report_dry_run_and_skips_sender(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender, dry_run=True)

        attempted = await run_report_once(pipeline, conn)

        assert attempted == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "report_dry_run"
        assert stored.reported_at is not None
        assert sender.sent_texts == []
        async with WriteCoordinator(conn).transaction() as uow:
            assert await uow.reports.get(stored.candidate_id, VACANCY_ID) is None
    finally:
        await conn.close()


async def test_restart_recovery_does_not_touch_report_dry_run_rows(db_path) -> None:
    """`report_dry_run` терминален: `recover_interrupted` восстанавливает
    только застрявшие `reporting`-строки, уже разрешённая `report_dry_run`
    строка не трогается и не отправляется при "рестарте"."""
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        dry_pipeline = _pipeline(conn, sender, dry_run=True)
        await run_report_once(dry_pipeline, conn)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "report_dry_run"

        # "Рестарт" — новый pipeline на том же соединении, тот же приём, что
        # test_recover_interrupted_does_not_touch_other_statuses.
        restarted_pipeline = _pipeline(conn, sender, dry_run=True)
        recovered = await restarted_pipeline.recover_interrupted()

        assert recovered == 0
        stored_after = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored_after is not None
        assert stored_after.status == "report_dry_run"  # нетронуто
        assert sender.sent_texts == []
    finally:
        await conn.close()


async def test_disabling_dry_run_does_not_resend_old_dry_run_rows(db_path) -> None:
    """Requirement задачи: «после отключения DRY_RUN старые dry-run записи не
    должны внезапно отправляться автоматически». `report_dry_run` терминален —
    `list_report_retryable` выбирает только `candidate_indexed`, поэтому новый
    проход с `dry_run=False` эту строку структурно не видит."""
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        dry_pipeline = _pipeline(conn, sender, dry_run=True)
        await run_report_once(dry_pipeline, conn)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "report_dry_run"

        # DRY_RUN "выключен" — новый pipeline с dry_run=False, тот же conn.
        live_pipeline = _pipeline(conn, sender, dry_run=False)
        attempted = await run_report_once(live_pipeline, conn)

        assert attempted == 0  # строка не подобрана вообще
        stored_after = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored_after is not None
        assert stored_after.status == "report_dry_run"  # не отправлена задним числом
        assert sender.sent_texts == []
    finally:
        await conn.close()


async def test_requeue_dry_run_allows_explicit_manual_resend(db_path) -> None:
    """Requirement задачи: «повторная отправка возможна только через явное
    ручное requeue». `requeue_dry_run` двигает строку обратно в
    `candidate_indexed` — ТОЛЬКО тогда следующий (не dry-run) проход
    действительно отправляет её."""
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        dry_pipeline = _pipeline(conn, sender, dry_run=True)
        await run_report_once(dry_pipeline, conn)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "report_dry_run"

        requeued = await ProcessedMessageRepository(conn).requeue_dry_run(stored.id)
        assert requeued is True
        after_requeue = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert after_requeue is not None
        assert after_requeue.status == "candidate_indexed"

        live_pipeline = _pipeline(conn, sender, dry_run=False)
        attempted = await run_report_once(live_pipeline, conn)

        assert attempted == 1
        final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert final is not None
        assert final.status == "report_sent"
        assert len(sender.sent_texts) == 1
    finally:
        await conn.close()


async def test_requeue_dry_run_is_false_for_row_not_in_dry_run_status(db_path) -> None:
    """Безопасный no-op: запрос requeue для строки, которая НЕ в
    `report_dry_run` (например, уже `candidate_indexed`), не переводит её
    никуда и возвращает `False` — не двойной requeue."""
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        row_id = await _seed_candidate_indexed(conn, message)

        requeued = await ProcessedMessageRepository(conn).requeue_dry_run(row_id)

        assert requeued is False
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "candidate_indexed"  # нетронуто
    finally:
        await conn.close()


async def test_concurrent_dry_run_attempts_mark_once_and_never_call_sender(db_path) -> None:
    """Симметрично `test_concurrent_attempts_on_the_same_row_call_sender_once`:
    параллельные попытки на одной и той же строке под dry_run=True не создают
    повторов — только одна помечает `report_dry_run`, sender не вызывается ни
    разу (не только один раз)."""
    conn = await connect(db_path)
    try:
        message = _message(telegram_user_id=42)
        response = _response(vacancy_assessments=[_assessment()])
        row_id = await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender, dry_run=True)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None

        await asyncio.gather(*(pipeline.attempt_reporting(stored) for _ in range(10)))

        assert sender.sent_texts == []
        final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert final is not None
        assert final.status == "report_dry_run"
    finally:
        await conn.close()


async def test_no_pii_in_logs_on_dry_run_path(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    conn = await connect(db_path)
    try:
        configure_logging(level=logging.INFO)
        message = _message(telegram_user_id=42, username=SENTINEL_USERNAME)
        response = _response(
            candidate_name=SENTINEL_CANDIDATE_NAME, vacancy_assessments=[_assessment()]
        )
        await _seed_candidate_indexed(conn, message, response=response)
        sender = FakeTelegramReportSender()
        pipeline = _pipeline(conn, sender, dry_run=True)

        with caplog.at_level(logging.DEBUG):
            await run_report_once(pipeline, conn)

        _assert_no_sentinel_leak(caplog.records, SENTINEL_USERNAME, SENTINEL_CANDIDATE_NAME)
    finally:
        await conn.close()


def _assert_no_sentinel_leak(records: list[logging.LogRecord], *sentinels: str) -> None:
    for record in records:
        haystack = record.getMessage()
        for key, value in record.__dict__.items():
            haystack += f" {key}={value!r}"
        for sentinel in sentinels:
            assert sentinel not in haystack, f"leaked {sentinel!r} in log record: {haystack!r}"
