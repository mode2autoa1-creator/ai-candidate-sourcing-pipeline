"""`WriteCoordinator`: единая сериализация записи между `IngestionPipeline` и
`AnalysisPipeline` на одном `aiosqlite.Connection` (Phase 5, hardening-шаг,
пункты 1/2 задачи).

Оба конвейера — независимые state machines над одной таблицей
`processed_messages`; при совместном запуске на одном соединении оба обязаны
получать ОДИН и тот же `WriteCoordinator` (см. докстринги `ingestion.py`/
`analysis_worker.py`). Этот файл — единственное место, где оба pipeline
реально работают вместе против общего соединения; `test_ingestion.py` и
`test_analysis_worker.py` тестируют каждый конвейер в изоляции (каждый со
своим координатором, без требования делить его с другим конвейером).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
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
from candidate_parser.services.analysis_worker import AnalysisPipeline
from candidate_parser.services.ingestion import DownstreamOutcome, IngestionPipeline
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

VALID_RESPONSE_BODY = json.dumps(
    {
        "message_class": "candidate",
        "candidate_confidence": 0.9,
        "language": "en",
        "candidate": None,
        "evidence": [],
        "vacancy_assessments": [],
    }
).encode()


class TrackingCoordinator(WriteCoordinator):
    """`WriteCoordinator`, считающий одновременно открытые транзакции.

    Доказывает взаимное исключение между `IngestionPipeline` и
    `AnalysisPipeline` напрямую (через публичный `transaction()`), без
    обращения к приватному `_lock` координатора.
    """

    def __init__(self, conn) -> None:
        super().__init__(conn)
        self.active = 0
        self.max_active = 0

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[UnitOfWork]:
        async with super().transaction() as uow:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                yield uow
            finally:
                self.active -= 1


@dataclass
class FakeTransport:
    outcomes: list[TransportResponse | Exception]
    calls: list[bytes] = field(default_factory=list)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls.append(content)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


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


def _message(*, message_id: int, chat_id: int = CHAT_ID) -> SourceMessage:
    return SourceMessage(
        source_id=SOURCE_ID,
        chat_id=chat_id,
        message_id=message_id,
        text="Open to work, Python developer",
        published_at=datetime(2026, 7, 19, tzinfo=UTC),
        author=AuthorMetadata(telegram_user_id=message_id, username=f"user{message_id}"),
    )


def _prefilter() -> PrefilterResult:
    return PrefilterResult(decision=PrefilterDecision.ANALYZE, signals=["open_to_work"])


async def _ingestion_downstream(message: SourceMessage) -> DownstreamOutcome:
    return DownstreamOutcome(status="pending_analysis")


def _analysis_pipeline(
    coordinator: WriteCoordinator, transport: FakeTransport, *, max_analysis_attempts: int = 3
) -> AnalysisPipeline:
    client = N8nAnalysisClient(transport=transport, analysis_url=URL, hmac_secret=SECRET)
    handler = make_analysis_downstream(
        client,
        sources=[_source()],
        vacancies=[VacancyConfig(id="v1", title="V1", active=True)],
    )
    return AnalysisPipeline(
        coordinator=coordinator, handler=handler, max_analysis_attempts=max_analysis_attempts
    )


async def _seed_pending_analysis_row(conn, *, message_id: int) -> int:
    """Заводит `pending_analysis`-строку тем же путём, что и прод (Phase 3/4)."""
    message = _message(message_id=message_id)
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


# --- требование 2: конкурентная работа без перемешивания транзакций ---------


async def test_concurrent_pipelines_never_hold_overlapping_transactions(db_path) -> None:
    """Ключевой тест требования 2: `IngestionPipeline` и `AnalysisPipeline`,
    разделяющие один `WriteCoordinator`, под конкурентной нагрузкой ни разу не
    держат транзакцию одновременно — `max_active` остаётся 1, а конечное
    состояние обоих конвейеров корректно."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source())

        coordinator = TrackingCoordinator(conn)
        ingestion = IngestionPipeline(
            coordinator=coordinator,
            downstream=_ingestion_downstream,
            enabled_source_ids=frozenset({SOURCE_ID}),
        )

        analysis_row_ids = [
            await _seed_pending_analysis_row(conn, message_id=100 + i) for i in range(5)
        ]
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY) for _ in range(5)])
        analysis = _analysis_pipeline(coordinator, transport)

        ingestion_messages = [_message(message_id=i) for i in range(1, 6)]

        await asyncio.gather(
            *[ingestion.ingest(msg) for msg in ingestion_messages],
            *[
                analysis.attempt_analysis(row_id, _message(message_id=100 + i), _prefilter())
                for i, row_id in enumerate(analysis_row_ids)
            ],
        )

        assert coordinator.max_active == 1  # ни разу не пересеклись
        assert coordinator.active == 0  # все транзакции корректно закрыты

        repo = ProcessedMessageRepository(conn)
        for i in range(1, 6):
            stored = await repo.get_by_key(CHAT_ID, i)
            assert stored is not None
            assert stored.status == "pending_analysis"  # ingestion отработал
        for i in range(5):
            stored = await repo.get_by_key(CHAT_ID, 100 + i)
            assert stored is not None
            assert stored.status == "analysis_completed"  # analysis отработал
    finally:
        await conn.close()


async def test_rollback_in_one_pipeline_does_not_affect_the_other(db_path) -> None:
    """Ключевой тест требования 2: откат транзакции ingestion (FK-нарушение —
    источник не зарегистрирован в `sources`) не портит состояние общего
    `WriteCoordinator`/соединения для `AnalysisPipeline`, работающего следом
    на том же координаторе."""
    conn = await connect(db_path)
    try:
        coordinator = TrackingCoordinator(conn)
        # Специально НЕ регистрируем источник в таблице sources — FK-нарушение
        # внутри `record()` откатит транзакцию ingestion целиком.
        ingestion = IngestionPipeline(
            coordinator=coordinator,
            downstream=_ingestion_downstream,
            enabled_source_ids=frozenset({SOURCE_ID}),
        )
        bad_message = _message(message_id=1)

        await ingestion.ingest(bad_message)  # не должно упасть наружу (ingest её ловит)

        assert coordinator.active == 0  # лок корректно освобождён после отката
        repo = ProcessedMessageRepository(conn)
        assert await repo.get_by_key(CHAT_ID, 1) is None  # ничего не осталось от отката

        # Легитимная работа AnalysisPipeline на ТОМ ЖЕ координаторе сразу после:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source())
        row_id = await _seed_pending_analysis_row(conn, message_id=2)
        transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
        analysis = _analysis_pipeline(coordinator, transport)

        await analysis.attempt_analysis(row_id, _message(message_id=2), _prefilter())

        stored = await repo.get_by_key(CHAT_ID, 2)
        assert stored is not None
        assert stored.status == "analysis_completed"  # координатор не пострадал от отката
        assert coordinator.max_active == 1
    finally:
        await conn.close()
