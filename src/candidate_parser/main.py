"""Точка входа контейнера (`Dockerfile: ENTRYPOINT ["python", "-m", "candidate_parser.main"]`).

Тонкая обёртка над `bootstrap.py` (composition root): читает `os.environ`,
настраивает логирование, запускает приложение, ждёт `SIGTERM`/`SIGINT` и
выполняет controlled shutdown (`Application.shutdown()`).

Единственный модуль пакета, который реально конструирует `TelethonSourceClient`/
`HttpxN8nTransport` против внешнего мира — `bootstrap()` вызывается здесь БЕЗ
фейков (в отличие от `tests/integration/test_bootstrap.py`). Поэтому у этого
модуля нет собственных тестов, кроме дымового `python -m candidate_parser.main
--help`-подобной проверки: вся проверяемая логика (разбор конфигурации,
lifecycle, обработка частичного отказа) уже покрыта тестами `bootstrap.py`,
который эта функция лишь оборачивает сигналами ОС и `os.environ`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal

from candidate_parser.bootstrap import bootstrap, load_app_config
from candidate_parser.domain.errors import ConfigError
from candidate_parser.logging_config import configure_logging

_LOGGER = logging.getLogger(__name__)


async def _run() -> None:
    try:
        config = load_app_config(os.environ)
    except ConfigError as exc:
        # Уровень логирования ещё не выбран (конфиг не разобран) — INFO
        # безопасен по умолчанию. `str(exc)` по контракту `ConfigError`
        # (`domain/errors.py`) никогда не содержит значений/секретов, только
        # имя переменной и суть проблемы.
        configure_logging(level=logging.INFO)
        _LOGGER.error("configuration invalid, refusing to start", extra={"error": str(exc)})
        raise SystemExit(1) from exc

    # `bootstrap()` сама вызывает `configure_logging(level=config.log_level)`
    # как первый шаг (до создания Telethon/httpx/aiosqlite клиентов,
    # `bootstrap.py` docstring) — здесь второй раз не требуется.
    app = await bootstrap(config)
    _LOGGER.info("candidate_parser started")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    await stop.wait()
    _LOGGER.info("shutdown signal received, stopping")
    await app.shutdown()
    _LOGGER.info("candidate_parser stopped cleanly")


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
