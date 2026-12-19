"""Telegram-адаптер: получение и нормализация сообщений (Phase 3, ADR-0002).

Только адаптер — без бизнес-логики (`PROJECT_RULES §3`). Публичный контракт —
`TelegramSourceClient` (`client.py`, `Protocol`, не зависит от Telethon): в нём
физически нет методов отправки, запрет на outreach выражен типом.

`allowlist.py` проверяет источник по `chat_id` до чтения содержимого сообщения.
`normalize.py` — `parse_message`, безопасная точка входа: строит
`SourceMessage`/`AuthorMetadata` и превращает ошибки валидации в санитизированный
`TelegramMessageError` без текста и PII.

Единственная реализация интерфейса — `TelethonSourceClient` за фабрикой
`create_telethon_client` (`telethon_client.py`, ADR-0002). Это единственный модуль
пакета, который импортирует Telethon.
"""
