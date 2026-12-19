"""Backup/restore SQLite через Online Backup API (ADR-0004, `BUILD_SPEC §13.6`).

Разовая административная операция оператора, не постоянный сервис: запускается
через `scripts/backup_db.py`/`scripts/restore_db.py`, пока писатель (parser)
остановлен. Сюда не входит расписание, ротация или облачная выгрузка — это
чистый примитив «снять снимок» / «восстановить снимок» с safety-гарантиями:

* **не файловая копия.** ``sqlite3.Connection.backup()`` — обвязка над SQLite
  Online Backup API, консистентна с живым writer'ом в WAL-режиме (наивный
  ``cp app.db backup.db`` без ``-wal``/``-shm`` может дать недействительный или
  неполный снимок — потерянные закоммиченные страницы из WAL);
* **integrity_check до публикации.** снимок сначала пишется во временный файл,
  затем проверяется ``PRAGMA integrity_check`` и только потом атомарно
  (``os.replace``) занимает целевой путь — частично записанный или битый файл
  никогда не виден под финальным именем;
* **restore не портит текущую базу при ошибке.** восстановление тоже собирается
  во временном файле рядом с целью; целевой путь заменяется только одним
  атомарным ``os.replace`` в самом конце, после ВСЕХ проверок — любая ошибка до
  этого момента (битый бэкап, несовместимые миграции, занятая база) оставляет
  текущий файл нетронутым;
* **эксклюзивность перед заменой.** прежде чем тронуть целевой файл, restore
  пытается захватить ``BEGIN EXCLUSIVE`` на отдельном соединении к нему: если
  writer ещё не остановлен и держит открытую транзакцию, SQLite немедленно
  вернёт «database is locked» вместо тихой гонки;
* **права 0600.** бэкап и восстановленный файл содержат PII кандидатов
  (SECURITY.md §7) — права выставляются явно, до попадания под финальное имя.

Здесь синхронный ``sqlite3``, как и в ``migrations.py``: это не рантайм-путь
Telethon, блокировать нечего.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from candidate_parser.storage.db import BUSY_TIMEOUT_MS
from candidate_parser.storage.migrations import (
    MIGRATIONS_DIR,
    applied_migrations,
    discover_migrations,
)

# SECURITY.md §7: «бэкап SQLite содержит PII: права 0600, хранение ограниченное».
BACKUP_FILE_MODE = 0o600


class BackupError(Exception):
    """Бэкап или restore нельзя выполнить безопасно."""


def _verify_integrity(path: Path) -> None:
    """Поднимает :class:`BackupError`, если файл не открывается или не проходит
    ``PRAGMA integrity_check``. Ловит и «не SQLite файл вообще» (битые/обрезанные
    бэкапы), и «открывается, но повреждены страницы»."""
    try:
        conn = sqlite3.connect(path)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"{path} не является валидной SQLite базой: {exc}") from exc
    if row is None or row[0] != "ok":
        detail = row[0] if row else "нет результата"
        raise BackupError(f"{path} не прошёл integrity_check: {detail}")


def _set_owner_only(path: Path) -> None:
    os.chmod(path, BACKUP_FILE_MODE)


def _backup_to(source_path: Path, dest_path: Path) -> None:
    """Копирует БД через SQLite Online Backup API (не файловая операция).

    Общий примитив для снятия бэкапа и для сборки временного файла restore:
    оба случая — «согласованный снимок одной SQLite базы в другую», а не
    побайтовое копирование, которое под WAL может дать неполный снимок.
    Любая ошибка SQLite (битый источник, недоступный путь) поднимается как
    :class:`BackupError` — единая точка отказа для вызывающего кода.
    """
    try:
        src_conn = sqlite3.connect(source_path)
        try:
            src_conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            dest_conn = sqlite3.connect(dest_path)
            try:
                src_conn.backup(dest_conn)
            finally:
                dest_conn.close()
        finally:
            src_conn.close()
    except sqlite3.Error as exc:
        raise BackupError(f"не удалось скопировать {source_path} в {dest_path}: {exc}") from exc


def _remove_wal_sidecars(path: Path) -> None:
    """Удаляет ``-wal``/``-shm`` рядом с ``path``, если остались от прежней базы.

    После замены основного файла базы старый WAL (если не почищен) физически
    относится к другому содержимому — SQLite не должен пытаться проиграть его
    поверх восстановленных данных.
    """
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def create_backup(source_path: str | Path, dest_path: str | Path) -> Path:
    """Снимает согласованный бэкап (в т.ч. при активном WAL-writer'е) в ``dest_path``.

    Пишет во временный файл рядом с ``dest_path``, проверяет целостность,
    выставляет права 0600 и публикует результат атомарным ``os.replace``.
    При любой ошибке временный файл удаляется, ``dest_path`` не создаётся
    и не изменяется.
    """
    source_path = Path(source_path)
    dest_path = Path(dest_path)
    tmp_path = dest_path.with_name(f"{dest_path.name}.tmp-{os.getpid()}")

    try:
        _backup_to(source_path, tmp_path)
        _verify_integrity(tmp_path)
        _set_owner_only(tmp_path)
        os.replace(tmp_path, dest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest_path


def verify_restorable(backup_path: str | Path, *, directory: Path = MIGRATIONS_DIR) -> None:
    """Проверяет, что бэкап целостен и его применённые миграции совместимы с
    текущим кодом, прежде чем разрешить restore.

    «Совместимы» — каждая версия, применённая в бэкапе, существует в текущем
    каталоге ``migrations/`` с тем же SHA-256, что был записан в момент её
    применения. Восстановление базы с миграцией, которой в этой версии кода
    нет (или чьё тело с тех пор поменялось), недопустимо: код и схема разъедутся
    молча. Поднимает :class:`BackupError`, ничего не изменяя на диске.
    """
    backup_path = Path(backup_path)
    _verify_integrity(backup_path)

    conn = sqlite3.connect(backup_path)
    try:
        backup_versions = applied_migrations(conn)
    finally:
        conn.close()

    current = {m.version: m.checksum() for m in discover_migrations(directory)}
    for version, checksum in backup_versions.items():
        if version not in current:
            raise BackupError(
                f"бэкап содержит применённую миграцию {version}, которой нет в "
                "текущем migrations/ — восстановление в эту версию кода отменено"
            )
        if current[version] != checksum:
            raise BackupError(
                f"миграция {version} в бэкапе отличается от текущего файла "
                "(SHA-256 не совпадает) — restore отменён"
            )


def _assert_exclusive_access(path: Path) -> None:
    """Требует эксклюзивный доступ к ``path`` непосредственно перед заменой.

    Открывает отдельное соединение с ``timeout=0`` и берёт ``BEGIN EXCLUSIVE``:
    если writer (ещё не остановленный parser) держит открытую транзакцию,
    SQLite немедленно возвращает «database is locked» вместо ожидания или
    молчаливой гонки. Если целевого файла ещё нет — эксклюзивности требовать
    не от чего.
    """
    if not path.exists():
        return
    conn = sqlite3.connect(path, timeout=0)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise BackupError(
            f"нет эксклюзивного доступа к {path}: база похоже ещё используется "
            "(остановите сервис перед restore)"
        ) from exc
    finally:
        conn.close()


def restore_backup(
    backup_path: str | Path,
    target_path: str | Path,
    *,
    directory: Path = MIGRATIONS_DIR,
) -> None:
    """Восстанавливает ``target_path`` из ``backup_path``.

    Порядок: 1) целостность и совместимость миграций бэкапа —
    :func:`verify_restorable`; 2) копия бэкапа во временный файл рядом с целью,
    права 0600; 3) эксклюзивный доступ к ``target_path``; 4) атомарный
    ``os.replace``; 5) чистка возможных чужих ``-wal``/``-shm`` рядом с целью.

    Предполагает, что вызывающий уже остановил writer (CLI-обвязка обязана
    это гарантировать) — шаг 3 проверяет это технически, а не только
    процедурно. Любая ошибка до финального ``os.replace`` оставляет
    ``target_path`` полностью нетронутым.
    """
    backup_path = Path(backup_path)
    target_path = Path(target_path)

    verify_restorable(backup_path, directory=directory)

    tmp_path = target_path.with_name(f"{target_path.name}.restoring-{os.getpid()}")
    try:
        _backup_to(backup_path, tmp_path)
        _set_owner_only(tmp_path)
        _assert_exclusive_access(target_path)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    _remove_wal_sidecars(target_path)
