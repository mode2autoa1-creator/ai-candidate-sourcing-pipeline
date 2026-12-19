"""Telethon за `TelegramSourceClient` (ADR-0002) + фабрика клиента.

Единственный модуль пакета, который импортирует Telethon (`PROJECT_RULES §3`:
`telegram/` — адаптер, без бизнес-логики; `domain/` и `telegram/normalize.py`
про Telethon ничего не знают, см. их докстринги). `telethon.*` в `pyproject.toml`
помечен `ignore_missing_imports` — у пакета нет inline-типов (`py.typed`), поэтому
mypy трактует символы Telethon как `Any`; извлечение полей ниже — единственное
место, где это осознанно допустимо.

Конструктор клиента (`create_telethon_client`) НЕ подключается к сети — Telethon
делает это только в `connect()`/`start()`. Но само конструирование
`TelegramClient(session, ...)` уже создаёт/открывает файл сессии на диске
(`telethon.sessions.SQLiteSession` делает это в `__init__`, до первого запроса),
поэтому даже вызов фабрики требует безопасного пути (вне репозитория; в тестах —
только фейковый клиент, без единого реального `TelegramClient`, требования 7–8).

`start()` только подключается и проверяет, что сессия уже авторизована.
Интерактивный login (код из Telegram, ввод с stdin) здесь никогда не
выполняется: это заблокировало бы event loop и обошло бы ручной, контролируемый
процесс авторизации (блокер Phase 3, `PROJECT_STATE.md`). Вместо этого — явная
`TelegramNotAuthorizedError`.

## Resilience (offline-задача: FloodWait/reconnect с ограниченным backoff)

Два независимых, узко нацеленных механизма — не один общий «retry helper»,
потому что семантика разная (`PROJECT_RULES §6`: свой helper, ограниченный,
backoff+jitter, `tenacity` не добавляем):

* **reconnect** (`_connect_with_reconnect`, вокруг `client.connect()` в
  `start()`) — ловит только `OSError` (сетевые обрывы: `ConnectionError`,
  `TimeoutError` и т.п.), экспоненциальный backoff с полным джиттером,
  ограниченное число попыток. `OSError` не пересекается с иерархией ошибок
  Telethon (`RPCError` и потомки, включая `ApiIdInvalidError` и прочие ошибки
  конфигурации) и с нашей `TelegramNotAuthorizedError` — обе НЕ повторяются,
  просто потому что не пойманы этим `except`, без явного списка исключений
  («не повторяй ошибки авторизации и конфигурации» — требование 6).
* **FloodWait** (`_fetch_since_with_flood_wait`, вокруг `iter_messages` в
  `fetch_since`) — ловит `telethon.errors.FloodWaitError`, ждёт РОВНО
  `error.seconds` (это и есть протокол FloodWait — не наша величина), но не
  дольше `max_flood_wait_seconds` суммарно и не больше `max_flood_wait_retries`
  раз: без обеих границ сервер мог бы вынудить нас ждать неограниченно долго.

`sleep`/`jitter` — параметры конструктора (по умолчанию `asyncio.sleep`/
`random.random`), внедряемые: тесты подставляют фейк без реального ожидания
(требование 7).
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from telethon import TelegramClient, events
from telethon import utils as telethon_utils
from telethon.errors import FloodWaitError
from telethon.tl.types import PeerChannel

from candidate_parser.domain.models import SourceConfig, SourceMessage
from candidate_parser.telegram.allowlist import SourceAllowlist
from candidate_parser.telegram.errors import TelegramNotAuthorizedError
from candidate_parser.telegram.normalize import parse_message

_LOGGER = logging.getLogger(__name__)

SleepFunc = Callable[[float], Awaitable[None]]
JitterFunc = Callable[[], float]

# Границы по умолчанию. Не из .env — это Python-уровень устойчивости адаптера,
# а не бизнес-конфигурация (в отличие от CATCHUP_INTERVAL_SECONDS).
DEFAULT_MAX_RECONNECT_ATTEMPTS = 5
DEFAULT_RECONNECT_BASE_DELAY_SECONDS = 1.0
DEFAULT_RECONNECT_MAX_DELAY_SECONDS = 30.0
DEFAULT_MAX_FLOOD_WAIT_RETRIES = 3
DEFAULT_MAX_FLOOD_WAIT_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class TelethonRawMessage:
    """Реализация `normalize.RawTelegramMessage` для сообщений Telethon."""

    chat_id: int
    message_id: int
    text: str
    published_at: datetime
    has_attachment: bool
    url: str | None
    sender_user_id: int | None
    sender_username: str | None
    sender_display_name: str | None


def _sender_display_name(sender: Any) -> str | None:
    """Имя пользователя (`first_name`/`last_name`) либо название канала (`title`).

    Только публичные поля профиля (`BUILD_SPEC §8.5`) — скрытый телефон и прочие
    закрытые данные здесь не запрашиваются.
    """
    first = getattr(sender, "first_name", None)
    last = getattr(sender, "last_name", None)
    if first or last:
        return " ".join(part for part in (first, last) if part)
    title = getattr(sender, "title", None)
    return str(title) if title else None


def _build_url(message: Any, chat_id: int) -> str | None:
    """Публичная ссылка на сообщение, если её можно построить без сети.

    Приоритет — публичный username чата (если уже загружен на `message.chat`,
    без дополнительного запроса). Иначе для каналов/супергрупп — приватная
    ссылка `t.me/c/<internal_id>/<message_id>`; `resolve_id` — функция самого
    Telethon (не переизобретённая арифметика marked ID, источник ошибок).
    Для обычных групп и личных чатов публичной ссылки не существует — `None`.
    """
    chat = getattr(message, "chat", None)
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message.id}"
    internal_id, peer_type = telethon_utils.resolve_id(chat_id)
    if peer_type is PeerChannel:
        return f"https://t.me/c/{internal_id}/{message.id}"
    return None


def build_raw_message(message: Any, sender: Any) -> TelethonRawMessage:
    """Чистое (без I/O) извлечение полей из уже полученных объектов Telethon.

    `message`/`sender` — уже загруженные объекты (`events.NewMessage.Event.message`
    и результат `get_sender()`); сама функция сеть не трогает, поэтому её легко
    тестировать без реального клиента (требование 8).

    `message.message`, а не `message.text`: `.text` — производное свойство,
    которое пересобирает markdown из entities через `client.parse_mode` и может
    изменить исходную строку. `.message` — сырое поле как есть, без потери
    Unicode (требование 4). `message.date` у Telethon уже timezone-aware (UTC).
    """
    chat_id: int = message.chat_id
    return TelethonRawMessage(
        chat_id=chat_id,
        message_id=message.id,
        text=message.message or "",
        published_at=message.date,
        has_attachment=message.media is not None,
        url=_build_url(message, chat_id),
        sender_user_id=getattr(sender, "id", None),
        sender_username=getattr(sender, "username", None),
        sender_display_name=_sender_display_name(sender),
    )


class TelethonSourceClient:
    """Реализация `TelegramSourceClient` (Protocol, `client.py`) поверх Telethon.

    Никаких методов отправки — их нет в интерфейсе, и они не добавлены здесь
    (ADR-0002, требование 3 текущей задачи).
    """

    def __init__(
        self,
        client: TelegramClient,
        allowlist: SourceAllowlist,
        *,
        max_reconnect_attempts: int = DEFAULT_MAX_RECONNECT_ATTEMPTS,
        reconnect_base_delay_seconds: float = DEFAULT_RECONNECT_BASE_DELAY_SECONDS,
        reconnect_max_delay_seconds: float = DEFAULT_RECONNECT_MAX_DELAY_SECONDS,
        max_flood_wait_retries: int = DEFAULT_MAX_FLOOD_WAIT_RETRIES,
        max_flood_wait_seconds: float = DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        sleep: SleepFunc = asyncio.sleep,
        jitter: JitterFunc = random.random,
    ) -> None:
        self._client = client
        self._allowlist = allowlist
        self._max_reconnect_attempts = max_reconnect_attempts
        self._reconnect_base_delay_seconds = reconnect_base_delay_seconds
        self._reconnect_max_delay_seconds = reconnect_max_delay_seconds
        self._max_flood_wait_retries = max_flood_wait_retries
        self._max_flood_wait_seconds = max_flood_wait_seconds
        self._sleep = sleep
        self._jitter = jitter

    async def start(self) -> None:
        await self._connect_with_reconnect()
        if not await self._client.is_user_authorized():
            await self._client.disconnect()
            raise TelegramNotAuthorizedError(
                "Telethon session не авторизована. Интерактивная авторизация — "
                "отдельный разовый шаг вне адаптера."
            )

    async def _connect_with_reconnect(self) -> None:
        """`client.connect()` с ограниченным backoff+jitter только на `OSError`.

        `OSError` (и потомки — `ConnectionError`, `TimeoutError`) — сетевые
        обрывы, ради которых это и нужно (`ARCHITECTURE §5.1`: «Telegram
        отключился → reconnect»). Любая ошибка Telethon (`RPCError` — плохой
        `api_id`/`api_hash` и т.п.) — другая иерархия, `except OSError` её не
        ловит и не повторяет (требование 6: не повторять ошибки конфигурации).
        """
        attempt = 0
        while True:
            try:
                await self._client.connect()
                return
            except OSError:
                attempt += 1
                if attempt >= self._max_reconnect_attempts:
                    raise
                exp_delay = min(
                    self._reconnect_max_delay_seconds,
                    self._reconnect_base_delay_seconds * (2 ** (attempt - 1)),
                )
                delay = exp_delay * self._jitter()  # полный джиттер: [0, exp_delay)
                _LOGGER.warning(
                    "Telegram connect failed, retrying with backoff",
                    extra={"attempt": attempt, "delay_seconds": round(delay, 3)},
                )
                await self._sleep(delay)

    async def stop(self) -> None:
        await self._client.disconnect()

    async def listen(self, *, ready: asyncio.Event | None = None) -> AsyncIterator[SourceMessage]:
        """Живой поток. Пересечение с `fetch_since` — по дизайну (`ARCHITECTURE §5.2`)."""
        queue: asyncio.Queue[Any] = asyncio.Queue()
        event_filter = events.NewMessage()

        async def _handler(event: Any) -> None:
            await queue.put(event)

        self._client.add_event_handler(_handler, event_filter)
        if ready is not None:
            # Синхронно, до первой точки приостановки — контракт Protocol
            # (`telegram/client.py::TelegramSourceClient.listen`): вызывающий
            # код ждёт именно этот сигнал, а не гадает по тактам event loop.
            ready.set()
        try:
            while True:
                event = await queue.get()
                sender = await event.get_sender()
                raw = build_raw_message(event.message, sender)
                message = parse_message(raw, self._allowlist)
                if message is not None:
                    yield message
        finally:
            self._client.remove_event_handler(_handler, event_filter)

    async def fetch_since(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        return await self._fetch_since_with_flood_wait(source, last_message_id)

    async def _fetch_since_with_flood_wait(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        """Оборачивает один проход `fetch_since` ограниченным ожиданием FloodWait.

        При срабатывании ждём РОВНО `error.seconds` (протокол FloodWait, не
        наша величина), затем повторяем проход целиком с того же
        `last_message_id` — идемпотентно: уже нормализованные в предыдущей
        неудачной попытке сообщения нигде не сохранялись (список собирается
        заново), а дедуп на уровне storage (`UNIQUE(chat_id, message_id)`)
        защищает и от пересечения с результатом предыдущего успешного вызова.
        """
        attempt = 0
        while True:
            try:
                return await self._fetch_since_once(source, last_message_id)
            except FloodWaitError as exc:
                attempt += 1
                exceeded_retries = attempt > self._max_flood_wait_retries
                exceeded_wait = exc.seconds > self._max_flood_wait_seconds
                if exceeded_retries or exceeded_wait:
                    raise
                _LOGGER.warning(
                    "Telegram FloodWait during catch-up, waiting as instructed",
                    extra={
                        "source_id": source.id,
                        "attempt": attempt,
                        "wait_seconds": exc.seconds,
                    },
                )
                await self._sleep(float(exc.seconds))

    async def _fetch_since_once(
        self, source: SourceConfig, last_message_id: int | None
    ) -> list[SourceMessage]:
        results: list[SourceMessage] = []
        min_id = last_message_id if last_message_id is not None else 0
        async for tg_message in self._client.iter_messages(
            source.telegram_chat_id, min_id=min_id, reverse=True
        ):
            sender = await tg_message.get_sender()
            raw = build_raw_message(tg_message, sender)
            message = parse_message(raw, self._allowlist)
            if message is not None:
                results.append(message)
        return results

    async def latest_message_id(self, source: SourceConfig) -> int | None:
        """`limit=1`, без `min_id` — один лёгкий запрос, не история чата."""
        async for tg_message in self._client.iter_messages(
            source.telegram_chat_id, limit=1
        ):
            return int(tg_message.id)
        return None


def create_telethon_client(
    *,
    api_id: int,
    api_hash: str,
    session_path: str | Path,
    allowlist: SourceAllowlist,
) -> TelethonSourceClient:
    """Строит клиент без единого сетевого запроса.

    ВНИМАНИЕ (требование 7): сам конструктор `TelegramClient` создаёт/открывает
    файл сессии по `session_path` на диске, поэтому путь обязан указывать на
    безопасный volume вне репозитория (`SECURITY.md §1`, `.env.example:
    TELETHON_SESSION_PATH`), а не на временное или тестовое место внутри
    рабочего дерева. Эта функция не читает `api_id`/`api_hash` из окружения и
    ничего не логирует — вызывающий код отвечает за то, откуда берёт секреты.
    """
    client = TelegramClient(str(session_path), api_id, api_hash)
    return TelethonSourceClient(client=client, allowlist=allowlist)
