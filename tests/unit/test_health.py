"""`candidate_parser.health` — Docker `HEALTHCHECK CMD` (Phase 8).

Синхронный, offline: реальные временные файлы (`tmp_path`) и реальный
временный SQLite (`sqlite3` stdlib — этот модуль сознательно не использует
`aiosqlite`, см. докстринг модуля), без сети/Telegram/n8n/DeepSeek. Каждый
тест читает и пишет ТОЛЬКО `os.environ["HEARTBEAT_PATH"]`/
`os.environ["HEARTBEAT_INTERVAL_SECONDS"]`/`os.environ["DATABASE_PATH"]` —
никогда `TELEGRAM_*`/`PARSER_N8N_HMAC_SECRET` (requirement задачи: healthcheck
не должен принимать/читать credentials).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from candidate_parser.health import (
    STALE_MULTIPLIER,
    HealthCheckError,
    check,
    check_database,
    check_heartbeat,
    main,
)


def _write_heartbeat(path, *, age_seconds: float = 0.0) -> None:
    written_at = datetime.now(UTC) - timedelta(seconds=age_seconds)
    path.write_text(written_at.isoformat(), encoding="utf-8")


def _real_sqlite_file(path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()


# --- check_heartbeat ----------------------------------------------------------


def test_check_heartbeat_passes_for_fresh_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "heartbeat"
    _write_heartbeat(path, age_seconds=1.0)
    monkeypatch.setenv("HEARTBEAT_PATH", str(path))

    check_heartbeat()  # не бросает


def test_check_heartbeat_fails_when_file_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HEARTBEAT_PATH", str(tmp_path / "does-not-exist"))
    with pytest.raises(HealthCheckError, match="missing or unreadable"):
        check_heartbeat()


def test_check_heartbeat_fails_when_stale(tmp_path, monkeypatch) -> None:
    path = tmp_path / "heartbeat"
    monkeypatch.setenv("HEARTBEAT_PATH", str(path))
    monkeypatch.setenv("HEARTBEAT_INTERVAL_SECONDS", "10")
    _write_heartbeat(path, age_seconds=10 * STALE_MULTIPLIER + 1)

    with pytest.raises(HealthCheckError, match="stale"):
        check_heartbeat()


def test_check_heartbeat_passes_just_under_the_staleness_threshold(tmp_path, monkeypatch) -> None:
    path = tmp_path / "heartbeat"
    monkeypatch.setenv("HEARTBEAT_PATH", str(path))
    monkeypatch.setenv("HEARTBEAT_INTERVAL_SECONDS", "10")
    _write_heartbeat(path, age_seconds=10 * STALE_MULTIPLIER - 1)

    check_heartbeat()  # не бросает


def test_check_heartbeat_fails_for_malformed_content(tmp_path, monkeypatch) -> None:
    path = tmp_path / "heartbeat"
    path.write_text("not a timestamp", encoding="utf-8")
    monkeypatch.setenv("HEARTBEAT_PATH", str(path))

    with pytest.raises(HealthCheckError, match="malformed"):
        check_heartbeat()


def test_check_heartbeat_uses_default_path_when_env_unset(tmp_path, monkeypatch) -> None:
    """Не переопределяем HEARTBEAT_PATH — читает дефолт `/tmp/...`, который
    заведомо не существует в тестовом окружении CI/песочницы; проверяем
    только то, что отсутствие env-переменной не роняет саму функцию иначе,
    чем ожидаемым `HealthCheckError`."""
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    with pytest.raises(HealthCheckError):
        check_heartbeat()


def test_check_heartbeat_default_interval_used_when_env_invalid(tmp_path, monkeypatch) -> None:
    """Невалидное `HEARTBEAT_INTERVAL_SECONDS` не должно уронить сам
    healthcheck исключением парсинга — тихо используется дефолт (тот же
    приём, что и остальной парсинг конфигурации: безопасный дефолт лучше,
    чем упавший процесс healthcheck по вине опечатки)."""
    path = tmp_path / "heartbeat"
    monkeypatch.setenv("HEARTBEAT_PATH", str(path))
    monkeypatch.setenv("HEARTBEAT_INTERVAL_SECONDS", "not-a-number")
    _write_heartbeat(path, age_seconds=1.0)

    check_heartbeat()  # использует DEFAULT_HEARTBEAT_INTERVAL_SECONDS, не бросает


# --- check_database ------------------------------------------------------------


def test_check_database_passes_for_valid_sqlite_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "app.db"
    _real_sqlite_file(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))

    check_database()  # не бросает


def test_check_database_fails_when_path_not_set(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    with pytest.raises(HealthCheckError, match="not configured"):
        check_database()


def test_check_database_fails_when_file_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "does-not-exist.db"))
    with pytest.raises(HealthCheckError, match="unreachable"):
        check_database()


def test_check_database_fails_for_corrupted_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "corrupted.db"
    path.write_bytes(b"not a sqlite file at all, just garbage bytes" * 10)
    monkeypatch.setenv("DATABASE_PATH", str(path))

    with pytest.raises(HealthCheckError):
        check_database()


def test_check_database_does_not_write_to_the_file(tmp_path, monkeypatch) -> None:
    """mode=ro: healthcheck не должен становиться вторым writer'ом
    (ADR-0004, единственный writer — основной процесс)."""
    path = tmp_path / "app.db"
    _real_sqlite_file(path)
    before = path.stat().st_mtime_ns
    monkeypatch.setenv("DATABASE_PATH", str(path))

    check_database()

    assert path.stat().st_mtime_ns == before


# --- check (полная проверка) + main() -----------------------------------------


def test_check_passes_when_both_facts_are_healthy(tmp_path, monkeypatch) -> None:
    heartbeat_path = tmp_path / "heartbeat"
    _write_heartbeat(heartbeat_path, age_seconds=1.0)
    db_path = tmp_path / "app.db"
    _real_sqlite_file(db_path)
    monkeypatch.setenv("HEARTBEAT_PATH", str(heartbeat_path))
    monkeypatch.setenv("DATABASE_PATH", str(db_path))

    check()  # не бросает


def test_check_fails_on_heartbeat_before_even_checking_database(tmp_path, monkeypatch) -> None:
    """Порядок проверки детерминирован: heartbeat первым — самый дешёвый и
    самый частый источник отказа (event loop завис)."""
    monkeypatch.setenv("HEARTBEAT_PATH", str(tmp_path / "does-not-exist"))
    monkeypatch.delenv("DATABASE_PATH", raising=False)

    with pytest.raises(HealthCheckError, match="heartbeat"):
        check()


def test_main_returns_zero_and_prints_healthy(tmp_path, monkeypatch, capsys) -> None:
    heartbeat_path = tmp_path / "heartbeat"
    _write_heartbeat(heartbeat_path, age_seconds=1.0)
    db_path = tmp_path / "app.db"
    _real_sqlite_file(db_path)
    monkeypatch.setenv("HEARTBEAT_PATH", str(heartbeat_path))
    monkeypatch.setenv("DATABASE_PATH", str(db_path))

    exit_code = main()

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == "healthy"


def test_main_returns_one_and_prints_safe_reason_on_failure(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HEARTBEAT_PATH", str(tmp_path / "does-not-exist"))

    exit_code = main()

    assert exit_code == 1
    out = capsys.readouterr().out.strip()
    assert out.startswith("unhealthy:")


# --- requirement задачи: без HTTP/сети/credentials/PII -------------------------


def test_health_module_never_reads_secret_env_vars(tmp_path, monkeypatch) -> None:
    """Полный успешный прогон `check()` при заданных (но никогда не читаемых
    этим модулем) секретах в окружении — сам факт их присутствия не должен
    влиять на исход, а модуль не должен падать при обращении к ним (он к ним
    просто никогда не обращается)."""
    heartbeat_path = tmp_path / "heartbeat"
    _write_heartbeat(heartbeat_path, age_seconds=1.0)
    db_path = tmp_path / "app.db"
    _real_sqlite_file(db_path)
    monkeypatch.setenv("HEARTBEAT_PATH", str(heartbeat_path))
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("TELEGRAM_API_HASH", "sentinel-should-never-be-read")
    monkeypatch.setenv("PARSER_N8N_HMAC_SECRET", "sentinel-should-never-be-read")

    check()  # не бросает, секреты не участвуют в проверке


def test_health_module_has_no_socket_or_http_imports() -> None:
    """Статическая гарантия (requirement «без HTTP-порта, без сети»): модуль
    не импортирует ничего сетевого — грубая, но честная защита от будущего
    регресса (кто-то по ошибке добавит `requests`/`httpx`/`socket`)."""
    import candidate_parser.health as health_module

    source = health_module.__file__
    assert source is not None
    with open(source, encoding="utf-8") as f:
        text = f.read()
    for forbidden in ("import socket", "import httpx", "import requests", "aiohttp"):
        assert forbidden not in text
