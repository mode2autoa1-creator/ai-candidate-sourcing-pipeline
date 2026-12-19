"""`services/heartbeat.py` — пятый, независимый периодический таск (Phase 8).

Никакого SQLite/сети — чистый файловый I/O, но тесты живут рядом с
остальными `*_worker.py` (`tests/integration/`) для единообразия по
конвенции этого проекта (worker-тесты — `integration/`, независимо от того,
трогают ли они SQLite).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from candidate_parser.services.heartbeat import run_heartbeat_worker, write_heartbeat


class FakeSleep:
    """Тот же приём, что `FakeSleep` в остальных `*_worker.py` тестах:
    блокируется на своём `Event` до `advance()`."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self._current = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        gate = asyncio.Event()
        self._current = gate
        await gate.wait()

    def advance(self) -> None:
        self._current.set()


async def _wait_until(predicate, *, description: str) -> None:
    # `write_heartbeat` уходит через `asyncio.to_thread` (реальный OS-поток,
    # не только event loop) — `asyncio.sleep(0)` уступает управление только
    # готовым callback'ам ЭТОГО loop'а и не гарантирует, что ОС вообще даст
    # фоновому потоку квант времени до завершения всех 2000 итераций. Под
    # ограниченным CPU (CI-раннер/контейнер) это давало реальные обрывы —
    # `sleep(0.001)` заставляет event loop реально отдать время планировщику
    # ОС на каждой итерации (тот же приём, что уже в test_bootstrap.py/
    # test_e2e_pipeline.py/test_secret_boundaries.py).
    for _ in range(2000):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"не дождались: {description}")


async def test_write_heartbeat_writes_iso_timestamp(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    before = datetime.now(UTC)

    await write_heartbeat(str(path))

    written_at = datetime.fromisoformat(path.read_text(encoding="utf-8"))
    assert written_at >= before
    assert (datetime.now(UTC) - written_at).total_seconds() < 5.0


async def test_write_heartbeat_overwrites_previous_value(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    await write_heartbeat(str(path))
    first = path.read_text(encoding="utf-8")

    await asyncio.sleep(0.01)
    await write_heartbeat(str(path))
    second = path.read_text(encoding="utf-8")

    assert first != second
    assert datetime.fromisoformat(second) > datetime.fromisoformat(first)


async def test_write_heartbeat_leaves_no_leftover_tmp_file(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    await write_heartbeat(str(path))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["heartbeat"]


async def test_run_heartbeat_worker_writes_before_first_sleep(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    sleep = FakeSleep()

    handle = await run_heartbeat_worker(path=str(path), interval_seconds=60.0, sleep=sleep)
    try:
        assert path.exists()  # написан немедленно, до первого interval_seconds
        await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
        assert sleep.calls == [60.0]
    finally:
        await handle.shutdown()


async def test_run_heartbeat_worker_writes_again_on_each_tick(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    sleep = FakeSleep()

    handle = await run_heartbeat_worker(path=str(path), interval_seconds=60.0, sleep=sleep)
    try:
        await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик")
        first_written = path.read_text(encoding="utf-8")

        sleep.advance()
        await _wait_until(lambda: len(sleep.calls) == 2, description="второй тик")
        second_written = path.read_text(encoding="utf-8")

        assert second_written != first_written
    finally:
        await handle.shutdown()


async def test_heartbeat_worker_handle_shutdown_cancels_the_periodic_task(tmp_path) -> None:
    path = tmp_path / "heartbeat"
    sleep = FakeSleep()
    handle = await run_heartbeat_worker(path=str(path), interval_seconds=60.0, sleep=sleep)
    await _wait_until(lambda: len(sleep.calls) == 1, description="первый тик до shutdown")

    await handle.shutdown()

    assert handle.task.cancelled()


async def test_heartbeat_worker_handle_shutdown_propagates_unexpected_loop_exception(
    tmp_path,
) -> None:
    path = tmp_path / "heartbeat"

    async def _boom_sleep(_seconds: float) -> None:
        raise RuntimeError("boom")

    handle = await run_heartbeat_worker(path=str(path), interval_seconds=60.0, sleep=_boom_sleep)
    # Первый write_heartbeat (asyncio.to_thread) должен успеть завершиться
    # до _boom_sleep — тот же аргумент, что в _wait_until выше.
    for _ in range(2000):
        if handle.task.done():
            break
        await asyncio.sleep(0.001)
    else:
        raise AssertionError("задача не упала")

    with pytest.raises(RuntimeError, match="boom"):
        await handle.shutdown()


async def test_run_heartbeat_worker_raises_for_unwritable_directory(tmp_path) -> None:
    """Сбой самой первой записи — не переходное состояние, пробрасывается
    вызывающему коду (`bootstrap()` останавливает уже открытые ресурсы)."""
    path = tmp_path / "no-such-directory" / "heartbeat"
    with pytest.raises(OSError):
        await run_heartbeat_worker(path=str(path), interval_seconds=60.0)
