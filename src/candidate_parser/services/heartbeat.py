"""Heartbeat writer: сигнал «процесс жив» для `candidate_parser.health`
(Docker `HEALTHCHECK`, `Dockerfile`).

Пятый периодический таск, полностью независимый от остальных четырёх
(`ingestion`/`analysis`/`candidate_index`/`report`): не трогает
`WriteCoordinator`/SQLite и ничего от них не требует — единственная его
ответственность — периодически записывать текущий UTC ISO timestamp в файл
(`HEARTBEAT_PATH`, по умолчанию `/tmp/candidate_parser.heartbeat` — writable
`tmpfs`-volume при `read_only: true`, `docker-compose.yml`). `candidate_parser.
health` читает этот файл ОТДЕЛЬНЫМ процессом (Docker `HEALTHCHECK CMD`) и
сравнивает его возраст с порогом — если event loop завис (по любой причине),
heartbeat перестаёт обновляться, и через несколько пропущенных тиков
healthcheck начинает сообщать «unhealthy», запуская `restart: unless-stopped`.

Ничего не логирует, ничего не читает из SQLite/сети/credentials — самый
простой из пяти воркеров этого приложения, специально: сигнал «процесс жив»
не должен зависеть от того, что именно сломалось у остальных четырёх.

Запись атомарна (`os.replace`, через `Path.replace`, POSIX-атомарный
`rename` на одной файловой системе — `tmpfs`, `docker-compose.yml`): пишет
во временный файл рядом, затем переименовывает — `candidate_parser.health`
никогда не читает наполовину записанный файл.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

SleepFunc = Callable[[float], Awaitable[None]]


def _write_heartbeat_sync(path: str) -> None:
    target = Path(path)
    tmp = target.parent / f"{target.name}.tmp"
    tmp.write_text(datetime.now(UTC).isoformat(), encoding="utf-8")
    tmp.replace(target)


async def write_heartbeat(path: str) -> None:
    """Пишет один heartbeat. Синхронный файловый I/O вынесен в поток
    (`asyncio.to_thread`), чтобы не блокировать event loop Telethon даже на
    время короткой записи."""
    await asyncio.to_thread(_write_heartbeat_sync, path)


async def _run_periodic_heartbeat(
    path: str, *, interval_seconds: float, sleep: SleepFunc
) -> None:
    while True:
        await write_heartbeat(path)
        await sleep(interval_seconds)


class HeartbeatWorkerHandle:
    """Дескриптор запущенного `run_heartbeat_worker`. Тот же приём, что у
    остальных четырёх `*_worker.py`."""

    def __init__(self, *, task: asyncio.Task[None]) -> None:
        self._task = task

    @property
    def task(self) -> asyncio.Task[None]:
        return self._task

    async def shutdown(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


async def run_heartbeat_worker(
    *,
    path: str,
    interval_seconds: float,
    sleep: SleepFunc = asyncio.sleep,
) -> HeartbeatWorkerHandle:
    """Пишет heartbeat один раз немедленно (свежий с первой секунды запуска,
    не ждёт первого `interval_seconds`), затем запускает периодическую задачу.

    Сбой самой первой записи (например, `HEARTBEAT_PATH` в незаписываемом
    каталоге — ошибка конфигурации, не переходное состояние) пробрасывается
    вызывающему коду (`bootstrap()`) как есть — тот же принцип частичного
    startup failure, что и у остальных воркеров: неработающий heartbeat
    означает, что healthcheck ВСЕГДА будет падать, лучше остановить запуск
    сразу, чем молча деградировать операционный сигнал.
    """
    await write_heartbeat(path)
    task = asyncio.create_task(
        _run_periodic_heartbeat(path, interval_seconds=interval_seconds, sleep=sleep)
    )
    return HeartbeatWorkerHandle(task=task)
