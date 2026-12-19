"""SQLite-подключение с согласованными PRAGMA (ADR-0004).

Значения PRAGMA взяты из ADR-0004 дословно и здесь не выдумываются:
``journal_mode=WAL``, ``foreign_keys=ON``, ``busy_timeout=5000``. Менять их
можно только через ADR.

Здесь синхронный ``sqlite3`` из стандартной библиотеки, без новых зависимостей.
Миграции и первичная настройка выполняются один раз при старте, вне event loop,
поэтому async тут не нужен. Рантайм-репозитории (следующий шаг Phase 2) будут
работать через ``aiosqlite``, чтобы не блокировать loop Telethon.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

# Дословно из ADR-0004. Единая точка правды для кода и тестов.
JOURNAL_MODE = "WAL"
FOREIGN_KEYS_ON = 1
BUSY_TIMEOUT_MS = 5000


def configure_connection(conn: sqlite3.Connection) -> None:
    """Применяет PRAGMA из ADR-0004 к уже открытому соединению.

    Вызывать вне активной транзакции: ``journal_mode=WAL`` требует её отсутствия,
    а ``foreign_keys`` внутри транзакции — no-op (это ограничения SQLite, не наши).
    """
    conn.execute(f"PRAGMA journal_mode={JOURNAL_MODE}")
    conn.execute(f"PRAGMA foreign_keys={FOREIGN_KEYS_ON}")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")


def connect(path: str | Path) -> sqlite3.Connection:
    """Открывает соединение к SQLite и настраивает его по ADR-0004.

    PRAGMA выставляются в autocommit-режиме (без активной транзакции), после чего
    соединение переводится в управляемые транзакции (``autocommit=False``). В этом
    режиме ``executescript`` атомарен: ошибка внутри миграции откатывает её целиком
    и не оставляет частично изменённую схему (проверено тестами Phase 2).

    Значения PRAGMA — константы модуля, пользовательские данные в SQL не
    подставляются (требование безопасности Phase 2).
    """
    conn = sqlite3.connect(path, autocommit=True)
    try:
        configure_connection(conn)
    except Exception:
        conn.close()
        raise
    conn.autocommit = False
    return conn
