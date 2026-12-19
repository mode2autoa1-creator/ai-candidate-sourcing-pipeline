"""Регресс на реальном `aiosqlite`: `configure_logging` закрывает риск из `SECURITY.md §5`.

Phase 4 задокументировала, но сознательно не тестировала это напрямую
(`tests/integration/test_prefilter_downstream.py::test_no_pii_in_logs`:
«тестировать чужой код на PII бессмысленно, нужна операционная мера»). Теперь
операционная мера — код (`logging_config.configure_logging`), и эту меру
можно и нужно проверить: без неё `aiosqlite` на `DEBUG` действительно утекает
текст/username через СВОЙ логгер (первый тест — доказывает, что риск
реален, не тавтология), с ней — не утекает (второй тест — сама защита).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.logging_config import configure_logging
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import UnitOfWork, connect

SECRET_TEXT = "УНИКАЛЬНЫЙ_ТЕКСТ_ДЛЯ_ПРОВЕРКИ_ЛОГОВ ищу работу python"
SECRET_USERNAME = "secret_username_for_log_test_xyz"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


@pytest.fixture(autouse=True)
def _reset_aiosqlite_logger_level():
    """Каждый тест стартует с `aiosqlite` в состоянии «ничего не настроено»
    (`NOTSET`) — иначе порядок тестов в файле мог бы повлиять на результат:
    если тест на защиту выполнится первым, он бы навсегда прижал уровень, и
    следующий тест (демонстрация уязвимости) молча перестал бы её показывать.

    `root` восстанавливается отдельно: `configure_logging` теперь выставляет
    его уровень явно (не только через `basicConfig`, который не переопределяет
    уже настроенное логирование — см. `logging_config.py`), иначе тест на
    защиту навсегда оставил бы root на `DEBUG` для остальных тестов сессии.
    """
    aiosqlite_logger = logging.getLogger("aiosqlite")
    root_logger = logging.getLogger()
    original_aiosqlite = aiosqlite_logger.level
    original_root = root_logger.level
    aiosqlite_logger.setLevel(logging.NOTSET)
    yield
    aiosqlite_logger.setLevel(original_aiosqlite)
    root_logger.setLevel(original_root)


async def _write_message_with_secret(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(
                SourceConfig(
                    id="s1",
                    name="S1",
                    telegram_chat_id=1000,
                    enabled=True,
                    languages=[LanguageCode.RU],
                )
            )
        async with UnitOfWork(conn) as uow:
            await uow.messages.record(
                SourceMessage(
                    source_id="s1",
                    chat_id=1000,
                    message_id=1,
                    text=SECRET_TEXT,
                    published_at=datetime(2026, 7, 19, tzinfo=UTC),
                    author=AuthorMetadata(username=SECRET_USERNAME),
                )
            )
    finally:
        await conn.close()


async def test_aiosqlite_leaks_pii_at_debug_without_configure_logging(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Доказывает, что риск реален (не тавтология): без `configure_logging`
    `aiosqlite`'s собственный логгер на `DEBUG` действительно пишет параметры
    SQL-запроса, включая наш текст/username."""
    with caplog.at_level(logging.DEBUG):
        await _write_message_with_secret(db_path)

    aiosqlite_records = [r for r in caplog.records if r.name.startswith("aiosqlite")]
    assert aiosqlite_records  # библиотека действительно что-то пишет на DEBUG
    leaked = [r for r in aiosqlite_records if SECRET_TEXT in r.getMessage()]
    assert leaked, "ожидаемая (пред-фикс) утечка не воспроизвелась — проверить версию aiosqlite"


async def test_configure_logging_prevents_aiosqlite_pii_leak_at_debug_root(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    """С `configure_logging()` тот же root на `DEBUG` не даёт `aiosqlite`
    записать ни одного DEBUG-рекорда вообще — обрезано на уровне логгера, до
    создания `LogRecord`, а не фильтрацией постфактум."""
    configure_logging(level=logging.DEBUG)

    with caplog.at_level(logging.DEBUG):
        await _write_message_with_secret(db_path)

    aiosqlite_records = [r for r in caplog.records if r.name.startswith("aiosqlite")]
    assert aiosqlite_records == []
