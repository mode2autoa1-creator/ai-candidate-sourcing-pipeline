"""Сырые данные Telegram → доменные `SourceMessage`/`AuthorMetadata`.

Точка входа — `parse_message`: сверяет `chat_id` с allowlist ДО того, как
читает текст/автора (Phase 3 acceptance: «сообщение не из allowlist
игнорируется до чтения содержимого»), и превращает `ValidationError` в
`TelegramMessageError` без текста сообщения и PII (требования 6–7, тот же
принцип, что и `ConfigError`/`sanitized_validation_message` в `domain/errors.py`).

`RawTelegramMessage` — узкий protocol с ровно тем, что нужно для нормализации.
Модуль не импортирует Telethon и вообще ничего не знает о конкретной библиотеке
(требование 1): конкретный адаптер (`telethon_client.py`) адаптирует объекты
Telethon к этому protocol, а тесты подставляют лёгкие фейки без какой-либо
сетевой библиотеки (требование 8).
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from pydantic import ValidationError

from candidate_parser.domain.errors import sanitized_validation_message
from candidate_parser.domain.models import SourceConfig, SourceMessage
from candidate_parser.telegram.allowlist import SourceAllowlist
from candidate_parser.telegram.errors import TelegramMessageError


class RawTelegramMessage(Protocol):
    """Ровно те поля, которые нужны для сборки `SourceMessage`/`AuthorMetadata`.

    Строгих типов здесь достаточно: реальная валидация (диапазоны, timezone,
    непустые идентификаторы) остаётся одной точкой правды — `SourceMessage`
    (Pydantic), а не дублируется здесь.
    """

    @property
    def chat_id(self) -> int: ...

    @property
    def message_id(self) -> int: ...

    @property
    def text(self) -> str: ...

    @property
    def published_at(self) -> datetime: ...

    @property
    def has_attachment(self) -> bool: ...

    @property
    def url(self) -> str | None: ...

    @property
    def sender_user_id(self) -> int | None: ...

    @property
    def sender_username(self) -> str | None: ...

    @property
    def sender_display_name(self) -> str | None: ...


def parse_message(raw: RawTelegramMessage, allowlist: SourceAllowlist) -> SourceMessage | None:
    """Безопасная точка входа адаптера.

    Сначала проверяет `raw.chat_id` по allowlist — это единственное поле,
    прочитанное до решения. Если источник не разрешён или выключен, остальные
    поля `raw` не читаются вовсе, а функция просто возвращает `None`: сообщение
    молча игнорируется (требование 5).

    Если источник разрешён, но данные не проходят валидацию `SourceMessage`
    (например, `message_id <= 0`), поднимает `TelegramMessageError` с
    санитизированным текстом: без текста сообщения, username, отображаемого
    имени и прочих PII (требование 6).
    """
    source = allowlist.resolve(raw.chat_id)
    if source is None:
        return None
    return _build_source_message(raw, source)


def _build_source_message(raw: RawTelegramMessage, source: SourceConfig) -> SourceMessage:
    payload = {
        "source_id": source.id,
        "chat_id": raw.chat_id,
        "message_id": raw.message_id,
        "text": raw.text,
        "published_at": raw.published_at,
        "url": raw.url,
        "has_attachment": raw.has_attachment,
        "author": {
            "telegram_user_id": raw.sender_user_id,
            "username": raw.sender_username,
            "display_name": raw.sender_display_name,
        },
    }
    try:
        return SourceMessage.model_validate(payload)
    except ValidationError as exc:
        message = sanitized_validation_message(exc, prefix="SourceMessage")
        raise TelegramMessageError(message) from None
