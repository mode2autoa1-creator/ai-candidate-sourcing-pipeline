"""Полный offline E2E: Telegram message → dedup → prefilter → fake analysis →
Candidate Index → scoring/gate → report claim → fake sender (Phase 8).

Единственный тест-файл, гоняющий ВСЕ пять воркеров реального `bootstrap()`
(`ingestion`/`analysis`/`candidate_index`/`report`/`heartbeat`) на временном
SQLite (`tmp_path`) через `FakeTelegramClient`/`FakeN8nTransport` — ни
Telegram, ни n8n, ни DeepSeek, ни сервер здесь не вызываются.

`filters.yaml` — байт-в-байт копия РЕАЛЬНОГО `config/filters.example.yaml`
(не урезанная заглушка, как в `test_bootstrap.py`): даёт настоящее покрытие
`uk`/`ru`/`en` префильтром, тем же самым конфигом, что и прод. Текст
кандидатских сообщений — те же проверенные строки, что и в
`tests/unit/test_filtering_prefilter.py` (`test_strong_candidate_*_passes`),
не придуманы заново — расхождение между тестами всплыло бы там же.

Сообщения обрабатываются СТРОГО последовательно (push → дождаться
терминального исхода → push следующего): `FakeN8nTransport` — одна общая
очередь `outcomes` на ОБА webhook (analysis + report, как и в проде — один
`N8nTransport`), при параллельной обработке нескольких сообщений порядок
потребления очереди перестал бы быть предсказуемым. Concurrency/гонки на
уровне отдельных конвейеров уже покрыты `test_candidate_index_worker.py`/
`test_report_worker.py` — не дублируется здесь.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from candidate_parser.bootstrap import AppConfig, bootstrap, load_app_config
from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.integrations.transport import TransportResponse
from candidate_parser.services.candidate_index import CandidateIndexService
from candidate_parser.services.candidate_index_worker import (
    CandidateIndexPipeline,
    run_candidate_index_once,
)
from candidate_parser.services.report_worker import PROCESS_INTERRUPTED_ERROR_CODE
from candidate_parser.storage import migrations
from candidate_parser.storage.repositories import (
    ProcessedMessageRepository,
    StoredMessage,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

REPO = Path(__file__).resolve().parents[2]
SOURCE_ID = "s1"
CHAT_ID = 1000
VACANCY_ID = "v1"

# Проверенные строки из tests/unit/test_filtering_prefilter.py — не придуманы
# заново, чтобы расхождение с реальным filters.example.yaml всплыло там же.
EN_CANDIDATE_TEXT = "Open to work. Senior Backend Developer, 7 years, Python, FastAPI, AWS."
RU_CANDIDATE_TEXT = "Ищу работу. Product Manager, 5 лет опыта, финтех, Лиссабон."
UK_CANDIDATE_TEXT = (
    "Шукаю роботу. Product Manager, 5 років досвіду, Лімасол, "
    "розглядаю гібрид та віддалену роботу."
)
HIRING_REJECT_TEXT = "We are hiring a Senior Java Developer. Send your CV to hr@company.com"

ALL_MATCH_AXES = {
    "role": "match",
    "must_have": "match",
    "experience": "match",
    "industry": "match",
    "location": "match",
    "language": "match",
}


# --- фейки внешних компонентов ------------------------------------------------


class FakeTelegramClient:
    """`TelegramSourceClient` без сети, session и логина (тот же приём, что
    `test_bootstrap.py`)."""

    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self._live_queue: asyncio.Queue[SourceMessage] = asyncio.Queue()

    def push_live(self, message: SourceMessage) -> None:
        self._live_queue.put_nowait(message)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        return self._listen_gen(ready)

    async def _listen_gen(self, ready: asyncio.Event | None) -> AsyncIterator[SourceMessage]:
        if ready is not None:
            ready.set()
        while True:
            message = await self._live_queue.get()
            yield message

    async def fetch_since(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        return []


@dataclass
class FakeN8nTransport:
    """`N8nTransport` без сети — общая очередь `outcomes` на ОБА webhook
    (то же самое разделение, что в проде — один `N8nTransport`, requirement
    задачи: тестировать реальный, не выдуманный, поток данных).

    `urls` — какой webhook реально вызывался на каждом шаге (analysis vs
    report) — тест-файл добавляет это поле сам (продовый `FakeN8nTransport`
    в `test_bootstrap.py` его не имеет), чтобы точно считать «ровно один
    вызов sender на кандидата», не путая его с вызовами анализа.
    """

    outcomes: list[TransportResponse | Exception] = field(default_factory=list)
    calls: int = 0
    urls: list[str] = field(default_factory=list)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls += 1
        self.urls.append(url)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def report_calls(self, config: AppConfig) -> int:
        return sum(1 for u in self.urls if u == config.n8n_report_url)

    def analysis_calls(self, config: AppConfig) -> int:
        return sum(1 for u in self.urls if u == config.n8n_analysis_url)


# --- конфигурация: реальный filters.example.yaml, не заглушка ----------------


def _write_config_dir(config_dir: Path) -> None:
    (config_dir / "vacancies").mkdir(parents=True)

    sources = {
        "sources": [
            {
                "id": SOURCE_ID,
                "name": "E2E Source",
                "telegram_chat_id": CHAT_ID,
                "enabled": True,
                "languages": ["en", "ru", "uk"],
            }
        ]
    }
    (config_dir / "sources.yaml").write_text(
        yaml.safe_dump(sources, allow_unicode=True), encoding="utf-8"
    )

    vacancy = {
        "id": VACANCY_ID,
        "title": "Python/Product Manager",
        "active": True,
        "notification_threshold": 70,
        "min_coverage": 40,
        "report_cooldown_days": 30,
    }
    (config_dir / "vacancies" / "v1.yaml").write_text(
        yaml.safe_dump(vacancy, allow_unicode=True), encoding="utf-8"
    )

    # Байт-в-байт копия реального конфига (не пересобирается вручную) —
    # расхождение с прод-фразами всплыло бы в test_filtering_prefilter.py,
    # не здесь.
    shutil.copyfile(REPO / "config" / "filters.example.yaml", config_dir / "filters.yaml")


def _config(tmp_path: Path, **overrides: str) -> AppConfig:
    config_dir = tmp_path / "config"
    _write_config_dir(config_dir)
    env = {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": "sentinel-e2e-api-hash",
        "TELETHON_SESSION_PATH": str(tmp_path / "parser.session"),
        "N8N_BASE_URL": "http://n8n.internal:5678",
        "N8N_ANALYSIS_WEBHOOK_PATH": "/webhook/candidate-message-analysis",
        "N8N_REPORT_WEBHOOK_PATH": "/webhook/send-candidate-report",
        "PARSER_N8N_HMAC_SECRET": "sentinel-e2e-hmac-secret",
        "DATABASE_PATH": str(tmp_path / "parser.sqlite3"),
        "CATCHUP_INTERVAL_SECONDS": "0.03",
        "ANALYSIS_INTERVAL_SECONDS": "0.03",
        "CANDIDATE_INDEX_INTERVAL_SECONDS": "0.03",
        "REPORT_INTERVAL_SECONDS": "0.03",
        "HEARTBEAT_PATH": str(tmp_path / "heartbeat"),
        "HEARTBEAT_INTERVAL_SECONDS": "5",
        # Этот файл проверяет реальную доставку (report_sent/report_pending/
        # report_suppressed) — DRY_RUN по умолчанию True (Defect B fix,
        # 2026-07-21) иначе останавливал бы каждый сценарий на report_dry_run.
        # Дефолт остаётся безопасным ВНЕ тестов; здесь явный override.
        "DRY_RUN": "false",
    }
    env.update(overrides)
    return load_app_config(env, config_dir=config_dir)


def _message(
    *, message_id: int, telegram_user_id: int, text: str, username: str | None = None
) -> SourceMessage:
    return SourceMessage(
        source_id=SOURCE_ID,
        chat_id=CHAT_ID,
        message_id=message_id,
        text=text,
        published_at=datetime(2026, 7, 20, tzinfo=UTC),
        author=AuthorMetadata(telegram_user_id=telegram_user_id, username=username),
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


def _analysis_response(
    *, candidate_confidence: float = 0.9, candidate_name: str = "E2E Candidate"
) -> dict:
    return {
        "message_class": "candidate",
        "candidate_confidence": candidate_confidence,
        "language": "en",
        "candidate": {"name": candidate_name, "roles": ["BDM"]},
        "evidence": [],
        "vacancy_assessments": [_assessment()],
    }


def _queue_analysis_success(transport: FakeN8nTransport, **response_kwargs: object) -> None:
    transport.outcomes.append(
        TransportResponse(200, json.dumps(_analysis_response(**response_kwargs)).encode())
    )


def _queue_report_success(transport: FakeN8nTransport, *, telegram_message_id: int = 555) -> None:
    transport.outcomes.append(
        TransportResponse(200, json.dumps({"telegram_message_id": telegram_message_id}).encode())
    )


def _queue_report_upstream_failure(transport: FakeN8nTransport) -> None:
    transport.outcomes.append(TransportResponse(500, b'{"error": "upstream unavailable"}'))


async def _wait_until(predicate, *, description: str) -> None:
    for _ in range(5000):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"не дождались: {description}")


async def _wait_for_status(
    repo: ProcessedMessageRepository, status: str, *, message_id: int
) -> StoredMessage:
    for _ in range(5000):
        stored = await repo.get_by_key(CHAT_ID, message_id)
        if stored is not None and stored.status == status:
            return stored
        await asyncio.sleep(0.001)
    raise AssertionError(f"сообщение {message_id} не достигло статуса {status!r}")


async def _count_rows(conn, chat_id: int, message_id: int) -> int:
    cur = await conn.execute(
        "SELECT COUNT(*) FROM processed_messages WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    )
    (count,) = await cur.fetchone()
    return int(count)


# --- 1. uk/ru/en кандидаты + дубль → ровно один sender-вызов на кандидата ----


async def test_e2e_uk_ru_en_candidates_and_duplicate_reach_exactly_one_send_each(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    telegram_client = FakeTelegramClient()
    transport = FakeN8nTransport()

    app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
    try:
        repo = ProcessedMessageRepository(app.conn)

        for message_id, telegram_user_id, text in (
            (1, 101, EN_CANDIDATE_TEXT),
            (2, 102, RU_CANDIDATE_TEXT),
            (3, 103, UK_CANDIDATE_TEXT),
        ):
            _queue_analysis_success(transport)
            _queue_report_success(transport)
            telegram_client.push_live(
                _message(message_id=message_id, telegram_user_id=telegram_user_id, text=text)
            )
            await _wait_for_status(repo, "report_sent", message_id=message_id)

        assert transport.report_calls(config) == 3
        assert transport.analysis_calls(config) == 3

        # Дубль: то же (chat_id, message_id) публикуется в Telegram дважды
        # (live listener и catch-up намеренно пересекаются, ARCHITECTURE.md
        # §5.2) — второй push обязан быть пойман UNIQUE(chat_id, message_id)
        # ДО анализа, ровно один платный вызов и ровно одна отправка.
        _queue_analysis_success(transport)
        _queue_report_success(transport)
        dup_message = _message(message_id=4, telegram_user_id=104, text=EN_CANDIDATE_TEXT)
        telegram_client.push_live(dup_message)
        telegram_client.push_live(dup_message)
        await _wait_for_status(repo, "report_sent", message_id=4)
        await asyncio.sleep(0.05)  # даём шанс второму дублю тоже быть обработанным, если бы он мог

        assert await _count_rows(app.conn, CHAT_ID, 4) == 1
        assert transport.report_calls(config) == 4  # не 5: дубль не породил второй анализ/отправку
        assert transport.analysis_calls(config) == 4
    finally:
        await app.shutdown()


# --- 2. Явная вакансия отклонена префильтром, до анализа ----------------------


async def test_e2e_hiring_message_is_rejected_by_prefilter_before_analysis(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    telegram_client = FakeTelegramClient()
    transport = FakeN8nTransport()

    app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
    try:
        repo = ProcessedMessageRepository(app.conn)
        telegram_client.push_live(
            _message(message_id=1, telegram_user_id=201, text=HIRING_REJECT_TEXT)
        )

        stored = await _wait_for_status(repo, "prefilter_rejected", message_id=1)

        assert stored.candidate_id is None
        assert transport.calls == 0  # ни анализ, ни (тем более) отправка не вызывались
    finally:
        await app.shutdown()


# --- 3. Cooldown: второй отчёт для того же кандидата подавлен -----------------


async def test_e2e_cooldown_suppresses_repeat_report_for_same_candidate(tmp_path: Path) -> None:
    config = _config(tmp_path)
    telegram_client = FakeTelegramClient()
    transport = FakeN8nTransport()

    app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
    try:
        repo = ProcessedMessageRepository(app.conn)

        _queue_analysis_success(transport)
        _queue_report_success(transport)
        telegram_client.push_live(
            _message(message_id=1, telegram_user_id=301, text=EN_CANDIDATE_TEXT)
        )
        await _wait_for_status(repo, "report_sent", message_id=1)

        # То же лицо (тот же telegram_user_id → Candidate Index сливает в
        # одного кандидата), та же вакансия — второй анализ проходит гейт, но
        # SentReportRepository.claim отклоняет: report_cooldown_days=30 не
        # истёк за миллисекунды между двумя сообщениями теста.
        _queue_analysis_success(transport)
        telegram_client.push_live(
            _message(message_id=2, telegram_user_id=301, text=EN_CANDIDATE_TEXT)
        )
        stored = await _wait_for_status(repo, "report_suppressed", message_id=2)

        assert stored.candidate_id is not None
        assert transport.analysis_calls(config) == 2  # оба сообщения дошли до анализа
        assert transport.report_calls(config) == 1  # но sender вызван только для первого
    finally:
        await app.shutdown()


# --- 4. Неоднозначная отправка: report_pending, без автоматического retry ---


async def test_e2e_ambiguous_send_leaves_report_pending_without_auto_retry(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    telegram_client = FakeTelegramClient()
    transport = FakeN8nTransport()

    app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
    try:
        repo = ProcessedMessageRepository(app.conn)

        _queue_analysis_success(transport)
        _queue_report_upstream_failure(transport)
        telegram_client.push_live(
            _message(message_id=1, telegram_user_id=401, text=EN_CANDIDATE_TEXT)
        )

        stored = await _wait_for_status(repo, "report_pending", message_id=1)
        assert stored.report_error_code == "N8nReportUpstreamError"
        calls_after_failure = transport.calls

        # Несколько дополнительных периодических тиков (REPORT_INTERVAL=0.03с)
        # — requirement задачи «без автоматической повторной отправки»:
        # report_pending больше никогда не подбирается list_report_retryable.
        await asyncio.sleep(0.2)

        assert transport.calls == calls_after_failure  # ни одного нового вызова n8n
        still = await repo.get_by_key(CHAT_ID, 1)
        assert still is not None
        assert still.status == "report_pending"
    finally:
        await app.shutdown()


# --- 5. Restart: crashed claim восстанавливается без дублирующей отправки ---


async def _seed_message_stuck_in_reporting(db_path: Path) -> None:
    """Заводит сообщение реальным путём до `candidate_indexed`, затем
    вручную переводит его в `reporting` — как если бы предыдущий процесс
    забрал claim и упал ДО того, как `deliver` успел разрешиться. Работает
    на СВОЁМ соединении, до того, как `bootstrap()` вообще открывает
    `aiosqlite`-соединение — избегает гонки с реальными периодическими
    воркерами (та же причина, по которой этот сценарий не переиспользует
    общий `bootstrap()` из остальных тестов файла)."""
    migrations.migrate(db_path)
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(
                SourceConfig(
                    id=SOURCE_ID, name="E2E Source", telegram_chat_id=CHAT_ID,
                    enabled=True, languages=[LanguageCode.EN],
                )
            )
        message = _message(message_id=1, telegram_user_id=501, text=EN_CANDIDATE_TEXT)
        async with UnitOfWork(conn) as uow:
            row_id = await uow.messages.record(message)
            assert row_id is not None
            await uow.messages.claim_for_processing(row_id)
            await uow.messages.mark_processing_succeeded(row_id, status="pending_analysis")
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_analysis(row_id)
            assert claimed is True
            await uow.messages.mark_analysis_succeeded(
                row_id, analysis_result_json=json.dumps(_analysis_response())
            )
        coordinator = WriteCoordinator(conn)
        ci_pipeline = CandidateIndexPipeline(
            coordinator=coordinator, candidate_index=CandidateIndexService(coordinator)
        )
        await run_candidate_index_once(ci_pipeline, conn)
        stored = await ProcessedMessageRepository(conn).get_by_key(CHAT_ID, 1)
        assert stored is not None
        assert stored.status == "candidate_indexed"

        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_reporting(row_id)
        assert claimed is True  # теперь "reporting" — процесс "упал" отсюда
    finally:
        await conn.close()


async def test_e2e_restart_recovers_interrupted_claim_without_duplicate_send(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    await _seed_message_stuck_in_reporting(Path(config.database_path))

    telegram_client = FakeTelegramClient()
    transport = FakeN8nTransport(outcomes=[])  # ни одного вызова n8n не ожидается

    app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
    try:
        repo = ProcessedMessageRepository(app.conn)

        # recover_interrupted_reporting запускается ДО первого периодического
        # тика Report Worker — восстановление видно сразу после bootstrap().
        stored = await _wait_for_status(repo, "report_pending", message_id=1)

        assert stored.report_error_code == PROCESS_INTERRUPTED_ERROR_CODE
        assert stored.candidate_id is not None
        assert transport.calls == 0  # восстановление не вызывает n8n вообще

        # Дополнительные тики (тот же requirement, что и в тесте 4) не
        # порождают повторную/дублирующую отправку.
        await asyncio.sleep(0.2)
        assert transport.calls == 0
        still = await repo.get_by_key(CHAT_ID, 1)
        assert still is not None
        assert still.status == "report_pending"
    finally:
        await app.shutdown()
