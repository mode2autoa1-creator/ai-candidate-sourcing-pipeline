"""Read-only контракт Telegram-источника (ADR-0002, `BUILD_SPEC §5.5`).

`TelegramSourceClient` — обычный `Protocol`, не зависящий от Telethon или любой
другой библиотеки: доменная и оркестрационная логика тестируется против фейков
без сетевого клиента вообще (требование 8 текущей задачи).

В интерфейсе физически нет методов отправки: запрет на outreach из этого
адаптера выражен типом, а не дисциплиной (ADR-0002). Добавление любого
`send`/`reply`/`forward` сюда меняет архитектурную гарантию проекта и требует
нового ADR, а не просто ревью кода.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from candidate_parser.domain.models import SourceConfig, SourceMessage


@runtime_checkable
class TelegramSourceClient(Protocol):
    """Асинхронный read-only доступ к сообщениям allowlisted источников."""

    async def start(self) -> None:
        """Подключается и проверяет готовность сессии.

        Не выполняет интерактивный login: сессия обязана быть уже авторизована
        заранее, отдельным разовым шагом (см. `telegram.errors.TelegramNotAuthorizedError`).
        """
        ...

    async def stop(self) -> None:
        """Закрывает соединение."""
        ...

    def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        """Живой поток новых сообщений из allowlisted источников.

        Намеренно НЕ `async def`: реализация — async-генератор (`async def
        listen(self): ... yield ...`), а вызов такой функции сам по себе
        синхронен и сразу возвращает `AsyncIterator` — `await` перед вызовом не
        нужен и был бы ошибкой (`ADR-0002`/`BUILD_SPEC §5.5` показывают
        иллюстративную сигнатуру с `async def`; здесь — техническое уточнение
        под реальный calling convention, тот же контракт «без методов
        отправки», без нового ADR). Использование — `async for message in
        client.listen(): ...`.

        Сообщения из чатов вне allowlist в поток не попадают (фильтрация — до
        нормализации содержимого, требование 5).

        `ready`, если передан, ОБЯЗАН быть установлен (`.set()`) синхронно,
        сразу после подписки на события и до первой точки приостановки
        генератора. Это единственный контрактный способ для вызывающего кода
        дождаться ПОДТВЕРЖДЁННОЙ подписки (`services.ingestion.run_ingestion`
        запускает catch-up только после `ready.wait()`), а не полагаться на
        число тактов event loop (прежний, более хрупкий подход — один
        `asyncio.sleep(0)` — заменён на явный сигнал). Реализация, которая
        подписывается асинхронно (после первого `await`), обязана выставить
        `ready` только после реальной подписки — иначе контракт нарушен молча,
        типами это не ловится, только тестом
        `tests/integration/test_ingestion.py::test_catchup_waits_for_confirmed_subscription`.
        """
        ...

    async def fetch_since(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        """Catch-up: сообщения источника после `last_message_id`.

        `last_message_id=None` означает «с начала истории, видимой клиенту».
        Возвращаемый список не гарантирует отсутствия пересечения с `listen()` —
        дубль по `(chat_id, message_id)` ловится на уровне хранилища (`ARCHITECTURE §5.2`),
        не здесь.
        """
        ...

    async def latest_message_id(self, source: SourceConfig) -> int | None:
        """Текущий последний `message_id` чата, без получения истории сообщений.

        Используется `services.ingestion.run_catchup` для СОВЕРШЕННО нового
        источника (курсор ещё не заведён): вместо `fetch_since(source, None)`,
        который потянул бы всю историю чата целиком, курсор сразу продвигается
        до этого значения — catch-up дальше ловит только то, что появится
        после этого момента (риск неограниченного backfill был задокументирован
        в `DEPLOYMENT_RUNBOOK.md`, Stage 8, как ручной шаг оператора).

        `None`, если в чате клиенту не видно ни одного сообщения.
        """
        ...
