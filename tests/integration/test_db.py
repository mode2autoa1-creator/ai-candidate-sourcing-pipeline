"""Подключение к SQLite: PRAGMA из ADR-0004 и управляемые транзакции.

Тесты идут по временной файловой базе (`tmp_path`): WAL требует файла, на
in-memory базе режим не включается.
"""

import sqlite3

import pytest

from candidate_parser.storage.db import (
    BUSY_TIMEOUT_MS,
    FOREIGN_KEYS_ON,
    JOURNAL_MODE,
    configure_connection,
    connect,
)


def test_pragma_constants_match_adr() -> None:
    """Значения PRAGMA взяты из ADR-0004 дословно и не должны молча дрейфовать."""
    assert JOURNAL_MODE == "WAL"
    assert FOREIGN_KEYS_ON == 1
    assert BUSY_TIMEOUT_MS == 5000


def test_connect_enables_wal(tmp_path) -> None:
    conn = connect(tmp_path / "app.db")
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    assert mode == "wal"


def test_connect_enables_foreign_keys(tmp_path) -> None:
    conn = connect(tmp_path / "app.db")
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_connect_sets_busy_timeout(tmp_path) -> None:
    conn = connect(tmp_path / "app.db")
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_MS
    finally:
        conn.close()


def test_connect_uses_managed_transactions(tmp_path) -> None:
    """`autocommit=False` обязателен: только в нём `executescript` атомарен."""
    conn = connect(tmp_path / "app.db")
    try:
        assert conn.autocommit is False
    finally:
        conn.close()


def test_foreign_keys_are_enforced(tmp_path) -> None:
    """FK включён функционально, а не только по флагу PRAGMA."""
    conn = connect(tmp_path / "app.db")
    try:
        conn.executescript(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
            "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id));"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO child (parent_id) VALUES (404)")
            conn.commit()
        conn.rollback()
    finally:
        conn.close()


def test_wal_persists_across_connections(tmp_path) -> None:
    """WAL — свойство файла базы: новое соединение видит тот же режим."""
    db = tmp_path / "app.db"
    connect(db).close()
    reopened = sqlite3.connect(db, autocommit=True)
    try:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        reopened.close()


def test_configure_connection_is_reusable(tmp_path) -> None:
    """`configure_connection` применима к произвольному соединению отдельно."""
    conn = sqlite3.connect(tmp_path / "app.db", autocommit=True)
    try:
        configure_connection(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_MS
    finally:
        conn.close()
