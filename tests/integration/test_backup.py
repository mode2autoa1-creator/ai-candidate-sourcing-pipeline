"""Backup/restore SQLite (`storage/backup.py`, Phase 2 — последний пункт acceptance).

Проверяем ровно то, что обещано в докстринге модуля: снимок через SQLite Backup
API безопасен под WAL (в отличие от голого копирования файла), видит только
закоммиченные данные, целостность и совместимость миграций проверяются ДО
разрушительной замены, ошибка restore не трогает текущую базу, права 0600,
восстановление требует эксклюзивного доступа к цели.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from candidate_parser.storage.backup import (
    BackupError,
    create_backup,
    restore_backup,
    verify_restorable,
)
from candidate_parser.storage.migrations import migrate


def _write(directory: Path, name: str, sql: str) -> None:
    (directory / name).write_text(sql, encoding="utf-8")


def _seed_db(path: Path, *, rows: tuple[int, ...] = (1,)) -> None:
    """Мигрирует реальную схему и кладёт строку(и) в `sources` для узнаваемых данных."""
    migrate(path)
    conn = sqlite3.connect(path)
    try:
        for i in rows:
            conn.execute(
                "INSERT INTO sources (id, name, chat_id) VALUES (?, ?, ?)",
                (f"s{i}", f"Source {i}", 1000 + i),
            )
        conn.commit()
    finally:
        conn.close()


def _source_ids(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT id FROM sources ORDER BY id").fetchall()
    finally:
        conn.close()
    return [str(r[0]) for r in rows]


# --- create_backup: Backup API, не файловая копия -----------------------------


def test_backup_creates_valid_copy_with_committed_data(tmp_path) -> None:
    src = tmp_path / "app.db"
    _seed_db(src, rows=(1, 2))

    dest = create_backup(src, tmp_path / "app.backup.db")

    assert _source_ids(dest) == ["s1", "s2"]
    conn = sqlite3.connect(dest)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_backup_sets_owner_only_permissions(tmp_path) -> None:
    src = tmp_path / "app.db"
    _seed_db(src)

    dest = create_backup(src, tmp_path / "app.backup.db")

    assert (dest.stat().st_mode & 0o777) == 0o600


def test_backup_captures_wal_resident_committed_data_unlike_naive_copy(tmp_path) -> None:
    """Ядро требования: Backup API безопасен под WAL, голая копия файла — нет.

    Отключаем auto-checkpoint и держим соединение открытым: закоммиченные
    данные физически остаются в `-wal`, а не в основном файле `.db`. Обычная
    копия основного файла (без `-wal`/`-shm`) их не увидит — покажет пустую
    таблицу или её отсутствие. `create_backup` обязан увидеть их всегда.
    """
    src = tmp_path / "app.db"
    conn = sqlite3.connect(src)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        assert (tmp_path / "app.db-wal").stat().st_size > 0  # данные реально в WAL

        naive_copy = tmp_path / "naive.db"
        shutil.copyfile(src, naive_copy)  # копия ТОЛЬКО основного файла

        dest = create_backup(src, tmp_path / "safe.db")
    finally:
        conn.close()

    naive_conn = sqlite3.connect(naive_copy)
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            naive_conn.execute("SELECT * FROM t")
    finally:
        naive_conn.close()

    safe_conn = sqlite3.connect(dest)
    try:
        assert safe_conn.execute("SELECT * FROM t").fetchall() == [(1,)]
    finally:
        safe_conn.close()


def test_backup_excludes_uncommitted_transaction(tmp_path) -> None:
    """Снимок отражает только закоммиченное состояние — как и положено читателю."""
    src = tmp_path / "app.db"
    conn = sqlite3.connect(src)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()

    writer = sqlite3.connect(src)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t VALUES (2)")  # НЕ закоммичено

    try:
        dest = create_backup(src, tmp_path / "app.backup.db")
        backup_conn = sqlite3.connect(dest)
        try:
            rows = backup_conn.execute("SELECT * FROM t ORDER BY id").fetchall()
        finally:
            backup_conn.close()
        assert rows == [(1,)]  # только закоммиченная строка
    finally:
        writer.rollback()
        writer.close()
        conn.close()


def test_backup_rejects_corrupted_source_and_leaves_no_partial_file(tmp_path) -> None:
    src = tmp_path / "garbage.db"
    src.write_bytes(b"not a real sqlite database")
    dest = tmp_path / "out.db"

    with pytest.raises(BackupError):
        create_backup(src, dest)

    assert not dest.exists()
    assert list(tmp_path.glob("out.db.tmp-*")) == []


# --- restore_backup: целостность, миграции, эксклюзивность, безопасный откат --


def test_restore_succeeds_into_fresh_target(tmp_path) -> None:
    src = tmp_path / "app.db"
    _seed_db(src, rows=(1, 2, 3))
    backup = create_backup(src, tmp_path / "app.backup.db")

    target = tmp_path / "restored.db"
    restore_backup(backup, target)

    assert _source_ids(target) == ["s1", "s2", "s3"]
    assert (target.stat().st_mode & 0o777) == 0o600


def test_restore_rejects_corrupted_backup_and_leaves_target_untouched(tmp_path) -> None:
    target = tmp_path / "app.db"
    _seed_db(target, rows=(1,))
    original_bytes = target.read_bytes()

    corrupted_backup = tmp_path / "bad.backup.db"
    corrupted_backup.write_bytes(b"garbage, not a database")

    with pytest.raises(BackupError):
        restore_backup(corrupted_backup, target)

    assert target.read_bytes() == original_bytes
    assert list(tmp_path.glob("app.db.restoring-*")) == []


def test_restore_rejects_missing_migration_and_leaves_target_untouched(tmp_path) -> None:
    """Бэкап содержит применённую миграцию, которой нет в текущем migrations/."""
    mig = tmp_path / "migrations"
    mig.mkdir()
    _write(mig, "001_seed.sql", "CREATE TABLE seed (id INTEGER);")

    backup = tmp_path / "app.backup.db"
    migrate(backup, directory=mig)

    target = tmp_path / "app.db"
    _seed_db(target, rows=(1,))
    original_bytes = target.read_bytes()

    empty_mig = tmp_path / "migrations_empty"
    empty_mig.mkdir()  # текущая версия кода "не знает" 001_seed.sql

    with pytest.raises(BackupError, match=r"001_seed\.sql"):
        restore_backup(backup, target, directory=empty_mig)

    assert target.read_bytes() == original_bytes


def test_restore_rejects_changed_migration_checksum_and_leaves_target_untouched(tmp_path) -> None:
    """Бэкап и код содержат миграцию с одинаковым именем, но разным телом."""
    mig_a = tmp_path / "migrations_a"
    mig_a.mkdir()
    _write(mig_a, "001_seed.sql", "CREATE TABLE seed (id INTEGER);")

    backup = tmp_path / "app.backup.db"
    migrate(backup, directory=mig_a)

    mig_b = tmp_path / "migrations_b"
    mig_b.mkdir()
    _write(mig_b, "001_seed.sql", "CREATE TABLE seed (id INTEGER, extra TEXT);")

    target = tmp_path / "app.db"
    _seed_db(target, rows=(1,))
    original_bytes = target.read_bytes()

    with pytest.raises(BackupError, match=r"001_seed\.sql"):
        restore_backup(backup, target, directory=mig_b)

    assert target.read_bytes() == original_bytes


def test_verify_restorable_accepts_matching_migrations(tmp_path) -> None:
    mig = tmp_path / "migrations"
    mig.mkdir()
    _write(mig, "001_seed.sql", "CREATE TABLE seed (id INTEGER);")

    backup = tmp_path / "app.backup.db"
    migrate(backup, directory=mig)

    verify_restorable(backup, directory=mig)  # не поднимает исключение


def test_restore_rejects_when_target_is_locked_and_leaves_it_untouched(tmp_path) -> None:
    """Restore без остановленного writer'а: эксклюзивный доступ не получен — отказ."""
    target = tmp_path / "app.db"
    _seed_db(target, rows=(1,))
    original_bytes = target.read_bytes()

    backup = create_backup(target, tmp_path / "app.backup.db")

    blocker = sqlite3.connect(target, timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute("INSERT INTO sources (id, name, chat_id) VALUES ('locked', 'x', 9999)")
    try:
        with pytest.raises(BackupError, match="эксклюзивн"):
            restore_backup(backup, target)
        assert target.read_bytes() == original_bytes
    finally:
        blocker.rollback()
        blocker.close()

    # После освобождения блокировки restore проходит нормально.
    restore_backup(backup, target)
    assert _source_ids(target) == ["s1"]


def test_restore_removes_stale_wal_sidecars(tmp_path) -> None:
    """После restore рядом с целью не остаётся чужого -wal/-shm от старой базы."""
    target = tmp_path / "app.db"
    _seed_db(target, rows=(1,))
    backup = create_backup(target, tmp_path / "app.backup.db")

    # Эмулируем брошенные sidecar-файлы от предыдущей (иной) версии базы.
    (tmp_path / "app.db-wal").write_bytes(b"stale wal content")
    (tmp_path / "app.db-shm").write_bytes(b"stale shm content")

    restore_backup(backup, target)

    assert not (tmp_path / "app.db-wal").exists()
    assert not (tmp_path / "app.db-shm").exists()
