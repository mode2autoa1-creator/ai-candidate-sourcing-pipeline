"""`configure_logging` — bootstrap логирования (`SECURITY.md §5`, Phase 5).

Проверяет только уровни логгеров (быстро, без I/O). Функциональная проверка
«DEBUG на root не даёт `aiosqlite` утечь PII» — в `tests/integration/
test_logging_config.py` (нужен реальный `aiosqlite`).
"""

from __future__ import annotations

import logging

import pytest

from candidate_parser.logging_config import NOISY_THIRD_PARTY_LOGGERS, configure_logging


@pytest.fixture(autouse=True)
def _restore_logger_levels():
    """Логгеры — глобальные синглтоны по имени: без сохранения/восстановления
    один тест мог бы молча повлиять на порядок-независимость остальных."""
    names = (*NOISY_THIRD_PARTY_LOGGERS, "candidate_parser", "root")
    originals = {name: logging.getLogger(name).level for name in names}
    yield
    for name, level in originals.items():
        logging.getLogger(name).setLevel(level)


def test_third_party_loggers_clamped_to_warning_even_at_debug_root() -> None:
    configure_logging(level=logging.DEBUG)
    for name in NOISY_THIRD_PARTY_LOGGERS:
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_third_party_loggers_clamped_regardless_of_requested_level() -> None:
    """`level` управляет НАШИМ логированием, а не открывает шумные логгеры заново."""
    for requested in (logging.DEBUG, logging.INFO, logging.WARNING):
        configure_logging(level=requested)
        for name in NOISY_THIRD_PARTY_LOGGERS:
            assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_our_own_logger_is_not_clamped() -> None:
    """`candidate_parser.*` не входит в шумный список — `configure_logging`
    глушит только СТОРОННИЕ библиотеки, не наш собственный код."""
    configure_logging(level=logging.DEBUG)
    assert "candidate_parser" not in NOISY_THIRD_PARTY_LOGGERS
    assert logging.getLogger("candidate_parser").getEffectiveLevel() <= logging.DEBUG


def test_noisy_logger_list_matches_documented_risk() -> None:
    """Регресс-страж на сам список: aiosqlite (Phase 4) и httpx/httpcore/telethon
    (Phase 5) — источники известного риска утечки PII на DEBUG (SECURITY.md §5)."""
    assert set(NOISY_THIRD_PARTY_LOGGERS) == {"aiosqlite", "httpx", "httpcore", "telethon"}
