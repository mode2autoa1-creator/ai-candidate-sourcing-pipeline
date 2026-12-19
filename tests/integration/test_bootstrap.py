"""`bootstrap.bootstrap()`/`Application` — composition root lifecycle, offline.

Всё против фейков: `FakeTelegramClient` (никакой Telethon-сессии, никакого
логина) и `FakeN8nTransport` (никакой сети, никакого DeepSeek) — requirement 6
задачи. База — временный SQLite (`tmp_path`), конфиг — временный каталог с
минимально валидными YAML (requirement 8: без выдуманной схемы — те же поля,
что и `config/*.example.yaml`).

Проверяется весь путь одного сообщения: `bootstrap()` → live-доставка →
префильтр → `pending_analysis` → analysis-воркер → `analysis_completed` →
Candidate Index-воркер → `candidate_indexed` (`candidate_id` заполнен) →
Report Worker → `report_not_eligible` (тестовый `AnalysisResponse` не несёт
`candidate`, поэтому гейт `build_eligible_candidate_report` отклоняет его как
`NOT_A_CANDIDATE` — без сетевого вызова `sender.send`, `FakeN8nTransport`
получает ровно один вызов на весь тест, только от analysis-клиента), затем
`Application.shutdown()` — controlled shutdown (requirement 4), частичный
startup failure (requirement 7) и отсутствие секретов/PII в логах на всём
пути (requirement 5, 7). Phase 8: пятый, независимый heartbeat-таск
(`services/heartbeat.py`) проверен отдельно — пишет файл с первой секунды,
останавливается при `shutdown()`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from candidate_parser.bootstrap import AppConfig, Application, bootstrap, load_app_config
from candidate_parser.domain.errors import ConfigError
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.integrations.transport import TransportResponse
from candidate_parser.services.ingestion import ListenerNotReadyError
from candidate_parser.storage.repositories import ProcessedMessageRepository, StoredMessage

SENTINEL_API_HASH = "sentinel-telegram-api-hash-bootstrap-test"
SENTINEL_HMAC_SECRET = "sentinel-hmac-secret-bootstrap-test"
SENTINEL_MESSAGE_MARKER = "SENTINEL_MESSAGE_TEXT_a1a1a1"
SENTINEL_AUTHOR_USERNAME = "sentinel_bootstrap_author_do_not_leak"
AUTHOR_TELEGRAM_USER_ID = 555001

CHAT_ID = 1000
SOURCE_ID = "s1"

VALID_ANALYSIS_RESPONSE = {
    "message_class": "candidate",
    "candidate_confidence": 0.9,
    "language": "en",
    "candidate": None,
    "evidence": [],
    "vacancy_assessments": [],
}


# --- фейки внешних компонентов (requirement 6) -------------------------------


class FakeTelegramClient:
    """`TelegramSourceClient` без сети, session и логина."""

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


class NeverReadyTelegramClient(FakeTelegramClient):
    """Подписка никогда не подтверждается — для теста частичного startup failure."""

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        return self._hang_forever()

    async def _hang_forever(self) -> AsyncIterator[SourceMessage]:
        await asyncio.Event().wait()  # никогда не завершится в рамках теста
        yield await self._live_queue.get()  # pragma: no cover — недостижимо


@dataclass
class FakeN8nTransport:
    """`N8nTransport` без сети: заранее заготовленные ответы по очереди."""

    outcomes: list[TransportResponse | Exception] = field(default_factory=list)
    calls: int = 0

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


# --- fixtures ------------------------------------------------------------------


def _write_config_dir(config_dir: Path) -> None:
    """Минимально валидный конфиг — те же поля, что `config/*.example.yaml`
    (не выдуманная схема)."""
    (config_dir / "vacancies").mkdir(parents=True)

    sources = {
        "sources": [
            {
                "id": SOURCE_ID,
                "name": "Test Source",
                "telegram_chat_id": CHAT_ID,
                "enabled": True,
                "languages": ["en"],
            }
        ]
    }
    (config_dir / "sources.yaml").write_text(
        yaml.safe_dump(sources, allow_unicode=True), encoding="utf-8"
    )

    vacancy = {"id": "v1", "title": "Python Developer", "active": True}
    (config_dir / "vacancies" / "v1.yaml").write_text(
        yaml.safe_dump(vacancy, allow_unicode=True), encoding="utf-8"
    )

    filters = {
        "strong_job_seeking": {"en": ["open to work"]},
        "first_person": {"en": ["i am"]},
        "hiring_subject": {},
        "advertising": {},
    }
    (config_dir / "filters.yaml").write_text(
        yaml.safe_dump(filters, allow_unicode=True), encoding="utf-8"
    )


def _config(tmp_path: Path, **overrides: str) -> AppConfig:
    config_dir = tmp_path / "config"
    _write_config_dir(config_dir)
    env = {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": SENTINEL_API_HASH,
        "TELETHON_SESSION_PATH": str(tmp_path / "parser.session"),
        "N8N_BASE_URL": "http://n8n.internal:5678",
        "N8N_ANALYSIS_WEBHOOK_PATH": "/webhook/candidate-message-analysis",
        "N8N_REPORT_WEBHOOK_PATH": "/webhook/send-candidate-report",
        "PARSER_N8N_HMAC_SECRET": SENTINEL_HMAC_SECRET,
        "DATABASE_PATH": str(tmp_path / "parser.sqlite3"),
        "CATCHUP_INTERVAL_SECONDS": "0.05",
        "ANALYSIS_INTERVAL_SECONDS": "0.05",
        "CANDIDATE_INDEX_INTERVAL_SECONDS": "0.05",
        "REPORT_INTERVAL_SECONDS": "0.05",
        # Внутри tmp_path (requirement: тесты не пишут в реальный /tmp хоста).
        "HEARTBEAT_PATH": str(tmp_path / "heartbeat"),
        "HEARTBEAT_INTERVAL_SECONDS": "0.05",
    }
    env.update(overrides)
    return load_app_config(env, config_dir=config_dir)


def _message(*, message_id: int = 1, text: str | None = None) -> SourceMessage:
    return SourceMessage(
        source_id=SOURCE_ID,
        chat_id=CHAT_ID,
        message_id=message_id,
        text=text or f"{SENTINEL_MESSAGE_MARKER} I am open to work as a python developer",
        published_at=datetime(2026, 7, 20, tzinfo=UTC),
        author=AuthorMetadata(
            telegram_user_id=AUTHOR_TELEGRAM_USER_ID, username=SENTINEL_AUTHOR_USERNAME
        ),
    )


async def _wait_until(predicate: Callable[[], bool], *, description: str) -> None:
    for _ in range(3000):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"не дождались: {description}")


# --- полный жизненный цикл ----------------------------------------------------


async def test_bootstrap_ingests_and_analyzes_message_then_shuts_down_cleanly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(tmp_path)
    telegram_client = FakeTelegramClient()
    transport = FakeN8nTransport(
        outcomes=[TransportResponse(200, json.dumps(VALID_ANALYSIS_RESPONSE).encode())]
    )

    with caplog.at_level(logging.DEBUG):
        app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
        assert isinstance(app, Application)
        assert telegram_client.started is True

        telegram_client.push_live(_message())

        await _wait_until(
            lambda: transport.calls >= 1, description="analysis-воркер вызвал n8n"
        )

        repo = ProcessedMessageRepository(app.conn)
        stored = await _wait_for_status(repo, "analysis_completed")
        assert stored.status == "analysis_completed"
        assert stored.analysis_result is not None
        assert json.loads(stored.analysis_result)["message_class"] == "candidate"

        # Candidate Index-воркер подхватывает эту же строку следующим тиком:
        # candidate_confidence=0.9 >= 0.60 и message_class == "candidate"
        # (PROJECT_LOGIC §9.3) — candidate_id заполняется, статус уходит на
        # новый терминальный успех-статус `candidate_indexed`
        # (migrations/011_..., седьмой проход — до него оставался на
        # `analysis_completed`).
        indexed = await _wait_for_candidate_id(repo)
        assert indexed.status == "candidate_indexed"
        assert indexed.candidate_id is not None
        assert indexed.candidate_indexed_at is not None

        # Report Worker подхватывает `candidate_indexed` следующим тиком:
        # `VALID_ANALYSIS_RESPONSE.candidate is None` → гейт отклоняет как
        # `NOT_A_CANDIDATE` — терминально, без вызова sender.send (n8n).
        reported = await _wait_for_status(repo, "report_not_eligible")
        assert reported.report_skip_reason == "not_a_candidate"
        assert reported.reported_at is not None
        # Ни одного дополнительного вызова n8n сверх analysis (report гейт
        # отклонил ДО sender.send).
        assert transport.calls == 1

        # Phase 8: heartbeat пишется независимо от остальных четырёх
        # конвейеров с первой секунды запуска (`run_heartbeat_worker` пишет
        # один раз немедленно, до первого периодического тика).
        heartbeat_path = Path(config.heartbeat_path)
        await _wait_until(heartbeat_path.exists, description="heartbeat записан")
        content = heartbeat_path.read_text(encoding="utf-8")  # noqa: ASYNC240 -- тестовая проверка, не event loop приложения
        written_at = datetime.fromisoformat(content)
        assert (datetime.now(UTC) - written_at).total_seconds() < 5.0

        await app.shutdown()

    # requirement 4: Telegram закрыт, все периодические задачи остановлены.
    assert telegram_client.stopped is True
    assert app.ingestion.live_task.cancelled()
    assert app.ingestion.maintenance_task.cancelled()
    assert app.analysis.task.cancelled()
    assert app.candidate_index.task.cancelled()
    assert app.report.task.cancelled()
    assert app.heartbeat.task.cancelled()

    # requirement 5: ни секреты, ни текст сообщения, ни username автора не
    # попали в логи ни на одном этапе (ingestion → prefilter → HMAC-подпись →
    # n8n-вызов → Candidate Index → shutdown). Проверяются не только
    # отформатированные сообщения (`caplog.text`), но и содержимое
    # `extra={...}` каждой записи — обычный `%`-форматтер его не рендерит в
    # текст, поэтому утечка через `extra` осталась бы незамеченной проверкой
    # одного только `caplog.text`.
    _assert_no_sentinel_leak(caplog.records, SENTINEL_API_HASH, SENTINEL_HMAC_SECRET)
    _assert_no_sentinel_leak(caplog.records, SENTINEL_MESSAGE_MARKER)
    _assert_no_sentinel_leak(caplog.records, SENTINEL_AUTHOR_USERNAME)


def _assert_no_sentinel_leak(records: list[logging.LogRecord], *sentinels: str) -> None:
    for record in records:
        haystack = record.getMessage()
        for key, value in record.__dict__.items():
            haystack += f" {key}={value!r}"
        for sentinel in sentinels:
            assert sentinel not in haystack, f"leaked {sentinel!r} in log record: {haystack!r}"


async def _wait_for_status(
    repo: ProcessedMessageRepository, status: str, *, chat_id: int = CHAT_ID, message_id: int = 1
) -> StoredMessage:
    for _ in range(3000):
        stored = await repo.get_by_key(chat_id, message_id)
        if stored is not None and stored.status == status:
            return stored
        await asyncio.sleep(0.001)
    raise AssertionError(f"строка не достигла статуса {status!r}")


async def _wait_for_candidate_id(
    repo: ProcessedMessageRepository, *, chat_id: int = CHAT_ID, message_id: int = 1
) -> StoredMessage:
    for _ in range(3000):
        stored = await repo.get_by_key(chat_id, message_id)
        if stored is not None and stored.candidate_id is not None:
            return stored
        await asyncio.sleep(0.001)
    raise AssertionError("строка не получила candidate_id от Candidate Index-воркера")


# --- частичный startup failure (requirement 7) --------------------------------


async def test_bootstrap_rolls_back_cleanly_when_ingestion_never_confirms_subscription(
    tmp_path: Path,
) -> None:
    """Live-слушатель никогда не подтверждает подписку → `run_ingestion`
    поднимает `ListenerNotReadyError` изнутри `bootstrap()`. Analysis-воркер в
    этом случае вообще не должен запускаться, а уже открытое SQLite-соединение
    и уже стартовавший Telegram-клиент — закрыться, а не повиснуть."""
    config = _config(tmp_path)
    telegram_client = NeverReadyTelegramClient()
    transport = FakeN8nTransport(outcomes=[])

    with pytest.raises(ListenerNotReadyError):
        await bootstrap(
            config,
            telegram_client=telegram_client,
            n8n_transport=transport,
            listener_ready_timeout_seconds=0.05,
        )

    # run_ingestion уже останавливает клиент изнутри consume_live's finally
    # ДО того, как ListenerNotReadyError уходит наружу — bootstrap() не должен
    # делать это повторно, но клиент обязан быть остановлен к этому моменту.
    assert telegram_client.stopped is True
    # n8n не должен был получить ни одного вызова: сообщений не было доставлено.
    assert transport.calls == 0


async def test_bootstrap_config_error_prevents_any_database_creation(tmp_path: Path) -> None:
    """Fail-fast (requirement 2): невалидный YAML останавливает запуск ДО
    миграций — файл БД не должен появиться на диске вообще."""
    config_dir = tmp_path / "config"
    _write_config_dir(config_dir)
    # Ломаем filters.yaml уже ПОСЛЕ того, как валидный каталог был создан —
    # заменяем валидный контент на структурно неверный (не словарь).
    (config_dir / "filters.yaml").write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    database_path = tmp_path / "parser.sqlite3"
    env = {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": SENTINEL_API_HASH,
        "TELETHON_SESSION_PATH": str(tmp_path / "parser.session"),
        "N8N_BASE_URL": "http://n8n.internal:5678",
        "N8N_ANALYSIS_WEBHOOK_PATH": "/webhook/candidate-message-analysis",
        "N8N_REPORT_WEBHOOK_PATH": "/webhook/send-candidate-report",
        "PARSER_N8N_HMAC_SECRET": SENTINEL_HMAC_SECRET,
        "DATABASE_PATH": str(database_path),
    }
    config = load_app_config(env, config_dir=config_dir)

    with pytest.raises(ConfigError):
        await bootstrap(
            config, telegram_client=FakeTelegramClient(), n8n_transport=FakeN8nTransport()
        )

    assert not database_path.exists()
