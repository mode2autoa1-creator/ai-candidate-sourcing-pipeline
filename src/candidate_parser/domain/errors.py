"""Доменные ошибки и безопасное форматирование ошибок валидации."""

from pydantic import ValidationError


class ConfigError(Exception):
    """Конфигурация невалидна и загрузка должна прерваться немедленно (fail-fast).

    Сообщение обязано быть понятным, но НЕ раскрывать секреты и НЕ дублировать
    полное содержимое конфигурации: только имя файла, путь до поля и суть проблемы
    (Phase 1, требование 5). Значения полей в текст ошибки не подставляются —
    среди них могут быть chat_id и прочие чувствительные идентификаторы.
    """


def sanitized_validation_message(exc: ValidationError, *, prefix: str = "") -> str:
    """Форматирует ошибку валидации по пути поля и сути, БЕЗ входных значений.

    Берём только `loc` и `msg`. Поле `input` (а с ним весь текст сообщения,
    username, chat_id и прочие персональные значения) в текст НЕ попадает —
    это требование и для конфигов (5), и для сообщений (7).
    """
    parts: list[str] = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(node) for node in err["loc"]) or "(root)"
        parts.append(f"{loc}: {err['msg']}")
    body = "; ".join(parts)
    return f"{prefix}: {body}" if prefix else body
