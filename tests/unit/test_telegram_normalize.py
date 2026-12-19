"""Тесты нормализации Telegram-сообщений (Phase 3, требования 4-6).

`FakeRawMessage` реализует `normalize.RawTelegramMessage` по одним только
именам полей (Protocol — структурная типизация): модуль нормализации не знает
и не должен знать про Telethon (требование 1/8), поэтому фейк здесь — обычный
dataclass без единой зависимости на сетевую библиотеку.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import SourceConfig
from candidate_parser.telegram.allowlist import SourceAllowlist
from candidate_parser.telegram.errors import TelegramMessageError
from candidate_parser.telegram.normalize import parse_message

SOURCE = SourceConfig(
    id="portugal_jobs",
    name="Portugal Jobs",
    telegram_chat_id=-1001234567890,
    enabled=True,
    languages=[LanguageCode.EN],
)

ALLOWLIST = SourceAllowlist([SOURCE])


@dataclass(frozen=True)
class FakeRawMessage:
    chat_id: int
    message_id: int
    text: str
    published_at: datetime
    has_attachment: bool = False
    url: str | None = None
    sender_user_id: int | None = None
    sender_username: str | None = None
    sender_display_name: str | None = None


def _raw(**overrides: object) -> FakeRawMessage:
    defaults: dict[str, object] = {
        "chat_id": -1001234567890,
        "message_id": 42,
        "text": "Open to work. Senior Python dev.",
        "published_at": datetime(2026, 7, 17, 10, 30, tzinfo=UTC),
        "has_attachment": False,
        "url": "https://t.me/portugal_jobs/42",
        "sender_user_id": 555,
        "sender_username": "john",
        "sender_display_name": "John",
    }
    defaults.update(overrides)
    return FakeRawMessage(**defaults)


# --- Позитивные: нормализация (требование 4) ----------------------------------


def test_allowed_message_normalizes_to_source_message() -> None:
    message = parse_message(_raw(), ALLOWLIST)
    assert message is not None
    assert message.source_id == "portugal_jobs"
    assert message.chat_id == -1001234567890
    assert message.message_id == 42
    assert message.author.username == "john"
    assert message.author.telegram_user_id == 555


def test_unicode_text_preserved_verbatim() -> None:
    raw_text = "Шукаю роботу 🇺🇦 | Ищу работу | Open to work  \n#hr"
    message = parse_message(_raw(text=raw_text), ALLOWLIST)
    assert message is not None
    assert message.text == raw_text


def test_timezone_preserved() -> None:
    published = datetime(2026, 7, 17, 10, 30, tzinfo=UTC)
    message = parse_message(_raw(published_at=published), ALLOWLIST)
    assert message is not None
    assert message.published_at == published
    assert message.published_at.tzinfo is not None


def test_identifiers_preserved() -> None:
    message = parse_message(
        _raw(chat_id=-1001234567890, message_id=999999, sender_user_id=123456789),
        ALLOWLIST,
    )
    assert message is not None
    assert message.chat_id == -1001234567890
    assert message.message_id == 999999
    assert message.author.telegram_user_id == 123456789


def test_anonymous_author_all_fields_none() -> None:
    message = parse_message(
        _raw(sender_user_id=None, sender_username=None, sender_display_name=None),
        ALLOWLIST,
    )
    assert message is not None
    assert message.author.telegram_user_id is None
    assert message.author.username is None
    assert message.author.display_name is None


# --- Allowlist до чтения содержимого (требование 5) ----------------------------


def test_message_from_unknown_chat_is_ignored() -> None:
    assert parse_message(_raw(chat_id=-1), ALLOWLIST) is None


class _ExplodingRawMessage:
    """`chat_id` читаем свободно; любое другое поле — `AssertionError`.

    Доказывает, что `parse_message` не трогает содержимое сообщения, если
    источник не прошёл allowlist (Phase 3 acceptance: «сообщение не из
    allowlist игнорируется до чтения содержимого»).
    """

    chat_id = -1  # не в ALLOWLIST

    @property
    def message_id(self) -> int:
        raise AssertionError("message_id прочитан до allowlist-проверки")

    @property
    def text(self) -> str:
        raise AssertionError("text прочитан до allowlist-проверки")

    @property
    def published_at(self) -> datetime:
        raise AssertionError("published_at прочитан до allowlist-проверки")

    @property
    def has_attachment(self) -> bool:
        raise AssertionError("has_attachment прочитан до allowlist-проверки")

    @property
    def url(self) -> str | None:
        raise AssertionError("url прочитан до allowlist-проверки")

    @property
    def sender_user_id(self) -> int | None:
        raise AssertionError("sender_user_id прочитан до allowlist-проверки")

    @property
    def sender_username(self) -> str | None:
        raise AssertionError("sender_username прочитан до allowlist-проверки")

    @property
    def sender_display_name(self) -> str | None:
        raise AssertionError("sender_display_name прочитан до allowlist-проверки")


def test_content_not_read_when_chat_not_allowlisted() -> None:
    result = parse_message(_ExplodingRawMessage(), ALLOWLIST)
    assert result is None


def test_disabled_source_message_is_ignored() -> None:
    disabled_source = SourceConfig(
        id="paused",
        name="Paused",
        telegram_chat_id=-1009999999999,
        enabled=False,
        languages=[LanguageCode.RU],
    )
    allowlist = SourceAllowlist([SOURCE, disabled_source])
    assert parse_message(_raw(chat_id=-1009999999999), allowlist) is None


# --- Санитизация ошибок валидации (требование 6) -------------------------------


def test_invalid_message_id_raises_sanitized_error() -> None:
    with pytest.raises(TelegramMessageError) as exc:
        parse_message(_raw(message_id=0), ALLOWLIST)
    assert "message_id" in str(exc.value)


def test_validation_error_does_not_leak_message_text() -> None:
    secret_text = "ПЕРСОНАЛЬНЫЙ_ТЕКСТ_НЕ_ДОЛЖЕН_УТЕЧЬ_0xABCDEF"
    with pytest.raises(TelegramMessageError) as exc:
        parse_message(_raw(message_id=-1, text=secret_text), ALLOWLIST)
    assert secret_text not in str(exc.value)


def test_validation_error_does_not_leak_author_pii() -> None:
    display_name = "Иван Секретный +357-99-000000"
    with pytest.raises(TelegramMessageError) as exc:
        parse_message(_raw(message_id=-1, sender_display_name=display_name), ALLOWLIST)
    assert display_name not in str(exc.value)
    assert "+357-99-000000" not in str(exc.value)
