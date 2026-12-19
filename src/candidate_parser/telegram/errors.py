"""Ошибки Telegram-адаптера.

Как и `domain.errors.ConfigError`/`sanitized_validation_message`, тексты этих
исключений не содержат текст сообщения, username, отображаемое имя и прочие
персональные значения — только путь поля и суть проблемы (требования 6–7).
"""


class TelegramMessageError(Exception):
    """Сырое сообщение Telegram не прошло валидацию `SourceMessage`.

    Строится из `sanitized_validation_message` (только `loc`+`msg` ошибок
    Pydantic, без `input`) — см. `telegram.normalize.parse_message`.
    """


class TelegramNotAuthorizedError(Exception):
    """Session есть, но не авторизована.

    Адаптер намеренно не выполняет интерактивный login (код из Telegram, ввод
    с stdin) сам: это заблокировало бы event loop и подменило бы ручной,
    контролируемый процесс авторизации (блокер Phase 3, PROJECT_STATE.md)
    молчаливым ожиданием на сервере. Авторизация — отдельный однократный шаг
    вне этого адаптера.
    """
