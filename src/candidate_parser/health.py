"""Docker `HEALTHCHECK` entry point.

`Dockerfile`:

```
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \\
    CMD ["python", "-m", "candidate_parser.health"]
```

Локальный, без HTTP-порта и без сети (BUILD_SPEC §3.2 запрещает поднимать
веб-сервер ради healthcheck — у parser нет входящих запросов). Проверяет
РОВНО два факта, оба безопасны для короткоживущего процесса без event loop:

1. **Свежесть heartbeat** (`services/heartbeat.py::run_heartbeat_worker` —
   отдельный, независимый от остальных четырёх периодический таск основного
   процесса пишет текущий UTC timestamp в файл). Протухший/отсутствующий
   heartbeat означает, что event loop основного процесса завис или процесс
   не запущен вовсе — не важно, из-за чего.
2. **Читаемость SQLite** (`DATABASE_PATH`, `PRAGMA quick_check`) — синхронное
   `sqlite3` (stdlib), не `aiosqlite`: это одноразовый короткоживущий CLI-
   вызов Docker, а не часть event loop приложения, асинхронность здесь не
   нужна и добавила бы зависимость без пользы.

**Что этот модуль НИКОГДА не делает** (requirement задачи): не открывает
сетевых соединений/портов, не читает `TELEGRAM_API_HASH`/`PARSER_N8N_HMAC_SECRET`/
любой другой секрет из окружения, не читает содержимое сообщений/кандидатов
(PII) — только существование/возраст heartbeat-файла и структурную
целостность файла БД. `HealthCheckError` несёт только БЕЗОПАСНУЮ категорию
причины (`"heartbeat stale"`/`"database unreachable"`/...), никогда текст
исключения/путь/содержимое — тот же принцип, что `error_code` по всему
проекту (SECURITY.md §5).

Читает из окружения ТОЛЬКО операционные, не секретные переменные:
`HEARTBEAT_PATH`, `HEARTBEAT_INTERVAL_SECONDS` (тот же дефолт-приём, что у
`bootstrap.py::load_app_config` — если не заданы, использует те же значения
по умолчанию, что и heartbeat-воркер) и `DATABASE_PATH`. Не вызывает
`bootstrap.load_app_config` целиком — тот требует Telegram/n8n credentials,
которых этому короткому CLI не нужно и не должно быть видно.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

# Те же дефолты, что `services/heartbeat.py`/`bootstrap.py` — если оператор
# ничего не переопределил, `health.py` обязан проверять ТО ЖЕ место, куда
# реально пишет воркер, без рассинхронизации. `/tmp` — намеренно: единственный
# writable путь при `read_only: true` (`docker-compose.yml`, `tmpfs: /tmp`),
# однопользовательский контейнер без других процессов — не тот же риск
# «предсказуемое имя в разделяемом /tmp», для которого предостерегает S108.
DEFAULT_HEARTBEAT_PATH = "/tmp/candidate_parser.heartbeat"  # noqa: S108
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 20.0

# Во сколько раз возраст heartbeat обязан превысить настроенный интервал
# записи, чтобы считаться протухшим — не 1x: единичный джиттер планировщика
# ОС/GC-пауза под нагрузкой не должна дать ложный "unhealthy" на границе
# ровно одного пропущенного тика. Несколько подряд пропущенных тиков — уже
# реальный признак зависшего event loop.
STALE_MULTIPLIER = 4.0


class HealthCheckError(Exception):
    """Безопасная (без PII/секретов/текста исключения) причина отказа."""


def _positive_float(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _heartbeat_path() -> Path:
    return Path(os.environ.get("HEARTBEAT_PATH") or DEFAULT_HEARTBEAT_PATH)


def _heartbeat_max_age_seconds() -> float:
    interval = _positive_float(
        os.environ.get("HEARTBEAT_INTERVAL_SECONDS"), DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    )
    return interval * STALE_MULTIPLIER


def check_heartbeat(*, now: datetime | None = None) -> None:
    """Бросает `HealthCheckError`, если heartbeat отсутствует, повреждён или
    старше допустимого возраста. `now` — точка внедрения для тестов."""
    path = _heartbeat_path()
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HealthCheckError("heartbeat file missing or unreadable") from exc
    try:
        written_at = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise HealthCheckError("heartbeat file malformed") from exc
    age_seconds = ((now or datetime.now(UTC)) - written_at).total_seconds()
    if age_seconds > _heartbeat_max_age_seconds():
        raise HealthCheckError("heartbeat stale")


def check_database() -> None:
    """Бросает `HealthCheckError`, если `DATABASE_PATH` не задан, файл
    недоступен, либо `PRAGMA quick_check` не возвращает `ok`."""
    path = os.environ.get("DATABASE_PATH")
    if not path:
        raise HealthCheckError("DATABASE_PATH not configured")
    try:
        # mode=ro: healthcheck никогда не пишет и не блокирует единственный
        # writer (ADR-0004) — read-only URI-подключение, отдельное от
        # основного `aiosqlite.Connection` процесса.
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise HealthCheckError("database unreachable") from exc
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
        if row is None or row[0] != "ok":
            raise HealthCheckError("database integrity check failed")
    except sqlite3.Error as exc:
        raise HealthCheckError("database unreachable") from exc
    finally:
        conn.close()


def check() -> None:
    """Полная проверка. Ничего не возвращает при успехе, бросает
    `HealthCheckError` при первом провалившемся факте."""
    check_heartbeat()
    check_database()


def main() -> int:
    try:
        check()
    except HealthCheckError as exc:
        print(f"unhealthy: {exc}")
        return 1
    print("healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
