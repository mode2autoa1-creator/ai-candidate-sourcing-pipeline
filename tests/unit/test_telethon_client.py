"""Тесты Telethon-адаптера — только против фейков, без реального аккаунта (требование 8).

Покрывает: чистое извлечение полей (`build_raw_message`), безопасный `start()`
(без интерактивного login), `listen()` на мок-событии (Phase 3 acceptance:
«mock live event нормализуется корректно»), `fetch_since` и фабрику
`create_telethon_client` — последняя создаёт локальный файл сессии только во
временном каталоге (`tmp_path`), вне репозитория (требование 7).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from telethon.errors import FloodWaitError

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import SourceConfig
from candidate_parser.telegram.allowlist import SourceAllowlist
from candidate_parser.telegram.errors import TelegramNotAuthorizedError
from candidate_parser.telegram.telethon_client import (
    TelethonSourceClient,
    build_raw_message,
    create_telethon_client,
)

NOW = datetime(2026, 7, 17, 10, 30, tzinfo=UTC)

SOURCE = SourceConfig(
    id="portugal_jobs",
    name="Portugal Jobs",
    telegram_chat_id=-1001234567890,
    enabled=True,
    languages=[LanguageCode.EN],
)


@dataclass
class FakeChat:
    username: str | None = None


@dataclass
class FakeUser:
    id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None


@dataclass
class FakeChannelSender:
    id: int
    username: str | None = None
    title: str | None = None


@dataclass
class FakeMessage:
    id: int
    chat_id: int
    message: str
    date: datetime
    media: object | None = None
    chat: FakeChat | None = None
    sender: object | None = None
    # Ловушка: если бы адаптер читал `.text` вместо `.message`, тест это поймает.
    text: str = "DECOY — если это попало в SourceMessage.text, баг в build_raw_message"

    async def get_sender(self) -> object | None:
        return self.sender


@dataclass
class FakeEvent:
    message: FakeMessage

    async def get_sender(self) -> object | None:
        return self.message.sender


class FakeTelegramClient:
    """Duck-typed замена `telethon.TelegramClient` — без сети и без сессии."""

    def __init__(self, *, authorized: bool = True) -> None:
        self.authorized = authorized
        self.connected = False
        self.disconnect_called = False
        self.handlers: list[tuple[Any, Any]] = []
        self.messages: list[FakeMessage] = []
        self.connect_attempts = 0
        self.connect_failures: list[Exception] = []
        self.iter_messages_calls = 0
        self.iter_messages_limit_calls: list[int | None] = []
        self._flood_wait_failures = 0
        self._flood_wait_seconds = 0

    async def connect(self) -> None:
        self.connect_attempts += 1
        if self.connect_failures:
            raise self.connect_failures.pop(0)
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnect_called = True
        self.connected = False

    async def is_user_authorized(self) -> bool:
        return self.authorized

    def add_event_handler(self, handler: Any, event: Any) -> None:
        self.handlers.append((handler, event))

    def remove_event_handler(self, handler: Any, event: Any) -> None:
        self.handlers.remove((handler, event))

    def fail_next_iter_messages_with_flood_wait(self, *, times: int, seconds: int) -> None:
        self._flood_wait_failures = times
        self._flood_wait_seconds = seconds

    def iter_messages(
        self,
        chat_id: int,
        *,
        min_id: int = 0,
        reverse: bool = False,
        limit: int | None = None,
    ) -> AsyncIterator[FakeMessage]:
        self.iter_messages_calls += 1
        self.iter_messages_limit_calls.append(limit)
        if self._flood_wait_failures > 0:
            self._flood_wait_failures -= 1
            seconds = self._flood_wait_seconds

            async def _raise() -> AsyncIterator[FakeMessage]:
                raise FloodWaitError(request=None, capture=seconds)
                yield  # pragma: no cover — недостижимо, делает функцию генератором

            return _raise()

        async def _gen() -> AsyncIterator[FakeMessage]:
            count = 0
            for message in self.messages:
                if limit is not None and count >= limit:
                    return
                yield message
                count += 1

        return _gen()


# --- build_raw_message: чистое извлечение (требование 4) ----------------------


def test_build_raw_message_maps_core_fields() -> None:
    message = FakeMessage(id=42, chat_id=-1001234567890, message="Open to work", date=NOW)
    raw = build_raw_message(message, sender=None)
    assert raw.chat_id == -1001234567890
    assert raw.message_id == 42
    assert raw.text == "Open to work"
    assert raw.published_at == NOW


def test_build_raw_message_uses_raw_message_field_not_formatted_text() -> None:
    # message.text — производное свойство Telethon (пересборка markdown), а
    # message.message — сырое поле. Декой в FakeMessage.text ловит регресс.
    message = FakeMessage(id=1, chat_id=-1, message="Шукаю роботу 🇺🇦", date=NOW)
    raw = build_raw_message(message, sender=None)
    assert raw.text == "Шукаю роботу 🇺🇦"


def test_build_raw_message_has_attachment_from_media() -> None:
    with_media = FakeMessage(id=1, chat_id=-1, message="", date=NOW, media=object())
    without_media = FakeMessage(id=2, chat_id=-1, message="text", date=NOW, media=None)
    assert build_raw_message(with_media, sender=None).has_attachment is True
    assert build_raw_message(without_media, sender=None).has_attachment is False


def test_build_raw_message_sender_none_gives_anonymous_author() -> None:
    message = FakeMessage(id=1, chat_id=-1, message="hi", date=NOW)
    raw = build_raw_message(message, sender=None)
    assert raw.sender_user_id is None
    assert raw.sender_username is None
    assert raw.sender_display_name is None


def test_build_raw_message_user_sender_display_name_from_first_last() -> None:
    sender = FakeUser(id=555, username="john", first_name="John", last_name="Doe")
    message = FakeMessage(id=1, chat_id=-1, message="hi", date=NOW)
    raw = build_raw_message(message, sender=sender)
    assert raw.sender_user_id == 555
    assert raw.sender_username == "john"
    assert raw.sender_display_name == "John Doe"


def test_build_raw_message_channel_sender_display_name_from_title() -> None:
    sender = FakeChannelSender(id=100, username="channel", title="HR Channel")
    message = FakeMessage(id=1, chat_id=-1, message="hi", date=NOW)
    raw = build_raw_message(message, sender=sender)
    assert raw.sender_display_name == "HR Channel"


def test_build_raw_message_url_uses_public_username_when_available() -> None:
    message = FakeMessage(
        id=42,
        chat_id=-1001234567890,
        message="hi",
        date=NOW,
        chat=FakeChat(username="portugal_jobs"),
    )
    raw = build_raw_message(message, sender=None)
    assert raw.url == "https://t.me/portugal_jobs/42"


def test_build_raw_message_url_falls_back_to_private_channel_link() -> None:
    # -100<internal_id> — маркированный ID канала/супергруппы (см. telethon.utils.resolve_id).
    message = FakeMessage(id=42, chat_id=-1001234567890, message="hi", date=NOW, chat=None)
    raw = build_raw_message(message, sender=None)
    assert raw.url == "https://t.me/c/1234567890/42"


def test_build_raw_message_url_none_for_plain_group_without_username() -> None:
    # Обычная (не супергруппа) группа не кодирует internal id тем же способом —
    # приватной короткой ссылки не существует.
    message = FakeMessage(id=7, chat_id=-987654321, message="hi", date=NOW, chat=None)
    raw = build_raw_message(message, sender=None)
    assert raw.url is None


# --- TelethonSourceClient.start/stop: без интерактивного login ----------------


async def test_start_connects_and_succeeds_when_authorized() -> None:
    fake_client = FakeTelegramClient(authorized=True)
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([]))  # type: ignore[arg-type]
    await client.start()
    assert fake_client.connected is True


async def test_start_raises_and_disconnects_when_not_authorized() -> None:
    fake_client = FakeTelegramClient(authorized=False)
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([]))  # type: ignore[arg-type]
    with pytest.raises(TelegramNotAuthorizedError):
        await client.start()
    assert fake_client.disconnect_called is True


async def test_stop_disconnects() -> None:
    fake_client = FakeTelegramClient()
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([]))  # type: ignore[arg-type]
    await client.stop()
    assert fake_client.disconnect_called is True


# --- fetch_since: catch-up против фейка ----------------------------------------


async def test_fetch_since_returns_only_allowlisted_normalized_messages() -> None:
    fake_client = FakeTelegramClient()
    fake_client.messages = [
        FakeMessage(
            id=10,
            chat_id=SOURCE.telegram_chat_id,
            message="Ищу роботу",
            date=NOW,
            sender=FakeUser(id=1, username="a"),
        ),
        FakeMessage(id=11, chat_id=-1, message="не allowlisted", date=NOW),
    ]
    allowlist = SourceAllowlist([SOURCE])
    client = TelethonSourceClient(client=fake_client, allowlist=allowlist)  # type: ignore[arg-type]

    results = await client.fetch_since(SOURCE, last_message_id=None)

    assert [message.message_id for message in results] == [10]
    assert results[0].author.username == "a"


# --- latest_message_id: seeding курсора нового источника, не история чата -----


async def test_latest_message_id_returns_id_of_first_message_with_limit_one() -> None:
    fake_client = FakeTelegramClient()
    fake_client.messages = [
        FakeMessage(id=999, chat_id=SOURCE.telegram_chat_id, message="последнее", date=NOW),
        FakeMessage(id=998, chat_id=SOURCE.telegram_chat_id, message="предпоследнее", date=NOW),
    ]
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([SOURCE]))  # type: ignore[arg-type]

    result = await client.latest_message_id(SOURCE)

    assert result == 999
    assert fake_client.iter_messages_limit_calls == [1]  # не история чата целиком


async def test_latest_message_id_returns_none_for_empty_chat() -> None:
    fake_client = FakeTelegramClient()
    fake_client.messages = []
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([SOURCE]))  # type: ignore[arg-type]

    result = await client.latest_message_id(SOURCE)

    assert result is None


# --- listen(): mock live event (Phase 3 acceptance) ----------------------------


async def test_listen_yields_normalized_message_for_mock_live_event() -> None:
    fake_client = FakeTelegramClient()
    allowlist = SourceAllowlist([SOURCE])
    client = TelethonSourceClient(client=fake_client, allowlist=allowlist)  # type: ignore[arg-type]

    generator = client.listen()
    pending = asyncio.ensure_future(generator.__anext__())
    for _ in range(1000):
        if fake_client.handlers:
            break
        await asyncio.sleep(0)
    else:
        raise AssertionError("event handler не зарегистрирован")

    handler, _event_filter = fake_client.handlers[0]
    event = FakeEvent(
        message=FakeMessage(
            id=77,
            chat_id=SOURCE.telegram_chat_id,
            message="Шукаю роботу, Senior Python",
            date=NOW,
            sender=FakeUser(id=2, username="ivan"),
        )
    )
    await handler(event)

    message = await asyncio.wait_for(pending, timeout=1)
    assert message.message_id == 77
    assert message.text == "Шукаю роботу, Senior Python"
    assert message.author.username == "ivan"

    await generator.aclose()
    assert fake_client.handlers == []


async def test_listen_ignores_mock_event_from_unallowlisted_chat() -> None:
    fake_client = FakeTelegramClient()
    allowlist = SourceAllowlist([SOURCE])
    client = TelethonSourceClient(client=fake_client, allowlist=allowlist)  # type: ignore[arg-type]

    generator = client.listen()
    pending = asyncio.ensure_future(generator.__anext__())
    for _ in range(1000):
        if fake_client.handlers:
            break
        await asyncio.sleep(0)
    else:
        raise AssertionError("event handler не зарегистрирован")
    handler, _ = fake_client.handlers[0]

    ignored_event = FakeEvent(
        message=FakeMessage(id=1, chat_id=-1, message="не наш чат", date=NOW)
    )
    allowed_event = FakeEvent(
        message=FakeMessage(id=2, chat_id=SOURCE.telegram_chat_id, message="ok", date=NOW)
    )
    await handler(ignored_event)
    await handler(allowed_event)

    message = await asyncio.wait_for(pending, timeout=1)
    assert message.message_id == 2  # первое, не прошедшее allowlist, пропущено

    await generator.aclose()


# --- listen(ready=...): подтверждённая подписка (требование 1) ----------------


async def test_listen_sets_ready_synchronously_after_subscribing() -> None:
    fake_client = FakeTelegramClient()
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([SOURCE]))  # type: ignore[arg-type]
    ready = asyncio.Event()

    generator = client.listen(ready=ready)
    pending = asyncio.ensure_future(generator.__anext__())
    # Один такт event loop: подписка и ready.set() — синхронный код, без await
    # перед ними (контракт `TelegramSourceClient.listen`).
    await asyncio.sleep(0)

    assert ready.is_set()
    assert fake_client.handlers != []

    pending.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await pending
    await generator.aclose()


async def test_listen_without_ready_argument_still_works() -> None:
    """`ready` необязателен — старые вызовы (`client.listen()`) не ломаются."""
    fake_client = FakeTelegramClient()
    client = TelethonSourceClient(client=fake_client, allowlist=SourceAllowlist([SOURCE]))  # type: ignore[arg-type]

    generator = client.listen()
    pending = asyncio.ensure_future(generator.__anext__())
    await asyncio.sleep(0)
    assert fake_client.handlers != []

    pending.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await pending
    await generator.aclose()


# --- reconnect: ограниченный backoff на OSError, не на авторизацию/конфиг -----


async def test_start_retries_connect_on_os_error_with_exponential_backoff() -> None:
    fake_client = FakeTelegramClient()
    fake_client.connect_failures = [OSError("net down"), OSError("net down")]
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    client = TelethonSourceClient(
        client=fake_client,
        allowlist=SourceAllowlist([]),
        max_reconnect_attempts=5,
        reconnect_base_delay_seconds=1.0,
        reconnect_max_delay_seconds=30.0,
        sleep=fake_sleep,
        jitter=lambda: 1.0,  # без случайности — предсказуемые величины в тесте
    )  # type: ignore[arg-type]

    await client.start()

    assert fake_client.connect_attempts == 3
    assert sleep_calls == [1.0, 2.0]  # base * 2**0, base * 2**1 (полный джиттер = 1.0)
    assert fake_client.connected is True


async def test_start_gives_up_after_max_reconnect_attempts() -> None:
    fake_client = FakeTelegramClient()
    fake_client.connect_failures = [OSError("net down")] * 10  # больше допустимого

    async def fake_sleep(seconds: float) -> None:
        pass

    client = TelethonSourceClient(
        client=fake_client,
        allowlist=SourceAllowlist([]),
        max_reconnect_attempts=3,
        sleep=fake_sleep,
        jitter=lambda: 1.0,
    )  # type: ignore[arg-type]

    with pytest.raises(OSError):
        await client.start()

    assert fake_client.connect_attempts == 3  # не больше границы


class _FakeConfigError(Exception):
    """Имитирует RPCError-подобную ошибку конфигурации Telethon (не `OSError`)."""


async def test_start_does_not_retry_non_os_error() -> None:
    """Требование 6: ошибки авторизации/конфигурации не повторяются."""
    fake_client = FakeTelegramClient()
    fake_client.connect_failures = [_FakeConfigError("bad api_id")]
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    client = TelethonSourceClient(
        client=fake_client, allowlist=SourceAllowlist([]), sleep=fake_sleep
    )  # type: ignore[arg-type]

    with pytest.raises(_FakeConfigError):
        await client.start()

    assert fake_client.connect_attempts == 1  # ни одной попытки повтора
    assert sleep_calls == []


async def test_start_does_not_retry_not_authorized() -> None:
    """`TelegramNotAuthorizedError` поднимается после успешного connect — вне
    зоны retry (та проверяет только сам `connect()`), поэтому происходит сразу."""
    fake_client = FakeTelegramClient(authorized=False)
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    client = TelethonSourceClient(
        client=fake_client, allowlist=SourceAllowlist([]), sleep=fake_sleep
    )  # type: ignore[arg-type]

    with pytest.raises(TelegramNotAuthorizedError):
        await client.start()

    assert fake_client.connect_attempts == 1
    assert sleep_calls == []


# --- FloodWait: ограниченное ожидание ровно того, что просит Telegram ---------


async def test_fetch_since_retries_on_flood_wait_and_succeeds() -> None:
    fake_client = FakeTelegramClient()
    fake_client.fail_next_iter_messages_with_flood_wait(times=1, seconds=5)
    fake_client.messages = [
        FakeMessage(id=10, chat_id=SOURCE.telegram_chat_id, message="ok", date=NOW)
    ]
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    client = TelethonSourceClient(
        client=fake_client, allowlist=SourceAllowlist([SOURCE]), sleep=fake_sleep
    )  # type: ignore[arg-type]

    results = await client.fetch_since(SOURCE, last_message_id=None)

    assert sleep_calls == [5.0]  # ждём РОВНО то, что попросил Telegram
    assert [m.message_id for m in results] == [10]
    assert fake_client.iter_messages_calls == 2  # неудачная + успешная попытка


async def test_fetch_since_gives_up_after_max_flood_wait_retries() -> None:
    fake_client = FakeTelegramClient()
    fake_client.fail_next_iter_messages_with_flood_wait(times=10, seconds=1)

    async def fake_sleep(seconds: float) -> None:
        pass

    client = TelethonSourceClient(
        client=fake_client,
        allowlist=SourceAllowlist([SOURCE]),
        max_flood_wait_retries=2,
        sleep=fake_sleep,
    )  # type: ignore[arg-type]

    with pytest.raises(FloodWaitError):
        await client.fetch_since(SOURCE, last_message_id=None)

    assert fake_client.iter_messages_calls == 3  # изначальная попытка + 2 повтора


async def test_fetch_since_does_not_wait_beyond_max_flood_wait_seconds() -> None:
    """Telegram попросил ждать 10000с — это превышает разумную границу, поэтому
    адаптер даже не пытается ждать, сразу поднимает ошибку (ограниченный backoff)."""
    fake_client = FakeTelegramClient()
    fake_client.fail_next_iter_messages_with_flood_wait(times=1, seconds=10_000)
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    client = TelethonSourceClient(
        client=fake_client,
        allowlist=SourceAllowlist([SOURCE]),
        max_flood_wait_seconds=300,
        sleep=fake_sleep,
    )  # type: ignore[arg-type]

    with pytest.raises(FloodWaitError):
        await client.fetch_since(SOURCE, last_message_id=None)

    assert sleep_calls == []


# --- create_telethon_client: конструктор без сети (требования 2, 7) -----------


def test_create_telethon_client_builds_without_network(tmp_path: Path) -> None:
    allowlist = SourceAllowlist([SOURCE])
    session_path = tmp_path / "test_parser.session"

    client = create_telethon_client(
        api_id=12345,
        api_hash="not_a_real_hash",
        session_path=session_path,
        allowlist=allowlist,
    )

    assert isinstance(client, TelethonSourceClient)
    # Файл сессии Telethon создаёт локально уже в конструкторе (SQLiteSession);
    # сеть при этом не трогается. Путь — временный каталог, вне репозитория.
    assert session_path.exists()
