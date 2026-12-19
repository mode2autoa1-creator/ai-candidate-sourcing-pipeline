"""Границы секретов (Phase 8, requirement задачи).

Два инварианта, оба уже частично проверены в других местах — этот файл их
консолидирует под явным, аудируемым именем и добавляет то, чего не было:

1. **Parser не принимает `TELEGRAM_BOT_TOKEN`/`DEEPSEEK_API_KEY`/
   `REPORT_CHAT_ID`** — уже покрыто детально в `tests/unit/
   test_bootstrap_config.py` (`test_forbidden_secret_in_env_refuses_to_start`
   и соседние). Здесь — не дублирование логики, а явная ссылка на источник
   истины плюс проверка того, что список запрещённых переменных
   (`bootstrap._FORBIDDEN_ENV_VARS`) не сократили молча.
2. **`TELEGRAM_API_ID`/`TELEGRAM_API_HASH`/`PARSER_N8N_HMAC_SECRET` никогда
   не попадают в логи** — `test_bootstrap_config.py` проверяет `repr(AppConfig)`
   (статически), `test_bootstrap.py` проверяет один сценарий до
   `analysis_completed`. НОВОЕ здесь: полный прогон через ВСЕ пять воркеров
   до РЕАЛЬНО отправленного отчёта (`report_sent`, `render_report` реально
   рендерит PII кандидата в текст) — секреты конфигурации и PII кандидата
   (имя, username, текст сообщения) не должны появиться ни в одной записи
   лога ни на одном шаге, включая путь, которого не было ни в одном
   предыдущем PII-тесте (Candidate Index → Report Worker → успешная
   отправка).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from candidate_parser.bootstrap import _FORBIDDEN_ENV_VARS, bootstrap, load_app_config
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.integrations.transport import TransportResponse
from candidate_parser.storage.repositories import ProcessedMessageRepository

SOURCE_ID = "s1"
CHAT_ID = 1000

SENTINEL_API_HASH = "sentinel-secret-boundary-api-hash"
SENTINEL_HMAC_SECRET = "sentinel-secret-boundary-hmac-secret"
SENTINEL_CANDIDATE_NAME = "Sentinel Secret Boundary Candidate"
SENTINEL_USERNAME = "sentinel_secret_boundary_username"
SENTINEL_MESSAGE_TEXT = "Open to work. Senior Backend Developer, secret_boundary_marker_x9."


# --- requirement 1: список запрещённых переменных не сократили молча ----------


def test_forbidden_env_vars_cover_bot_token_and_deepseek_key() -> None:
    """`bootstrap._FORBIDDEN_ENV_VARS` — единственный источник истины для
    «каких секретов parser не должен видеть вообще» (project invariants инвариант 7).
    Явная проверка по имени, а не косвенно через один parametrize-тест —
    если кто-то уберёт `TELEGRAM_BOT_TOKEN`/`DEEPSEEK_API_KEY` из списка,
    этот тест укажет на само место регресса."""
    assert "TELEGRAM_BOT_TOKEN" in _FORBIDDEN_ENV_VARS
    assert "DEEPSEEK_API_KEY" in _FORBIDDEN_ENV_VARS


# --- requirement 2: полный прогон, ни один секрет/PII не в логах -------------


class FakeTelegramClient:
    def __init__(self) -> None:
        self._live_queue: asyncio.Queue[SourceMessage] = asyncio.Queue()

    def push_live(self, message: SourceMessage) -> None:
        self._live_queue.put_nowait(message)

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        return self._listen_gen(ready)

    async def _listen_gen(self, ready: asyncio.Event | None) -> AsyncIterator[SourceMessage]:
        if ready is not None:
            ready.set()
        while True:
            yield await self._live_queue.get()

    async def fetch_since(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        return []


@dataclass
class FakeN8nTransport:
    outcomes: list[TransportResponse] = field(default_factory=list)
    calls: int = 0

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls += 1
        return self.outcomes.pop(0)


def _write_config_dir(config_dir: Path) -> None:
    (config_dir / "vacancies").mkdir(parents=True)
    sources = {
        "sources": [
            {
                "id": SOURCE_ID, "name": "Secret Boundary Source",
                "telegram_chat_id": CHAT_ID, "enabled": True, "languages": ["en"],
            }
        ]
    }
    (config_dir / "sources.yaml").write_text(
        yaml.safe_dump(sources, allow_unicode=True), encoding="utf-8"
    )
    vacancy = {"id": "v1", "title": "Backend Developer", "active": True}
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


async def _wait_for_status(
    repo: ProcessedMessageRepository, status: str, *, message_id: int
) -> None:
    for _ in range(5000):
        stored = await repo.get_by_key(CHAT_ID, message_id)
        if stored is not None and stored.status == status:
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"сообщение не достигло статуса {status!r}")


async def test_no_secrets_or_pii_in_logs_through_a_full_send(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_dir = tmp_path / "config"
    _write_config_dir(config_dir)
    env = {
        "TELEGRAM_API_ID": "999999",
        "TELEGRAM_API_HASH": SENTINEL_API_HASH,
        "TELETHON_SESSION_PATH": str(tmp_path / "parser.session"),
        "N8N_BASE_URL": "http://n8n.internal:5678",
        "N8N_ANALYSIS_WEBHOOK_PATH": "/webhook/candidate-message-analysis",
        "N8N_REPORT_WEBHOOK_PATH": "/webhook/send-candidate-report",
        "PARSER_N8N_HMAC_SECRET": SENTINEL_HMAC_SECRET,
        "DATABASE_PATH": str(tmp_path / "parser.sqlite3"),
        "CATCHUP_INTERVAL_SECONDS": "0.03",
        "ANALYSIS_INTERVAL_SECONDS": "0.03",
        "CANDIDATE_INDEX_INTERVAL_SECONDS": "0.03",
        "REPORT_INTERVAL_SECONDS": "0.03",
        "HEARTBEAT_PATH": str(tmp_path / "heartbeat"),
        "HEARTBEAT_INTERVAL_SECONDS": "5",
        # Этот тест проверяет реальную доставку до report_sent — DRY_RUN по
        # умолчанию True (Defect B fix, 2026-07-21) иначе остановил бы её на
        # report_dry_run раньше, чем сообщение дошло бы до sender.send.
        "DRY_RUN": "false",
    }
    config = load_app_config(env, config_dir=config_dir)

    telegram_client = FakeTelegramClient()
    analysis_response = {
        "message_class": "candidate",
        "candidate_confidence": 0.9,
        "language": "en",
        "candidate": {"name": SENTINEL_CANDIDATE_NAME, "roles": ["Backend Developer"]},
        "evidence": [],
        "vacancy_assessments": [
            {
                "vacancy_id": "v1",
                "role_verdict": "exact",
                "axes": dict.fromkeys(
                    ["role", "must_have", "experience", "industry", "location", "language"],
                    "match",
                ),
                "matched": ["signal"],
                "conflicts": [],
                "unknown": [],
                "triggered_disqualifiers": [],
            }
        ],
    }
    transport = FakeN8nTransport(
        outcomes=[
            TransportResponse(200, json.dumps(analysis_response).encode()),
            TransportResponse(200, json.dumps({"telegram_message_id": 42}).encode()),
        ]
    )

    with caplog.at_level(logging.DEBUG):
        app = await bootstrap(config, telegram_client=telegram_client, n8n_transport=transport)
        try:
            telegram_client.push_live(
                SourceMessage(
                    source_id=SOURCE_ID,
                    chat_id=CHAT_ID,
                    message_id=1,
                    text=SENTINEL_MESSAGE_TEXT,
                    published_at=datetime(2026, 7, 20, tzinfo=UTC),
                    author=AuthorMetadata(
                        telegram_user_id=555, username=SENTINEL_USERNAME
                    ),
                )
            )
            repo = ProcessedMessageRepository(app.conn)
            await _wait_for_status(repo, "report_sent", message_id=1)
        finally:
            await app.shutdown()

    _assert_no_sentinel_leak(
        caplog.records,
        SENTINEL_API_HASH,
        SENTINEL_HMAC_SECRET,
        "999999",  # TELEGRAM_API_ID
        SENTINEL_CANDIDATE_NAME,
        SENTINEL_USERNAME,
        SENTINEL_MESSAGE_TEXT,
    )


def _assert_no_sentinel_leak(records: list[logging.LogRecord], *sentinels: str) -> None:
    for record in records:
        haystack = record.getMessage()
        for key, value in record.__dict__.items():
            haystack += f" {key}={value!r}"
        for sentinel in sentinels:
            assert sentinel not in haystack, f"leaked {sentinel!r} in log record: {haystack!r}"
