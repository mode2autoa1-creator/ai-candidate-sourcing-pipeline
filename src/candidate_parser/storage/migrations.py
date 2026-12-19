"""Последовательный runner миграций ``migrations/*.sql`` (ADR-0004).

Свой runner на сыром SQL — ни Alembic, ни ORM. Свойства:

* **по порядку** — файлы сортируются по числовому префиксу (``001_...``, ``002_...``);
* **атомарно** — версия и тело миграции применяются в одной транзакции; ошибка
  откатывает миграцию целиком (``executescript`` атомарен при ``autocommit=False``,
  см. :func:`candidate_parser.storage.db.connect`), частичной схемы не остаётся;
* **идемпотентно** — уже применённые версии перечислены в таблице
  ``schema_migrations`` и пропускаются; повторный прогон ничего не меняет;
* **неизменяемо** — для каждой применённой миграции хранится SHA-256 её тела;
  если файл потом отредактировали, повторный прогон падает понятной ошибкой.
  Миграции append-only: правку вносят новой миграцией, а не изменением старой.

Имена миграций не подставляются в SQL как значения; тела ``.sql`` — наши файлы,
не пользовательский ввод. Содержимое базы и персональные данные не логируются.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from candidate_parser.storage.db import connect

# migrations.py лежит в src/candidate_parser/storage/ → четыре уровня до корня.
MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "migrations"

# NNN_имя.sql: числовой префикс задаёт порядок, имя — только для человека.
_FILENAME_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")

# Журнал применённых миграций. Bootstrap-таблица, сама не версионируется.
# checksum — SHA-256 тела на момент применения (защита от правки задним числом).
_CREATE_SCHEMA_MIGRATIONS = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    TEXT PRIMARY KEY,
    checksum   TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
)
"""


class MigrationError(Exception):
    """Миграции нельзя применить безопасно: битое имя, дубль префикса или ошибка SQL."""


@dataclass(frozen=True)
class Migration:
    """Одна миграция: имя файла как версия и путь к телу."""

    version: str
    path: Path

    def read_sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    def checksum(self) -> str:
        """SHA-256 тела миграции (hex). Стабилен при неизменном файле."""
        return hashlib.sha256(self.read_sql().encode("utf-8")).hexdigest()


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Находит и упорядочивает миграции в каталоге.

    Порядок — по числовому префиксу. Битое имя или два файла с одинаковым
    префиксом (неоднозначный порядок) — ошибка: лучше упасть на старте, чем
    применить миграции в непредсказуемой последовательности.
    """
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        match = _FILENAME_RE.match(path.name)
        if match is None:
            raise MigrationError(f"имя миграции не по формату NNN_name.sql: {path.name}")
        migrations.append(Migration(version=path.name, path=path))

    prefixes = [m.version[:3] for m in migrations]
    if len(set(prefixes)) != len(prefixes):
        raise MigrationError("две миграции с одинаковым числовым префиксом: порядок неоднозначен")
    return migrations


def applied_migrations(conn: sqlite3.Connection) -> dict[str, str]:
    """Возвращает применённые миграции как ``{version: checksum}``.

    Создаёт журнал ``schema_migrations`` при первом обращении.
    """
    conn.execute(_CREATE_SCHEMA_MIGRATIONS)
    conn.commit()
    rows = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
    return {str(version): str(checksum) for version, checksum in rows}


def apply_migrations(
    conn: sqlite3.Connection, *, directory: Path = MIGRATIONS_DIR
) -> list[str]:
    """Применяет неприменённые миграции по порядку в открытом соединении.

    Возвращает список версий, применённых в этом вызове (пустой — если всё уже
    актуально). Требует соединение из :func:`candidate_parser.storage.db.connect`
    (``autocommit=False``), иначе атомарность не гарантируется.

    Сначала проверяет целостность уже применённых миграций (checksum), и только
    потом применяет новые: изменённый задним числом файл валит запуск ДО того,
    как поверх него ляжет что-то новое.
    """
    done = applied_migrations(conn)
    discovered = discover_migrations(directory)

    for migration in discovered:
        if migration.version in done and done[migration.version] != migration.checksum():
            raise MigrationError(
                f"миграция {migration.version} изменилась после применения "
                "(SHA-256 тела не совпадает с журналом): миграции неизменяемы — "
                "добавьте новую миграцию вместо правки старой"
            )

    newly_applied: list[str] = []
    for migration in discovered:
        if migration.version in done:
            continue
        try:
            conn.execute(
                "INSERT INTO schema_migrations (version, checksum) VALUES (?, ?)",
                (migration.version, migration.checksum()),
            )
            conn.executescript(migration.read_sql())
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            raise MigrationError(f"миграция {migration.version} не применена: {exc}") from exc
        newly_applied.append(migration.version)
    return newly_applied


def migrate(path: str | Path, *, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Открывает базу по пути, применяет миграции и закрывает соединение.

    Точка входа для запуска при старте процесса. Возвращает применённые версии.
    """
    conn = connect(path)
    try:
        return apply_migrations(conn, directory=directory)
    finally:
        conn.close()
