"""Migration runner: чистая база, идемпотентность, порядок, атомарный откат.

Реальные миграции берутся из `migrations/` (`MIGRATIONS_DIR`); краевые случаи
(битые/конфликтные/падающие миграции) — из временных каталогов, чтобы не портить
настоящие файлы.
"""

import shutil
import sqlite3

import pytest

from candidate_parser.storage.db import connect
from candidate_parser.storage.migrations import (
    MIGRATIONS_DIR,
    MigrationError,
    apply_migrations,
    discover_migrations,
    migrate,
)

# Таблицы, которые обязана создать 001_initial.sql (ARCHITECTURE §4).
EXPECTED_TABLES = {
    "sources",
    "source_cursors",
    "processed_messages",
    "candidates",
    "candidate_identifiers",
    "candidate_messages",
    "vacancy_matches",
    "talent_pool",
    "sent_reports",
    "webhook_nonces",
    "system_events",
    "analysis_rate_daily_counter",
    "analysis_rate_source_hourly_counter",
}


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r[0]) for r in rows}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _write(directory, name: str, sql: str) -> None:
    (directory / name).write_text(sql, encoding="utf-8")


# --- чистая база ------------------------------------------------------------


ALL_MIGRATIONS = [
    "001_initial.sql",
    "002_indexes.sql",
    "003_retention_index.sql",
    "004_processing_claim_status.sql",
    "005_author_and_ingestion_failed_status.sql",
    "006_url_and_attachment.sql",
    "007_prefilter_result.sql",
    "008_analysis_claim_status.sql",
    "009_sent_reports_history.sql",
    "010_candidate_index_claim_status.sql",
    "011_report_worker_claim_status.sql",
    "012_report_dry_run_status.sql",
    "013_analysis_rate_limits.sql",
    "014_analysis_error_detail.sql",
    "015_analysis_fair_selection_index.sql",
]


def test_clean_db_gets_full_schema(tmp_path) -> None:
    applied = migrate(tmp_path / "app.db")
    assert applied == ALL_MIGRATIONS

    conn = connect(tmp_path / "app.db")
    try:
        assert EXPECTED_TABLES <= _tables(conn)
        assert "schema_migrations" in _tables(conn)
        # 002 создаёт индексы поверх таблиц из 001 — их наличие доказывает порядок.
        assert _indexes(conn)
        recorded = {
            str(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")
        }
        assert recorded == set(ALL_MIGRATIONS)
    finally:
        conn.close()


def test_foreign_keys_enforced_on_real_schema(tmp_path) -> None:
    """Курсор с несуществующим source_id отклоняется FK-констрейнтом."""
    migrate(tmp_path / "app.db")
    conn = connect(tmp_path / "app.db")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO source_cursors (source_id) VALUES ('ghost')")
            conn.commit()
        conn.rollback()
    finally:
        conn.close()


# --- идемпотентность --------------------------------------------------------


def test_rerun_is_idempotent(tmp_path) -> None:
    db = tmp_path / "app.db"
    first = migrate(db)
    second = migrate(db)
    assert first == ALL_MIGRATIONS
    assert second == []  # второй прогон не применяет ничего повторно

    conn = connect(db)
    try:
        count = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert count == len(ALL_MIGRATIONS)  # версии не задублировались
    finally:
        conn.close()


# --- порядок ----------------------------------------------------------------


def test_discover_orders_by_numeric_prefix(tmp_path) -> None:
    _write(tmp_path, "002_second.sql", "CREATE TABLE b (id INTEGER);")
    _write(tmp_path, "001_first.sql", "CREATE TABLE a (id INTEGER);")
    _write(tmp_path, "010_tenth.sql", "CREATE TABLE c (id INTEGER);")
    versions = [m.version for m in discover_migrations(tmp_path)]
    assert versions == ["001_first.sql", "002_second.sql", "010_tenth.sql"]


def test_dependent_migration_applied_after_its_table(tmp_path) -> None:
    """Индекс во второй миграции ссылается на таблицу из первой: неверный порядок упал бы."""
    mig = tmp_path / "m"
    mig.mkdir()
    _write(mig, "001_table.sql", "CREATE TABLE items (id INTEGER, name TEXT);")
    _write(mig, "002_index.sql", "CREATE INDEX idx_items_name ON items (name);")
    applied = migrate(tmp_path / "app.db", directory=mig)
    assert applied == ["001_table.sql", "002_index.sql"]


# --- атомарный откат при ошибке ---------------------------------------------


def test_failed_migration_leaves_no_partial_schema(tmp_path) -> None:
    """Ошибка внутри миграции откатывает и её тело, и запись версии."""
    mig = tmp_path / "m"
    mig.mkdir()
    # Второй оператор валит миграцию: таблица уже создана первым оператором.
    _write(mig, "001_broken.sql", "CREATE TABLE dup (id INTEGER);\n" * 2)

    with pytest.raises(MigrationError):
        migrate(tmp_path / "app.db", directory=mig)

    conn = connect(tmp_path / "app.db")
    try:
        assert "dup" not in _tables(conn)  # частичной схемы не осталось
        recorded = conn.execute("SELECT version FROM schema_migrations").fetchall()
        assert recorded == []  # упавшая версия не записана
    finally:
        conn.close()


def test_earlier_migration_persists_when_later_fails(tmp_path) -> None:
    """Успешная первая миграция коммитится; падение второй не откатывает первую."""
    mig = tmp_path / "m"
    mig.mkdir()
    _write(mig, "001_good.sql", "CREATE TABLE good (id INTEGER);")
    _write(mig, "002_bad.sql", "CREATE TABLE also (id INTEGER);\nCREATE TABLE also (id INTEGER);\n")

    with pytest.raises(MigrationError):
        migrate(tmp_path / "app.db", directory=mig)

    conn = connect(tmp_path / "app.db")
    try:
        tables = _tables(conn)
        assert "good" in tables  # первая миграция закоммичена
        assert "also" not in tables  # вторая откатана целиком
        recorded = {str(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")}
        assert recorded == {"001_good.sql"}
    finally:
        conn.close()


def test_recovers_after_fixing_broken_migration(tmp_path) -> None:
    """После падения второй миграции исправленный файл применяется, первая не повторяется."""
    db = tmp_path / "app.db"
    mig = tmp_path / "m"
    mig.mkdir()
    _write(mig, "001_good.sql", "CREATE TABLE good (id INTEGER);")
    _write(mig, "002_bad.sql", "CREATE TABLE bad (id INTEGER);\nCREATE TABLE bad (id INTEGER);\n")
    with pytest.raises(MigrationError):
        migrate(db, directory=mig)

    _write(mig, "002_bad.sql", "CREATE TABLE fixed (id INTEGER);")  # чиним файл
    applied = migrate(db, directory=mig)
    assert applied == ["002_bad.sql"]  # применилась только вторая

    conn = connect(db)
    try:
        assert {"good", "fixed"} <= _tables(conn)
        recorded = {str(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")}
        assert recorded == {"001_good.sql", "002_bad.sql"}
    finally:
        conn.close()


# --- целостность применённых миграций (checksum) ----------------------------


def test_checksum_is_recorded(tmp_path) -> None:
    """Для каждой применённой миграции в журнал пишется SHA-256 её тела."""
    db = tmp_path / "app.db"
    migrate(db)
    expected = {m.version: m.checksum() for m in discover_migrations()}

    conn = connect(db)
    try:
        rows = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
    finally:
        conn.close()
    stored = {str(v): str(c) for v, c in rows}
    assert stored == expected
    assert all(len(c) == 64 for c in stored.values())  # sha256 hex


def test_changed_applied_migration_is_rejected(tmp_path) -> None:
    """Правка уже применённого файла валит повторный прогон понятной ошибкой."""
    db = tmp_path / "app.db"
    mig = tmp_path / "m"
    mig.mkdir()
    _write(mig, "001_seed.sql", "CREATE TABLE seed (id INTEGER);")
    assert migrate(db, directory=mig) == ["001_seed.sql"]

    _write(mig, "001_seed.sql", "CREATE TABLE seed (id INTEGER, extra TEXT);")  # тело изменилось
    with pytest.raises(MigrationError, match="изменилась после применения"):
        migrate(db, directory=mig)


def test_tampered_base_blocks_new_migration(tmp_path) -> None:
    """Целостность проверяется до применения новых: подмена базы не даёт им лечь поверх."""
    db = tmp_path / "app.db"
    mig = tmp_path / "m"
    mig.mkdir()
    _write(mig, "001_seed.sql", "CREATE TABLE seed (id INTEGER);")
    migrate(db, directory=mig)

    _write(mig, "001_seed.sql", "CREATE TABLE seed (id INTEGER, extra TEXT);")  # подмена
    _write(mig, "002_more.sql", "CREATE TABLE more (id INTEGER);")  # новая
    with pytest.raises(MigrationError):
        migrate(db, directory=mig)

    conn = connect(db)
    try:
        assert "more" not in _tables(conn)  # новая не применилась поверх подмены
    finally:
        conn.close()


# --- валидация набора миграций ----------------------------------------------


def test_bad_filename_is_rejected(tmp_path) -> None:
    _write(tmp_path, "initial.sql", "CREATE TABLE a (id INTEGER);")  # без префикса NNN_
    with pytest.raises(MigrationError):
        discover_migrations(tmp_path)


def test_duplicate_prefix_is_rejected(tmp_path) -> None:
    _write(tmp_path, "001_a.sql", "CREATE TABLE a (id INTEGER);")
    _write(tmp_path, "001_b.sql", "CREATE TABLE b (id INTEGER);")
    with pytest.raises(MigrationError):
        discover_migrations(tmp_path)


# --- 009: миграция sent_reports на append-only историю (Phase 7.3) ----------


def test_migration_009_preserves_sent_reports_history(tmp_path) -> None:
    """Старые строки `sent_reports` (одна на пару, `UNIQUE(candidate_id, vacancy_id)`)
    не теряются при пересборке: `telegram_message_id IS NOT NULL` → `status='sent'`,
    `IS NULL` (зависшая, никогда не отправленная строка) → `status='pending'`,
    `claimed_at` берёт старый `created_at` (то же мгновение, что `claim()` в обеих
    схемах — requirement 4 задачи «мигрируй без потери»)."""
    old_dir = tmp_path / "pre_009"
    old_dir.mkdir()
    for name in ALL_MIGRATIONS:
        if name == "009_sent_reports_history.sql":
            continue
        shutil.copy(MIGRATIONS_DIR / name, old_dir / name)

    db = tmp_path / "app.db"
    migrate(db, directory=old_dir)  # реальные 001-008, БЕЗ 009

    conn = connect(db)
    try:
        conn.execute("INSERT INTO candidates (id, telegram_user_id) VALUES (1, 555)")
        conn.execute(
            "INSERT INTO sent_reports "
            "(id, candidate_id, vacancy_id, message_id, telegram_message_id, "
            "sent_at, created_at) VALUES "
            "(1, 1, 'vac_sent', 10, 777, '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
        )
        conn.execute(
            "INSERT INTO sent_reports "
            "(id, candidate_id, vacancy_id, message_id, telegram_message_id, "
            "sent_at, created_at) VALUES "
            "(2, 1, 'vac_stuck', 11, NULL, NULL, '2026-01-02T00:00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    # Реальный migrations/ уже содержит 001-008 (те же файлы, тот же checksum) + 009:
    # применится только 009, ровно как при апгрейде продовой базы.
    applied = migrate(db, directory=MIGRATIONS_DIR)
    assert applied == ["009_sent_reports_history.sql"]

    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT id, fingerprint, status, telegram_message_id, sent_at, "
            "error_code, claimed_at FROM sent_reports ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 2  # ни одна строка не потеряна

    sent_row = rows[0]
    assert sent_row[1] is None  # fingerprint не существовал в старой схеме
    assert sent_row[2] == "sent"
    assert sent_row[3] == 777  # telegram_message_id сохранён
    assert sent_row[4] == "2026-01-01T00:00:00"  # sent_at сохранён
    assert sent_row[5] is None  # error_code не существовал в старой схеме
    assert sent_row[6] == "2026-01-01T00:00:00"  # claimed_at == старый created_at

    stuck_row = rows[1]
    assert stuck_row[2] == "pending"  # зависшая строка, а не потерянная
    assert stuck_row[3] is None
    assert stuck_row[4] is None
    assert stuck_row[6] == "2026-01-02T00:00:00"


def test_apply_migrations_reuses_open_connection(tmp_path) -> None:
    """`apply_migrations` работает на уже открытом соединении (для будущей оркестрации)."""
    conn = connect(tmp_path / "app.db")
    try:
        applied = apply_migrations(conn)
        assert applied == ALL_MIGRATIONS
        assert EXPECTED_TABLES <= _tables(conn)
    finally:
        conn.close()
