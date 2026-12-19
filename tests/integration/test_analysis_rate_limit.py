"""`AnalysisPipeline` rate-limit gate (`MAX_ANALYSES_PER_DAY`/
`MAX_ANALYSES_PER_SOURCE_PER_HOUR`, fix перед Phase 10, 2026-07-22,
`migrations/013_analysis_rate_limits.sql`, `docs/COST_MODEL.md §6`).

Всё против временной SQLite (`tmp_path`, `migrate()`) и `N8nAnalysisClient` с
`FakeTransport` — ни реального n8n workflow, ни DeepSeek, ни сети
(симметрично `tests/integration/test_analysis_worker.py`, которого этот файл
намеренно НЕ импортирует — нет общего `conftest.py`, тот же приём
дублирования маленьких локальных фикстур, что уже объясняет докстринг
`test_analysis_worker.py::FakeSleep`).
"""

from __future__ import annotations

import asyncio
import json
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
from candidate_parser.integrations.n8n_client import N8nAnalysisClient
from candidate_parser.integrations.transport import TransportResponse
from candidate_parser.services.analysis_downstream import make_analysis_downstream
from candidate_parser.services.analysis_worker import (
    RATE_LIMIT_DAILY_EVENT,
    RATE_LIMIT_SOURCE_HOURLY_EVENT,
    AnalysisPipeline,
)
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

CHAT_ID_A = 1000
CHAT_ID_B = 2000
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


def _source(source_id: str, *, chat_id: int) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        name=f"Source {source_id}",
        telegram_chat_id=chat_id,
        enabled=True,
        languages=[LanguageCode.EN],
    )


def _message(*, source_id: str, chat_id: int, message_id: int) -> SourceMessage:
    return SourceMessage(
        source_id=source_id,
        chat_id=chat_id,
        message_id=message_id,
        text="Open to work, Python developer",
        published_at=datetime(2026, 7, 22, tzinfo=UTC),
        author=AuthorMetadata(telegram_user_id=message_id, username="john"),
    )


async def _seed_pending_analysis(conn, message: SourceMessage) -> int:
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
            prefilter_decision="analyze",
            prefilter_signals=["open_to_work"],
        )
    return row_id


def _prefilter() -> PrefilterResult:
    return PrefilterResult(decision=PrefilterDecision.ANALYZE, signals=["open_to_work"])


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
    sources: list[SourceConfig],
    max_analyses_per_day: int | None = None,
    max_analyses_per_source_per_hour: int | None = None,
    now: datetime,
) -> AnalysisPipeline:
    client = N8nAnalysisClient(
        transport=transport,  # type: ignore[arg-type]
        analysis_url=URL,
        hmac_secret=SECRET,
        sleep=_no_sleep,
        jitter=lambda: 1.0,
    )
    handler = make_analysis_downstream(
        client, sources=sources, vacancies=[VacancyConfig(id="v1", title="V1", active=True)]
    )
    return AnalysisPipeline(
        coordinator=WriteCoordinator(conn),
        handler=handler,
        max_analyses_per_day=max_analyses_per_day,
        max_analyses_per_source_per_hour=max_analyses_per_source_per_hour,
        now=lambda: now,
    )


# --- дневной лимит -----------------------------------------------------------


async def test_daily_limit_blocks_further_analysis_no_http_call(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message1 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message2 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=2)
        row1 = await _seed_pending_analysis(conn, message1)
        row2 = await _seed_pending_analysis(conn, message2)

        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_day=1, now=now
        )

        await pipeline.attempt_analysis(row1, message1, _prefilter())
        await pipeline.attempt_analysis(row2, message2, _prefilter())

        assert len(transport.calls) == 1  # второе сообщение НЕ дошло до n8n/DeepSeek

        stored1 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 1)
        assert stored1 is not None
        assert stored1.status == "analysis_completed"

        stored2 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 2)
        assert stored2 is not None
        assert stored2.status == "pending_analysis"  # не потеряно
        assert stored2.analysis_attempts == 0  # не ошибка, не потраченная попытка
        assert stored2.analysis_error_code is None
    finally:
        await conn.close()


async def test_daily_limit_writes_system_event(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(conn, transport, sources=[source_a], max_analyses_per_day=1, now=now)
        # Дневной бюджет уже исчерпан заранее (симулирует предыдущие проходы).
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_daily_count("2026-07-22")
            await uow.rate_limits.increment_daily("2026-07-22")

        await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert transport.calls == []
        cur = await conn.execute(
            "SELECT event_type, payload_json FROM system_events WHERE event_type = ?",
            (RATE_LIMIT_DAILY_EVENT,),
        )
        row = await cur.fetchone()
        assert row is not None
        payload = json.loads(row[1])
        assert payload == {"window": "2026-07-22", "limit": 1, "count": 1}
    finally:
        await conn.close()


# --- часовой лимит на источник ------------------------------------------------


async def test_source_hourly_limit_blocks_one_source_not_another(db_path) -> None:
    """Requirement: часовой лимит — НА ИСТОЧНИК, не глобальный — второй,
    ещё не исчерпавший свой час источник обрабатывается как обычно."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        source_b = _source("s_b", chat_id=CHAT_ID_B)
        message_a1 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message_a2 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=2)
        message_b1 = _message(source_id="s_b", chat_id=CHAT_ID_B, message_id=1)
        row_a1 = await _seed_pending_analysis(conn, message_a1)
        row_a2 = await _seed_pending_analysis(conn, message_a2)
        row_b1 = await _seed_pending_analysis(conn, message_b1)

        transport = FakeTransport(
            [
                TransportResponse(200, VALID_RESPONSE_BODY),
                TransportResponse(200, VALID_RESPONSE_BODY),
            ]
        )
        now = datetime(2026, 7, 22, 12, 30, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn,
            transport,
            sources=[source_a, source_b],
            max_analyses_per_source_per_hour=1,
            now=now,
        )

        await pipeline.attempt_analysis(row_a1, message_a1, _prefilter())  # s_a час исчерпан
        await pipeline.attempt_analysis(row_a2, message_a2, _prefilter())  # заблокировано
        await pipeline.attempt_analysis(row_b1, message_b1, _prefilter())  # s_b — свой бюджет

        assert len(transport.calls) == 2  # a1 и b1, НЕ a2

        stored_a1 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 1)
        assert stored_a1 is not None
        assert stored_a1.status == "analysis_completed"

        stored_a2 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 2)
        assert stored_a2 is not None
        assert stored_a2.status == "pending_analysis"

        stored_b1 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_B, 1)
        assert stored_b1 is not None
        assert stored_b1.status == "analysis_completed"
    finally:
        await conn.close()


async def test_source_hourly_limit_writes_system_event_with_source_id(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_source_per_hour=1, now=now
        )
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_source_hourly_count("s_a", "2026-07-22T12")
            await uow.rate_limits.increment_source_hourly("s_a", "2026-07-22T12")

        await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert transport.calls == []
        cur = await conn.execute(
            "SELECT payload_json FROM system_events WHERE event_type = ?",
            (RATE_LIMIT_SOURCE_HOURLY_EVENT,),
        )
        row = await cur.fetchone()
        assert row is not None
        payload = json.loads(row[0])
        assert payload == {"window": "2026-07-22T12", "source_id": "s_a", "limit": 1, "count": 1}
    finally:
        await conn.close()


# --- дневной лимит проверяется первым, без частичного расхода ----------------


async def test_daily_block_does_not_consume_source_hourly_budget(db_path) -> None:
    """И дневной, и часовой лимиты сработали бы (оба = 0 запаса), но
    ЗАБЛОКИРОВАН дневной первым — часовой-на-источник счётчик НЕ должен
    инкрементироваться впустую (иначе один исчерпанный дневной лимит тихо
    съедал бы и часовой бюджет источника без единого реального вызова)."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn,
            transport,
            sources=[source_a],
            max_analyses_per_day=1,
            max_analyses_per_source_per_hour=1,
            now=now,
        )
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_daily_count("2026-07-22")
            await uow.rate_limits.increment_daily("2026-07-22")  # дневной уже на лимите

        await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert transport.calls == []
        async with UnitOfWork(conn) as uow:
            hourly_count = await uow.rate_limits.get_source_hourly_count("s_a", "2026-07-22T12")
        assert hourly_count == 0  # НЕ тронут — заблокировано раньше, на дневном
    finally:
        await conn.close()


# --- граничные значения окна (requirement задачи) -----------------------------


async def test_exactly_at_limit_allows_up_to_n_then_blocks_nth_plus_one(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        rows = []
        for i in range(1, 4):
            message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=i)
            row_id = await _seed_pending_analysis(conn, message)
            rows.append((row_id, message))

        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY) for _ in range(2)])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_day=2, now=now
        )

        for row_id, message in rows:
            await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert len(transport.calls) == 2  # ровно лимит, не 1 и не 3
        for i in (1, 2):
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, i)
            assert stored is not None
            assert stored.status == "analysis_completed"
        stored3 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 3)
        assert stored3 is not None
        assert stored3.status == "pending_analysis"
    finally:
        await conn.close()


async def test_hour_boundary_rollover_resets_source_budget(db_path) -> None:
    """13:59:59 и 14:00:00 — разные часовые окна (`window_hour` — календарный
    час, не скользящий): источник, исчерпавший бюджет в 13-м часу, снова
    доступен ровно с 14:00:00, без ожидания «полного часа» от первого вызова."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message1 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message2 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=2)
        row1 = await _seed_pending_analysis(conn, message1)
        row2 = await _seed_pending_analysis(conn, message2)

        transport = FakeTransport(
            [
                TransportResponse(200, VALID_RESPONSE_BODY),
                TransportResponse(200, VALID_RESPONSE_BODY),
            ]
        )
        just_before = datetime(2026, 7, 22, 13, 59, 59, tzinfo=UTC)
        just_after = datetime(2026, 7, 22, 14, 0, 0, tzinfo=UTC)

        pipeline_before = _pipeline(
            conn,
            transport,
            sources=[source_a],
            max_analyses_per_source_per_hour=1,
            now=just_before,
        )
        await pipeline_before.attempt_analysis(row1, message1, _prefilter())

        # "Рестарт" тика с новым now — новый WriteCoordinator/AnalysisPipeline,
        # тот же conn/базу (симметрично тому, как реальный периодический
        # воркер просто вызывает attempt_analysis снова на следующем тике).
        pipeline_after = _pipeline(
            conn,
            transport,
            sources=[source_a],
            max_analyses_per_source_per_hour=1,
            now=just_after,
        )
        await pipeline_after.attempt_analysis(row2, message2, _prefilter())

        assert len(transport.calls) == 2  # оба прошли — разные часовые окна
        for i in (1, 2):
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, i)
            assert stored is not None
            assert stored.status == "analysis_completed"
    finally:
        await conn.close()


async def test_day_boundary_rollover_resets_daily_budget(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message1 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message2 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=2)
        row1 = await _seed_pending_analysis(conn, message1)
        row2 = await _seed_pending_analysis(conn, message2)

        transport = FakeTransport(
            [
                TransportResponse(200, VALID_RESPONSE_BODY),
                TransportResponse(200, VALID_RESPONSE_BODY),
            ]
        )
        end_of_day = datetime(2026, 7, 22, 23, 59, 59, tzinfo=UTC)
        next_day = datetime(2026, 7, 23, 0, 0, 0, tzinfo=UTC)

        pipeline_day1 = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_day=1, now=end_of_day
        )
        await pipeline_day1.attempt_analysis(row1, message1, _prefilter())

        pipeline_day2 = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_day=1, now=next_day
        )
        await pipeline_day2.attempt_analysis(row2, message2, _prefilter())

        assert len(transport.calls) == 2
    finally:
        await conn.close()


# --- устойчивость к рестарту (счётчик — обычная SQLite-строка) ---------------


async def test_counter_survives_pipeline_recreation_same_connection(db_path) -> None:
    """Симулирует рестарт процесса: новый `AnalysisPipeline` (новый
    `WriteCoordinator`) на ТОЙ ЖЕ базе видит уже потраченный бюджет — счётчик
    не сбрасывается конструктором/процессом, только сменой календарного окна."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message1 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message2 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=2)
        row1 = await _seed_pending_analysis(conn, message1)
        row2 = await _seed_pending_analysis(conn, message2)
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)

        transport1 = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        pipeline1 = _pipeline(
            conn, transport1, sources=[source_a], max_analyses_per_day=1, now=now
        )
        await pipeline1.attempt_analysis(row1, message1, _prefilter())
        assert len(transport1.calls) == 1

        # "Рестарт": новый pipeline/coordinator, то же соединение к той же базе.
        transport2 = FakeTransport([])
        pipeline2 = _pipeline(
            conn, transport2, sources=[source_a], max_analyses_per_day=1, now=now
        )
        await pipeline2.attempt_analysis(row2, message2, _prefilter())

        assert transport2.calls == []  # бюджет уже потрачен ДО "рестарта"
        stored2 = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 2)
        assert stored2 is not None
        assert stored2.status == "pending_analysis"
    finally:
        await conn.close()


# --- конкурентность (requirement задачи) --------------------------------------


async def test_concurrent_attempts_do_not_exceed_daily_limit(db_path) -> None:
    """N строк, лимит=1, все попытки конкурентно — ровно один реальный
    HTTP-вызов, независимо от порядка гонки (WriteCoordinator сериализует)."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        rows = []
        for i in range(1, 6):
            message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=i)
            row_id = await _seed_pending_analysis(conn, message)
            rows.append((row_id, message))

        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_day=1, now=now
        )

        await asyncio.gather(
            *[pipeline.attempt_analysis(row_id, message, _prefilter()) for row_id, message in rows]
        )

        assert len(transport.calls) == 1  # НЕ 5 — лимит удержался под конкуренцией
        completed = 0
        for i in range(1, 6):
            stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, i)
            assert stored is not None
            if stored.status == "analysis_completed":
                completed += 1
            else:
                assert stored.status == "pending_analysis"
        assert completed == 1
    finally:
        await conn.close()


# --- лимит отключён (None, дефолт конструктора) — не создаёт/не трогает счётчики --


async def test_no_limit_configured_does_not_touch_counter_tables(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(conn, transport, sources=[source_a], now=now)  # оба лимита None

        await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert len(transport.calls) == 1
        cur = await conn.execute("SELECT COUNT(*) FROM analysis_rate_daily_counter")
        row = await cur.fetchone()
        assert row is not None
        assert row[0] == 0
        cur = await conn.execute("SELECT COUNT(*) FROM analysis_rate_source_hourly_counter")
        row = await cur.fetchone()
        assert row is not None
        assert row[0] == 0
    finally:
        await conn.close()


# --- дедуп system_events (исправлено 2026-07-22, ревью перед коммитом) -------
#
# Заблокированное сообщение остаётся `pending_analysis` и рассматривается
# заново каждым проходом `run_pending_analysis_once` — без дедупа это писало
# бы одно и то же событие на каждый такой проход, не ограниченный рост.


async def _event_count(conn, event_type: str) -> int:
    cur = await conn.execute(
        "SELECT COUNT(*) FROM system_events WHERE event_type = ?", (event_type,)
    )
    row = await cur.fetchone()
    assert row is not None
    return int(row[0])


async def test_100_repeated_daily_blocks_write_exactly_one_event(db_path) -> None:
    """Симулирует 100 проходов периодического воркера над ОДНИМ и тем же
    зависшим сообщением после исчерпания дневного лимита — ровно одно
    daily-событие, не 100."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(conn, transport, sources=[source_a], max_analyses_per_day=1, now=now)
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_daily_count("2026-07-22")
            await uow.rate_limits.increment_daily("2026-07-22")  # дневной уже на лимите

        for _ in range(100):
            await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert transport.calls == []
        assert await _event_count(conn, RATE_LIMIT_DAILY_EVENT) == 1

        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID_A, 1)
        assert stored is not None
        assert stored.status == "pending_analysis"
        assert stored.analysis_attempts == 0
        assert stored.analysis_error_code is None
    finally:
        await conn.close()


async def test_repeated_source_hourly_blocks_write_exactly_one_event(db_path) -> None:
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_source_per_hour=1, now=now
        )
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_source_hourly_count("s_a", "2026-07-22T12")
            await uow.rate_limits.increment_source_hourly("s_a", "2026-07-22T12")

        for _ in range(20):
            await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert transport.calls == []
        assert await _event_count(conn, RATE_LIMIT_SOURCE_HOURLY_EVENT) == 1
    finally:
        await conn.close()


async def test_different_sources_write_separate_hourly_events(db_path) -> None:
    """Requirement: разные источники — разные окна `(source_id, window_hour)`
    → разные строки `event_logged`, каждая пишет СВОЁ событие."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        source_b = _source("s_b", chat_id=CHAT_ID_B)
        message_a = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message_b = _message(source_id="s_b", chat_id=CHAT_ID_B, message_id=1)
        row_a = await _seed_pending_analysis(conn, message_a)
        row_b = await _seed_pending_analysis(conn, message_b)
        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(
            conn,
            transport,
            sources=[source_a, source_b],
            max_analyses_per_source_per_hour=1,
            now=now,
        )
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_source_hourly_count("s_a", "2026-07-22T12")
            await uow.rate_limits.increment_source_hourly("s_a", "2026-07-22T12")
            await uow.rate_limits.get_source_hourly_count("s_b", "2026-07-22T12")
            await uow.rate_limits.increment_source_hourly("s_b", "2026-07-22T12")

        for _ in range(5):
            await pipeline.attempt_analysis(row_a, message_a, _prefilter())
            await pipeline.attempt_analysis(row_b, message_b, _prefilter())

        assert await _event_count(conn, RATE_LIMIT_SOURCE_HOURLY_EVENT) == 2
        cur = await conn.execute(
            "SELECT payload_json FROM system_events "
            "WHERE event_type = ? ORDER BY id",
            (RATE_LIMIT_SOURCE_HOURLY_EVENT,),
        )
        rows = await cur.fetchall()
        source_ids = {json.loads(r[0])["source_id"] for r in rows}
        assert source_ids == {"s_a", "s_b"}
    finally:
        await conn.close()


async def test_next_utc_window_allows_a_new_event(db_path) -> None:
    """Requirement: следующее календарное окно — новая строка счётчика
    (`event_logged=0`), значит новое событие снова разрешено, если источник
    и в этом окне окажется заблокирован."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message1 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        message2 = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=2)
        row1 = await _seed_pending_analysis(conn, message1)
        row2 = await _seed_pending_analysis(conn, message2)
        transport = FakeTransport([])

        hour_12 = datetime(2026, 7, 22, 12, 30, 0, tzinfo=UTC)
        pipeline_12 = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_source_per_hour=1, now=hour_12
        )
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_source_hourly_count("s_a", "2026-07-22T12")
            await uow.rate_limits.increment_source_hourly("s_a", "2026-07-22T12")
        await pipeline_12.attempt_analysis(row1, message1, _prefilter())
        assert await _event_count(conn, RATE_LIMIT_SOURCE_HOURLY_EVENT) == 1

        # Новый час — новое окно, тот же источник, снова "уже на лимите".
        hour_13 = datetime(2026, 7, 22, 13, 0, 0, tzinfo=UTC)
        pipeline_13 = _pipeline(
            conn, transport, sources=[source_a], max_analyses_per_source_per_hour=1, now=hour_13
        )
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_source_hourly_count("s_a", "2026-07-22T13")
            await uow.rate_limits.increment_source_hourly("s_a", "2026-07-22T13")
        await pipeline_13.attempt_analysis(row2, message2, _prefilter())

        # Новое окно (13-й час) даёт своё событие — итого два, не одно.
        assert await _event_count(conn, RATE_LIMIT_SOURCE_HOURLY_EVENT) == 2
    finally:
        await conn.close()


async def test_now_is_captured_exactly_once_per_attempt(db_path) -> None:
    """Requirement 5 задачи: `now()` фиксируется РОВНО один раз на попытку —
    если бы `_consume_rate_limit` вызывал `self._now()` больше одного раза,
    переход часов/суток МЕЖДУ вызовами внутри одной попытки мог бы дать
    несовместимые `window_date`/`window_hour`. Здесь проверяется прямо: `now`
    считает свои вызовы, ровно один вызов на один `attempt_analysis`."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=1)
        row_id = await _seed_pending_analysis(conn, message)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])

        calls: list[int] = []

        def _counting_now() -> datetime:
            calls.append(1)
            return datetime(2026, 7, 22, 23, 59, 59, tzinfo=UTC)

        client = N8nAnalysisClient(
            transport=transport,  # type: ignore[arg-type]
            analysis_url=URL,
            hmac_secret=SECRET,
            sleep=_no_sleep,
            jitter=lambda: 1.0,
        )
        handler = make_analysis_downstream(
            client, sources=[source_a], vacancies=[VacancyConfig(id="v1", title="V1", active=True)]
        )
        pipeline = AnalysisPipeline(
            coordinator=WriteCoordinator(conn),
            handler=handler,
            max_analyses_per_day=100,
            max_analyses_per_source_per_hour=100,
            now=_counting_now,
        )

        await pipeline.attempt_analysis(row_id, message, _prefilter())

        assert len(calls) == 1  # РОВНО один вызов self._now() за попытку
    finally:
        await conn.close()


async def test_concurrent_blocked_attempts_write_exactly_one_event(db_path) -> None:
    """Конкурентность (requirement 7) применительно к дедупу событий: N
    конкурентных попыток над одной уже заблокированной строкой — ровно одно
    событие, `WriteCoordinator` сериализует guarded `UPDATE` `event_logged`."""
    conn = await connect(db_path)
    try:
        source_a = _source("s_a", chat_id=CHAT_ID_A)
        rows = []
        for i in range(1, 6):
            message = _message(source_id="s_a", chat_id=CHAT_ID_A, message_id=i)
            row_id = await _seed_pending_analysis(conn, message)
            rows.append((row_id, message))

        transport = FakeTransport([])
        now = datetime(2026, 7, 22, 12, 0, 0, tzinfo=UTC)
        pipeline = _pipeline(conn, transport, sources=[source_a], max_analyses_per_day=1, now=now)
        async with UnitOfWork(conn) as uow:
            await uow.rate_limits.get_daily_count("2026-07-22")
            await uow.rate_limits.increment_daily("2026-07-22")  # уже на лимите

        await asyncio.gather(
            *[pipeline.attempt_analysis(row_id, message, _prefilter()) for row_id, message in rows]
        )

        assert transport.calls == []
        assert await _event_count(conn, RATE_LIMIT_DAILY_EVENT) == 1
        for _, message in rows:
            stored = await ProcessedMessageRepository(conn).get_by_key(
                CHAT_ID_A, message.message_id
            )
            assert stored is not None
            assert stored.status == "pending_analysis"
    finally:
        await conn.close()
