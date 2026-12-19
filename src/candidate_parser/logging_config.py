"""Централизованный bootstrap логирования (`SECURITY.md §5`).

Сторонние библиотеки на `DEBUG` утекают PII через СВОИ логгеры, не через наш
код (`candidate_parser.*` нигде не логирует ниже `WARNING` и никогда —
текст/username, см. `tests/integration/test_prefilter_downstream.py::
test_no_pii_in_logs`):

* `aiosqlite` — на `DEBUG` логирует `repr()` вызова `sqlite3.Connection.execute`
  вместе со связанными параметрами: `original_text`, `author_username`,
  `author_display_name` (найдено и задокументировано в Phase 4,
  `SECURITY.md §5`);
* `httpx`/`httpcore` (Phase 5, `integrations/`) — HTTP-клиент к n8n:
  `httpcore` на `DEBUG` логирует сырые байты запроса/ответа целиком, включая
  тело (текст сообщения кандидата, `AnalysisResponse` с evidence-цитатами) и
  заголовки (HMAC-подпись, nonce, timestamp);
* `telethon` — MTProto-клиент: на `DEBUG` логирует содержимое событий/апдейтов.

Раньше это не заводилось кодом (Phase 4: «преждевременная абстракция ради
одной настройки логгера»). Теперь оправдано вторым независимым источником той
же уязвимости (`httpx`/`httpcore`, появившимся вместе с этой границей) — один
общий bootstrap для обеих причин, а не два отдельных workaround.
"""

from __future__ import annotations

import logging

# Даже если root-логгер настроен на DEBUG (для отладки НАШЕГО кода), эти
# сторонние логгеры не должны опускаться ниже WARNING — операционное
# требование `SECURITY.md §5`, теперь закреплено кодом и тестом
# (`tests/unit/test_logging_config.py`,
# `tests/integration/test_logging_config.py`), а не только докстрингом.
THIRD_PARTY_MIN_LEVEL = logging.WARNING
NOISY_THIRD_PARTY_LOGGERS: tuple[str, ...] = ("aiosqlite", "httpx", "httpcore", "telethon")


def configure_logging(*, level: int = logging.INFO) -> None:
    """Настраивает root-логгер и прижимает шумные сторонние логгеры к WARNING+.

    Вызывать один раз при старте процесса (bootstrap), до создания клиентов
    Telethon/httpx/aiosqlite — эффект применяется сразу и не зависит от
    порядка создания клиентов (логгеры глобальны, `logging.getLogger` —
    синглтоны по имени).

    `level` — уровень ДЛЯ НАШЕГО кода (root logger). `logging.basicConfig`
    устанавливает обработчик, только если у root его ещё нет (стандартное
    поведение модуля `logging`) — если что-то до нас уже добавило обработчик
    (например, тестовый раннер), `basicConfig` тихо не сделает ничего, и
    `level` без явного `setLevel` остался бы прежним (обнаружено тестом:
    `tests/unit/test_logging_config.py::test_our_own_logger_is_not_clamped`
    падал под pytest, который сам конфигурирует root раньше нас). Поэтому
    уровень root выставляется явно, а не только через `basicConfig`.

    Сторонние логгеры из `NOISY_THIRD_PARTY_LOGGERS` всегда получают
    `THIRD_PARTY_MIN_LEVEL`, независимо от `level` — вызов с
    `level=logging.DEBUG` (для отладки своего кода) не открывает их снова.
    """
    logging.basicConfig(level=level)
    logging.getLogger().setLevel(level)
    for name in NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(name).setLevel(THIRD_PARTY_MIN_LEVEL)
