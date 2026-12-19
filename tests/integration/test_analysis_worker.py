"""`AnalysisPipeline`/`run_pending_analysis_once` — offline analysis-воркер (Phase 5).

Всё против временной SQLite (`tmp_path`, `migrate()`) и `N8nAnalysisClient` с
`FakeTransport` — ни реального n8n workflow, ни DeepSeek, ни сети, ни
credentials (requirement 8). Строки в `pending_analysis` заводятся тем же
путём, что и в проде: `record` → `claim_for_processing` →
`mark_processing_succeeded(status="pending_analysis", ...)` — не прямым SQL,
чтобы тесты оставались верны реальному потоку данных Phase 3/4.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.analysis import PrefilterResult
from candidate_parser.domain.enums import LanguageCode, PrefilterDecision
from candidate_parser.domain.models import (
    AuthorMetadata,
    SourceConfig,
    SourceMessage,
    VacancyConfig,
)
from candidate_parser.integrations.errors import N8nConnectionError
from candidate_parser.integrations.n8n_client import N8nAnalysisClient
from candidate_parser.integrations.transport import TransportResponse
from candidate_parser.services.analysis_downstream import AnalysisHandler, make_analysis_downstream
from candidate_parser.services.analysis_worker import (
    DEFAULT_MAX_ANALYSIS_ATTEMPTS,
    PROCESS_INTERRUPTED_ERROR_CODE,
    AnalysisPipeline,
    run_analysis_worker,
    run_pending_analysis_once,
)
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

SOURCE_ID = "s1"
CHAT_ID = 1000
URL = "http://n8n.internal/webhook/candidate-message-analysis"
SECRET = b"test-secret"

VALID_RESPONSE = {
    "message_class": "candidate",
    "candidate_confidence": 0.9,
    "language": "en",
    "candidate": None,
    "evidence": [],
    "vacancy_assessments": [],
}
VALID_RESPONSE_BODY = json.dumps(VALID_RESPONSE).encode()


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


def _source(source_id: str = SOURCE_ID, *, chat_id: int = CHAT_ID) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        name=f"Source {source_id}",
        telegram_chat_id=chat_id,
        enabled=True,
        languages=[LanguageCode.EN],
    )


def _message(
    *,
    source_id: str = SOURCE_ID,
    chat_id: int = CHAT_ID,
    message_id: int = 1,
    text: str = "Open to work, Python developer",
    published_at: datetime | None = None,
) -> SourceMessage:
    return SourceMessage(
        source_id=source_id,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        published_at=published_at or datetime(2026, 7, 19, tzinfo=UTC),
        author=AuthorMetadata(telegram_user_id=1, username="john"),
    )


async def _seed_pending_analysis(
    conn,
    message: SourceMessage,
    *,
    prefilter_decision: str = "analyze",
    prefilter_signals: tuple[str, ...] = ("open_to_work",),
) -> int:
    """Заводит строку в `pending_analysis` тем же путём, что и прод (Phase 3/4)."""
    async with UnitOfWork(conn) as uow:
        await uow.sources.upsert(_source(message.source_id, chat_id=message.chat_id))
    async with UnitOfWork(conn) as uow:
        row_id = await uow.messages.record(message)
        assert row_id is not None
        await uow.messages.claim_for_processing(row_id)
        await uow.messages.mark_processing_succeeded(
            row_id,
            status="pending_analysis",
            prefilter_decision=prefilter_decision,
            prefilter_signals=list(prefilter_signals),
        )
    return row_id


@dataclass
class RecordedCall:
    content: bytes


@dataclass
class FakeTransport:
    outcomes: list[TransportResponse | Exception]
    calls: list[RecordedCall] = field(default_factory=list)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls.append(RecordedCall(content=content))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _no_sleep(_seconds: float) -> None:
    pass


def _pipeline(
    conn,
    transport: FakeTransport,
    *,
    max_analysis_attempts: int = 3,
    max_upstream_retries: int = 2,
) -> AnalysisPipeline:
    client = N8nAnalysisClient(
        transport=transport,  # type: ignore[arg-type]
        analysis_url=URL,
        hmac_secret=SECRET,
        max_upstream_retries=max_upstream_retries,
        sleep=_no_sleep,
        jitter=lambda: 1.0,
    )
    handler = make_analysis_downstream(
        client,
        sources=[_source()],
        vacancies=[VacancyConfig(id="v1", title="V1", active=True)],
    )
    return AnalysisPipeline(
        coordinator=WriteCoordinator(conn),
        handler=handler,
        max_analysis_attempts=max_analysis_attempts,
    )


# --- requirement 3: max_analysis_attempts — единая политика без дублирования -


async def test_default_max_analysis_attempts_is_single_source_of_truth(db_path) -> None:
    """Без явного override конструктор берёт РОВНО `DEFAULT_MAX_ANALYSIS_
    ATTEMPTS` (не какой-то отдельно продублированный литерал), и это же
    значение реально управляет тем, сколько внешних попыток допустимо, прежде
    чем строка станет terminal — не только объявлено, но и применяется."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport(
            [N8nConnectionError("unreachable") for _ in range(DEFAULT_MAX_ANALYSIS_ATTEMPTS)]
        )
        client = N8nAnalysisClient(
            transport=transport,  # type: ignore[arg-type]
            analysis_url=URL,
            hmac_secret=SECRET,
            sleep=_no_sleep,
            jitter=lambda: 1.0,
        )
        handler = make_analysis_downstream(
            client, sources=[_source()], vacancies=[VacancyConfig(id="v1", title="V1", active=True)]
        )
        # max_analysis_attempts НЕ передан — используется дефолт конструктора.
        pipeline = AnalysisPipeline(coordinator=WriteCoordinator(conn), handler=handler)

        assert pipeline.max_analysis_attempts == DEFAULT_MAX_ANALYSIS_ATTEMPTS == 5

        for _ in range(DEFAULT_MAX_ANALYSIS_ATTEMPTS):
            await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"
        assert stored.analysis_attempts == DEFAULT_MAX_ANALYSIS_ATTEMPTS
    finally:
        await conn.close()


# --- успешный анализ ---------------------------------------------------------


async def test_successful_analysis_saves_result_and_transitions_to_completed(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        pipeline = _pipeline(conn, transport)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_completed"
        assert stored.analysis_result is not None
        assert json.loads(stored.analysis_result)["message_class"] == "candidate"
        assert stored.analyzed_at is not None
    finally:
        await conn.close()


def _prefilter_from_seed() -> PrefilterResult:
    return PrefilterResult(decision=PrefilterDecision.ANALYZE, signals=["open_to_work"])


async def test_successful_analysis_with_usage_writes_system_event(db_path) -> None:
    """ADR-0015, `docs/COST_MODEL.md §3.2`: a successful analysis whose
    response carries DeepSeek's `usage` sibling logs it to `system_events`
    in the same transaction as `mark_analysis_succeeded` — the only way to
    ever notice cache-prefix breakage without going to DeepSeek's own
    billing dashboard."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        response_with_usage = json.dumps(
            dict(
                VALID_RESPONSE,
                usage={
                    "prompt_cache_hit_tokens": 1800,
                    "prompt_cache_miss_tokens": 0,
                    "completion_tokens": 350,
                    "total_tokens": 2150,
                },
            )
        ).encode()
        transport = FakeTransport([TransportResponse(200, response_with_usage)])
        pipeline = _pipeline(conn, transport)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_completed"
        cur = await conn.execute(
            "SELECT payload_json FROM system_events WHERE event_type = ?",
            ("analysis_usage_recorded",),
        )
        row = await cur.fetchone()
        assert row is not None
        assert json.loads(row[0]) == {
            "prompt_cache_hit_tokens": 1800,
            "prompt_cache_miss_tokens": 0,
            "completion_tokens": 350,
            "total_tokens": 2150,
        }
    finally:
        await conn.close()


async def test_successful_analysis_without_usage_writes_no_event(db_path) -> None:
    """A response with no `usage` sibling (n8n not yet updated, or DeepSeek
    omitted it) must not write anything to `system_events` — usage tracking
    is best-effort and never gates the core pipeline."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        pipeline = _pipeline(conn, transport)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        cur = await conn.execute(
            "SELECT COUNT(*) FROM system_events WHERE event_type = ?",
            ("analysis_usage_recorded",),
        )
        (count,) = await cur.fetchone()
        assert count == 0
    finally:
        await conn.close()


# --- защита от двойного вызова (requirement 7) ------------------------------


async def test_concurrent_attempt_analysis_calls_handler_exactly_once(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        pipeline = _pipeline(conn, transport)

        await asyncio.gather(
            pipeline.attempt_analysis(row_id, message, _prefilter_from_seed()),
            pipeline.attempt_analysis(row_id, message, _prefilter_from_seed()),
        )

        assert len(transport.calls) == 1  # ровно один реальный HTTP-вызов
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_completed"
    finally:
        await conn.close()


async def test_concurrency_stress_many_rows_many_workers(db_path) -> None:
    """Стресс-тест конкуренции: N строк, M параллельных попыток на каждую —
    ровно один успешный HTTP-вызов на строку, ни одной потери, ни одной строки
    не завершившейся анализом."""
    conn = await connect(db_path)
    try:
        rows: list[tuple[int, SourceMessage]] = []
        for i in range(1, 11):
            message = _message(message_id=i)
            row_id = await _seed_pending_analysis(conn, message)
            rows.append((row_id, message))

        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY) for _ in range(10)])
        pipeline = _pipeline(conn, transport)

        tasks = []
        for row_id, message in rows:
            for _ in range(5):  # 5 конкурентных попыток на одну и ту же строку
                tasks.append(pipeline.attempt_analysis(row_id, message, _prefilter_from_seed()))
        await asyncio.gather(*tasks)

        assert len(transport.calls) == 10  # ровно по одному вызову на строку
        for i in range(1, 11):
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, i)
            assert stored is not None
            assert stored.status == "analysis_completed"
    finally:
        await conn.close()


# --- startup recovery (requirement 3) ---------------------------------------


async def test_recover_interrupted_returns_analyzing_row_to_pending_analysis(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=3)

        # Симулируем крах прежнего процесса: claim получен, исход не разрешён.
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_analysis(row_id)
        assert claimed is True

        recovered = await pipeline.recover_interrupted()

        assert recovered == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.analysis_attempts == 1
        assert stored.analysis_error_code == PROCESS_INTERRUPTED_ERROR_CODE
    finally:
        await conn.close()


async def test_recover_interrupted_marks_terminal_when_attempts_exhausted(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=1)

        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_analysis(row_id)

        recovered = await pipeline.recover_interrupted()

        assert recovered == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"
    finally:
        await conn.close()


async def test_recover_interrupted_does_not_touch_processing_rows(db_path) -> None:
    """Ingestion-claim (`processing`) — другой конвейер, `recover_interrupted`
    analysis-воркера его не трогает (требование 2)."""
    conn = await connect(db_path)
    try:
        message = _message()
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source())
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(message)
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)  # received -> processing

        transport = FakeTransport([])
        pipeline = _pipeline(conn, transport)
        recovered = await pipeline.recover_interrupted()

        assert recovered == 0
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "processing"  # нетронуто
    finally:
        await conn.close()


# --- временные ошибки: возврат в очередь (requirement 6) --------------------


async def test_transient_connection_error_returns_to_pending_analysis(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([N8nConnectionError("unreachable")])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=3)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"  # ещё есть попытки
        assert stored.analysis_attempts == 1
        assert stored.analysis_error_code == "N8nConnectionError"
    finally:
        await conn.close()


async def test_transient_errors_exhausted_become_analysis_failed(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([N8nConnectionError("unreachable") for _ in range(3)])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=3)

        for _ in range(3):
            await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"
        assert stored.analysis_attempts == 3
    finally:
        await conn.close()


async def test_permanently_invalid_response_is_terminal_immediately(db_path) -> None:
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport(
            [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
        )
        pipeline = _pipeline(conn, transport, max_analysis_attempts=5)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"  # немедленно, не pending_analysis
        assert stored.analysis_error_code == "N8nResponseError"
        # ADR-0013: reason сохраняется, не теряется (Stage 8 регресс) —
        # уже безопасный, санитизированный текст, без входных значений.
        assert stored.analysis_error_detail == (
            "n8n analysis response invalid after retry: response body is not valid JSON"
        )
    finally:
        await conn.close()


# --- requirement 2: ingestion attempts/error_code НЕЗАВИСИМЫ от analysis ------


async def test_ingestion_and_analysis_attempts_columns_are_independent(db_path) -> None:
    """Ключевой регресс-тест требования 2: ingestion-retry (attempts/error_code)
    и analysis-retry (analysis_attempts/analysis_error_code) не должны
    смешиваться — даже когда ОБА конвейера реально сработали на одной строке."""
    conn = await connect(db_path)
    try:
        message = _message()
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source())
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(message)
            assert row_id is not None
            # Ingestion-retry: одна неудачная попытка downstream (транспортная,
            # НЕ связанная с анализом), прежде чем префильтр реально прошёл.
            await uow.messages.claim_for_processing(row_id)
            await uow.messages.mark_processing_failed(
                row_id, error_code="SimulatedIngestionError", max_attempts=5
            )
        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_processing(row_id)
            await uow.messages.mark_processing_succeeded(
                row_id,
                status="pending_analysis",
                prefilter_decision="analyze",
                prefilter_signals=["open_to_work"],
            )

        before = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert before is not None
        assert before.attempts == 1
        assert before.error_code == "SimulatedIngestionError"
        assert before.analysis_attempts == 0
        assert before.analysis_error_code is None

        # Analysis-retry: первая попытка анализа падает ПО ДРУГОЙ причине.
        transport = FakeTransport(
            [N8nConnectionError("unreachable"), TransportResponse(200, VALID_RESPONSE_BODY)]
        )
        pipeline = _pipeline(conn, transport, max_analysis_attempts=3)
        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())
        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        after = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert after is not None
        # Ingestion-колонки НЕ изменились аналитическим воркером:
        assert after.attempts == 1
        assert after.error_code == "SimulatedIngestionError"
        # Analysis-колонки изменились СВОИМ, независимым значением:
        assert after.analysis_attempts == 1
        assert after.analysis_error_code == "N8nConnectionError"
        assert after.status == "analysis_completed"
    finally:
        await conn.close()


# --- retention исключает analyzing (симметрично processing) -----------------


async def test_retention_does_not_purge_analyzing_row(db_path) -> None:
    conn = await connect(db_path)
    try:
        old_published = datetime(2020, 1, 1, tzinfo=UTC)
        message = _message(published_at=old_published)
        row_id = await _seed_pending_analysis(conn, message)
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_analysis(row_id)
        assert claimed is True

        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2026, 1, 1, tzinfo=UTC))
        assert purged == 0

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.original_text is not None
    finally:
        await conn.close()


# --- requirement 7: точное число HTTP-попыток, без перемножения retry -------


async def test_exact_http_calls_across_outer_attempts_no_multiplication(db_path) -> None:
    """Персистентная ошибка соединения не повторяется клиентом внутри — ровно
    один HTTP-вызов на один внешний (across-tick) attempt. За `max_analysis_
    attempts` внешних попыток — ровно столько же HTTP-вызовов, не больше
    (не перемножается на внутренний retry-бюджет клиента)."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        max_attempts = 4
        transport = FakeTransport([N8nConnectionError("unreachable") for _ in range(max_attempts)])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=max_attempts)

        for _ in range(max_attempts):
            await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        assert len(transport.calls) == max_attempts  # не max_attempts * inner-retry
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"
        assert stored.analysis_attempts == max_attempts

        # Ещё одна попытка после terminal-статуса не должна ничего сделать —
        # claim не пройдёт (status уже не pending_analysis).
        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())
        assert len(transport.calls) == max_attempts  # без изменений
    finally:
        await conn.close()


async def test_single_outer_attempt_upstream_retries_bounded_not_leaking_across_attempts(
    db_path,
) -> None:
    """Один внешний attempt с постоянными 5xx исчерпывает СВОЙ внутренний
    бюджет клиента (1 + max_upstream_retries), не больше — и этот bounded
    расход не влияет на счётчик внешних попыток сверх одного инкремента."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        max_upstream_retries = 2
        transport = FakeTransport([TransportResponse(503, b"")] * (1 + max_upstream_retries))
        pipeline = _pipeline(
            conn, transport, max_analysis_attempts=5, max_upstream_retries=max_upstream_retries
        )

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        assert len(transport.calls) == 1 + max_upstream_retries
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.analysis_attempts == 1  # ОДИН внешний attempt, не 3
        assert stored.analysis_error_code == "N8nUpstreamError"
    finally:
        await conn.close()


# --- hardening пункт 4: классификация 4xx на уровне строки ------------------


async def test_permanent_4xx_becomes_terminal_after_exactly_one_call(db_path) -> None:
    """Постоянный 4xx (вне {408, 425, 429}) — терминально сразу, ровно один
    HTTP-вызов, ни одного повтора ни на одном уровне."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(400, b"bad signature")])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=5)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        assert len(transport.calls) == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"
        assert stored.analysis_attempts == 1
        assert stored.analysis_error_code == "N8nClientError"
    finally:
        await conn.close()


async def test_retryable_4xx_429_returns_to_queue_exact_calls_no_multiplication(db_path) -> None:
    """429 — внешний retry через очередь (пункт 4); клиент не повторяет 4xx
    внутри себя, поэтому за N внешних попыток ровно N HTTP-вызовов."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        max_attempts = 3
        transport = FakeTransport([TransportResponse(429, b"") for _ in range(max_attempts)])
        pipeline = _pipeline(conn, transport, max_analysis_attempts=max_attempts)

        for _ in range(max_attempts):
            await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        assert len(transport.calls) == max_attempts  # не max_attempts * inner-retry
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"  # попытки исчерпаны
        assert stored.analysis_attempts == max_attempts
        assert stored.analysis_error_code == "N8nClientError"
    finally:
        await conn.close()


async def test_unknown_vacancy_id_costs_two_http_calls_but_one_outer_attempt(db_path) -> None:
    """Requirement 5/7: неизвестный `vacancy_id` получает ровно один
    response-retry ВНУТРИ клиента (2 HTTP-вызова за один вызов `analyze`), но
    это ОДИН внешний (across-tick) attempt — `analysis_attempts` растёт на 1,
    не на 2, никакого перемножения с внешним счётчиком."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        bad_body = json.dumps(
            {
                "message_class": "candidate",
                "candidate_confidence": 0.9,
                "language": "en",
                "candidate": None,
                "evidence": [],
                "vacancy_assessments": [
                    {
                        "vacancy_id": "never_sent",
                        "role_verdict": "exact",
                        "axes": {
                            "role": "match",
                            "must_have": "match",
                            "experience": "match",
                            "industry": "unknown",
                            "location": "unknown",
                            "language": "unknown",
                        },
                        "matched": [],
                        "conflicts": [],
                        "unknown": [],
                        "triggered_disqualifiers": [],
                    }
                ],
            }
        ).encode()
        transport = FakeTransport(
            [TransportResponse(200, bad_body), TransportResponse(200, bad_body)]
        )
        pipeline = _pipeline(conn, transport, max_analysis_attempts=5)

        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        assert len(transport.calls) == 2  # response-retry ВНУТРИ клиента
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "analysis_failed"
        assert stored.analysis_attempts == 1  # ОДИН внешний attempt, не 2
        assert stored.analysis_error_code == "N8nResponseError"
        assert stored.analysis_error_detail == (
            "n8n analysis response invalid after retry: "
            "AnalysisResponse.vacancy_assessments references a vacancy_id "
            "outside the sent set"
        )
    finally:
        await conn.close()


# --- run_pending_analysis_once: скан + пропуск непригодных строк -----------


async def test_run_pending_analysis_once_picks_up_only_pending_analysis_rows(db_path) -> None:
    conn = await connect(db_path)
    try:
        pending_message = _message(message_id=1)
        await _seed_pending_analysis(conn, pending_message)

        rejected_message = _message(message_id=2)
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(rejected_message)
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)
            await uow.messages.mark_processing_succeeded(row_id, status="prefilter_rejected")

        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        pipeline = _pipeline(conn, transport)

        attempted = await run_pending_analysis_once(pipeline, conn)

        assert attempted == 1
        assert len(transport.calls) == 1
        pending_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert pending_stored is not None
        assert pending_stored.status == "analysis_completed"
        rejected_stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 2)
        assert rejected_stored is not None
        assert rejected_stored.status == "prefilter_rejected"  # нетронуто
    finally:
        await conn.close()


async def test_run_pending_analysis_once_skips_row_without_saved_prefilter_result(db_path) -> None:
    """Requirement 4, оборонительный случай: строка без сохранённого
    `prefilter_decision` (не ожидается на нормальном пути) — пропускается, не
    падает и не выдумывает результат префильтра заново."""
    conn = await connect(db_path)
    try:
        message = _message()
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source())
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(message)
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)
            # status=pending_analysis, но БЕЗ prefilter_decision/signals —
            # искусственно, для проверки оборонительной ветки.
            await uow.messages.mark_processing_succeeded(row_id, status="pending_analysis")

        transport = FakeTransport([])
        pipeline = _pipeline(conn, transport)

        attempted = await run_pending_analysis_once(pipeline, conn)

        assert attempted == 0
        assert transport.calls == []
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"  # не тронуто, не упало
    finally:
        await conn.close()


# --- ADR-0014: справедливый round-robin вместо глобального FIFO ------------


async def _backdate(conn, row_id: int, created_at: str) -> None:
    """Прямой SQL — единственный способ задать `created_at` детерминированно
    в тесте: у `record()`/репозиториев нет параметра для этого (колонка
    всегда `datetime('now')`), тот же принцип, что и остальные прямые SQL в
    тестах этого файла — только там, где нет пути через репозиторий."""
    await conn.execute(
        "UPDATE processed_messages SET created_at = ? WHERE id = ?", (created_at, row_id)
    )
    await conn.commit()


async def test_list_analysis_retryable_does_not_starve_a_fresh_source_behind_a_backlog(
    db_path,
) -> None:
    """ADR-0014: до фикса эта проверка падала — источник `s1` с большим
    бэклогом СТАРЫХ строк монополизировал все `limit` слотов чистого
    `ORDER BY created_at`, и свежая строка `s2` (глобально моложе всех строк
    `s1`) не попадала в маленький батч вообще, хотя она новее и должна
    получить свой шанс наравне с `s1`."""
    conn = await connect(db_path)
    try:
        backlog_ids = []
        for i in range(5):
            message = _message(source_id="s1", chat_id=1000, message_id=i + 1)
            row_id = await _seed_pending_analysis(conn, message)
            await _backdate(conn, row_id, f"2026-01-01T00:00:0{i}")
            backlog_ids.append(row_id)

        fresh_message = _message(source_id="s2", chat_id=2000, message_id=1)
        fresh_id = await _seed_pending_analysis(conn, fresh_message)
        await _backdate(conn, fresh_id, "2026-01-01T00:00:10")  # моложе всех s1

        small_batch = await ProcessedMessageRepository(conn).list_analysis_retryable(
            max_attempts=5, limit=2
        )
        assert {row.id for row in small_batch} == {backlog_ids[0], fresh_id}

        full_batch = await ProcessedMessageRepository(conn).list_analysis_retryable(
            max_attempts=5, limit=10
        )
        assert {row.id for row in full_batch} == {*backlog_ids, fresh_id}  # набор не теряется
    finally:
        await conn.close()


async def test_list_analysis_retryable_degrades_to_plain_fifo_with_one_source(db_path) -> None:
    """С единственным активным источником round-robin вырождается в прежний
    чистый FIFO — поведение при типичном сегодняшнем профиле нагрузки не
    меняется (ADR-0014 «Последствия»)."""
    conn = await connect(db_path)
    try:
        ids = []
        for i in range(3):
            message = _message(source_id="s1", chat_id=1000, message_id=i + 1)
            row_id = await _seed_pending_analysis(conn, message)
            ids.append(row_id)
        # Бэкдейтим НЕ по порядку вставки, чтобы порядок результата зависел
        # только от `created_at`, а не совпадал с порядком insert случайно.
        await _backdate(conn, ids[0], "2026-01-01T00:00:02")
        await _backdate(conn, ids[1], "2026-01-01T00:00:00")
        await _backdate(conn, ids[2], "2026-01-01T00:00:01")

        batch = await ProcessedMessageRepository(conn).list_analysis_retryable(
            max_attempts=5, limit=10
        )
        assert [row.id for row in batch] == [ids[1], ids[2], ids[0]]  # по возрастанию created_at
    finally:
        await conn.close()


async def test_run_pending_analysis_once_picks_fresh_source_over_backlogged_one(db_path) -> None:
    """Тот же сценарий, что репозиторный тест выше, но через реальный
    вызывающий путь (`run_pending_analysis_once`/`batch_size`) — подтверждает,
    что фикс действительно подключён, а не только в изолированном методе
    репозитория."""
    conn = await connect(db_path)
    try:
        for i in range(5):
            message = _message(source_id="s1", chat_id=1000, message_id=i + 1)
            row_id = await _seed_pending_analysis(conn, message)
            await _backdate(conn, row_id, f"2026-01-01T00:00:0{i}")

        fresh_message = _message(source_id="s2", chat_id=2000, message_id=1)
        fresh_id = await _seed_pending_analysis(conn, fresh_message)
        await _backdate(conn, fresh_id, "2026-01-01T00:00:10")

        # limit=2, не 1: с одним слотом глобально самый старый ряд (s1[0])
        # законно выигрывает и без фикса — round-robin гарантирует место
        # ДРУГОМУ источнику начиная со второго слота, не переупорядочивает
        # единственный слот. Без фикса оба слота ушли бы двум старейшим
        # строкам s1, а s2 не попала бы в батч вообще.
        transport = FakeTransport(
            [
                TransportResponse(200, VALID_RESPONSE_BODY),
                TransportResponse(200, VALID_RESPONSE_BODY),
            ]
        )
        pipeline = _pipeline(conn, transport)

        attempted = await run_pending_analysis_once(pipeline, conn, batch_size=2)

        assert attempted == 2
        fresh_stored = await ProcessedMessageRepository(conn).get_by_key(2000, 1)
        assert fresh_stored is not None
        assert fresh_stored.status == "analysis_completed"  # не застряло за бэклогом s1
    finally:
        await conn.close()


# --- run_analysis_worker / AnalysisWorkerHandle (composition root, bootstrap.py) --


class FakeSleep:
    """Замена `asyncio.sleep`: не ждёт по-настоящему, блокируется на своём
    `Event` до явного `advance()` — тот же приём, что `tests/integration/
    test_ingestion.py::FakeSleep`, продублирован здесь по той же причине, что
    и остальные локальные фейки этого файла (нет общего `conftest.py`,
    `PROJECT_RULES` не заводит его ради одного маленького хелпера)."""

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


async def _wait_until(predicate: Callable[[], bool], *, description: str) -> None:
    # aiosqlite ведёт отдельный OS-поток для самой SQLite-операции —
    # `asyncio.sleep(0)` уступает только готовым callback'ам ЭТОГО event
    # loop'а и не гарантирует ОС-квант времени фоновому потоку в течение всех
    # 2000 итераций (под ограниченным CPU это давало реальные обрывы). Тот же
    # приём, что уже в test_bootstrap.py/test_e2e_pipeline.py/
    # test_secret_boundaries.py.
    for _ in range(2000):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"не дождались: {description}")


def _worker_handler(transport: FakeTransport) -> AnalysisHandler:
    client = N8nAnalysisClient(
        transport=transport,  # type: ignore[arg-type]
        analysis_url=URL,
        hmac_secret=SECRET,
        sleep=_no_sleep,
        jitter=lambda: 1.0,
    )
    return make_analysis_downstream(
        client, sources=[_source()], vacancies=[VacancyConfig(id="v1", title="V1", active=True)]
    )


async def test_run_analysis_worker_processes_pending_row_before_first_sleep(db_path) -> None:
    """Первый проход `run_pending_analysis_once` выполняется ДО первого
    `sleep` (симметрично `_run_periodic_maintenance` в `services.ingestion`) —
    уже готовая строка не ждёт полный `interval_seconds`, прежде чем воркер
    её подхватит."""
    conn = await connect(db_path)
    try:
        message = _message()
        await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        sleep = FakeSleep()

        handle = await run_analysis_worker(
            coordinator=WriteCoordinator(conn),
            handler=_worker_handler(transport),
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        try:
            await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
            assert sleep.calls == [60.0]
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
            assert stored is not None
            assert stored.status == "analysis_completed"
        finally:
            await handle.shutdown()
    finally:
        await conn.close()


async def test_run_analysis_worker_recovers_interrupted_rows_and_retries_them_same_tick(
    db_path,
) -> None:
    """`run_analysis_worker` вызывает `AnalysisPipeline.recover_interrupted()`
    ДО того, как заводит периодическую задачу (требование 4 задачи —
    «startup recovery → запуск задач»): строка, оставшаяся `analyzing` от
    прерванного процесса, возвращается в `pending_analysis` и подхватывается
    тем же самым первым тиком, а не следующим циклом."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_analysis(row_id)
            assert claimed  # строка теперь "analyzing" — как после краха процесса

        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        sleep = FakeSleep()

        handle = await run_analysis_worker(
            coordinator=WriteCoordinator(conn),
            handler=_worker_handler(transport),
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        try:
            await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
            assert len(transport.calls) == 1  # реально подхвачена и отправлена в этот же тик
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
            assert stored is not None
            assert stored.status == "analysis_completed"
        finally:
            await handle.shutdown()
    finally:
        await conn.close()


async def test_analysis_worker_handle_shutdown_cancels_the_periodic_task(db_path) -> None:
    conn = await connect(db_path)
    try:
        transport = FakeTransport([])
        sleep = FakeSleep()

        handle = await run_analysis_worker(
            coordinator=WriteCoordinator(conn),
            handler=_worker_handler(transport),
            conn=conn,
            interval_seconds=60.0,
            sleep=sleep,
        )
        await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик до shutdown")

        await handle.shutdown()

        assert handle.task.cancelled()
    finally:
        await conn.close()


async def test_analysis_worker_handle_shutdown_propagates_unexpected_loop_exception(
    db_path,
) -> None:
    """Если периодический проход реально упал (не отменой) — `shutdown()` не
    проглатывает эту ошибку молча, симметрично `services.ingestion.
    IngestionHandle.shutdown()`."""
    conn = await connect(db_path)
    try:

        async def _boom_sleep(_seconds: float) -> None:
            raise RuntimeError("boom")

        transport = FakeTransport([])

        handle = await run_analysis_worker(
            coordinator=WriteCoordinator(conn),
            handler=_worker_handler(transport),
            conn=conn,
            interval_seconds=60.0,
            sleep=_boom_sleep,
        )
        await _wait_until(lambda: handle.task.done(), description="задача упала")

        with pytest.raises(RuntimeError, match="boom"):
            await handle.shutdown()
    finally:
        await conn.close()


# --- ADR-0013: recovery для analysis_failed (scripts/analysis_failed_recovery.py) --


async def test_requeue_analysis_failed_allows_explicit_manual_resend(db_path) -> None:
    """Симметрично `requeue_dry_run` (test_report_worker.py): единственный
    путь вернуть `analysis_failed` строку в очередь — явный ручной requeue.
    До ADR-0013 такого пути не было вообще (Stage 8: семь реальных сообщений
    остались в `analysis_failed` без возможности повторить анализ)."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        bad_transport = FakeTransport(
            [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
        )
        pipeline = _pipeline(conn, bad_transport, max_analysis_attempts=5)
        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "analysis_failed"

        requeued = await ProcessedMessageRepository(conn).requeue_analysis_failed(row_id)
        assert requeued is True
        after_requeue = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert after_requeue is not None
        assert after_requeue.status == "pending_analysis"

        good_transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        retry_pipeline = _pipeline(conn, good_transport, max_analysis_attempts=5)
        await retry_pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        final = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert final is not None
        assert final.status == "analysis_completed"
    finally:
        await conn.close()


async def test_requeue_analysis_failed_is_false_for_row_not_in_failed_status(db_path) -> None:
    """Безопасный no-op: requeue для строки не в `analysis_failed` (например,
    ещё `pending_analysis`) не переводит её никуда и возвращает `False`."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)

        requeued = await ProcessedMessageRepository(conn).requeue_analysis_failed(row_id)

        assert requeued is False
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, row_id)
        assert stored is not None
        assert stored.status == "pending_analysis"  # нетронуто
    finally:
        await conn.close()


async def test_list_analysis_failed_returns_error_code_and_detail(db_path) -> None:
    """`list_analysis_failed` — координаты сообщения + причина сбоя
    (`error_code`/`error_detail`, оба уже безопасны для показа, ADR-0013),
    старые сначала."""
    conn = await connect(db_path)
    try:
        message = _message()
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport(
            [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
        )
        pipeline = _pipeline(conn, transport, max_analysis_attempts=5)
        await pipeline.attempt_analysis(row_id, message, _prefilter_from_seed())

        rows = await ProcessedMessageRepository(conn).list_analysis_failed()

        assert len(rows) == 1
        row = rows[0]
        assert row.id == row_id
        assert row.chat_id == CHAT_ID
        assert row.error_code == "N8nResponseError"
        assert row.error_detail == (
            "n8n analysis response invalid after retry: response body is not valid JSON"
        )
        assert row.analysis_attempts == 1
    finally:
        await conn.close()
