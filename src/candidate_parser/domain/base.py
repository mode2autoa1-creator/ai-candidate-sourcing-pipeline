"""Базовые строгие типы и модели, переиспользуемые всеми доменными контрактами.

Одна точка правды для строгости (требование 4):
- `extra="forbid"` — неизвестные поля отвергаются;
- строгие скаляры (`strict=True`) — «3» не станет 3, «true» не станет True;
  некорректный тип падает, а не молча приводится;
- непустые строки там, где значение обязательно;
- модели `frozen` — после создания неизменяемы.

Две базы различаются одним: `_ConfigModel` дополнительно обрезает пробелы в строках
(в YAML это удобно), а `_StrictModel` — НЕТ (текст сообщения сохраняется как есть,
evidence — требование 6). Оба флага наследуются: Pydantic сливает `model_config`
по иерархии, поэтому `_ConfigModel` получает и `extra="forbid"`, и `frozen=True`.

Зависит только от pydantic. Никакого I/O, сети, базы и `Any` (PROJECT_RULES §3).
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# Идентификатор: нижний регистр, буквы/цифры/подчёркивание. Используется как
# ключ вакансии/источника и как безопасная основа имени файла.
IdStr = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[a-z0-9_]+$")]

# Непустая строка после обрезки пробелов. Пустое обязательное значение → ошибка.
NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

# Целое в диапазоне процента, строгий тип.
Percent = Annotated[int, Field(strict=True, ge=0, le=100)]

# Неотрицательное целое, строгий тип.
NonNegInt = Annotated[int, Field(strict=True, ge=0)]

# Положительное целое, строгий тип (message_id в Telegram начинается с 1).
PositiveInt = Annotated[int, Field(strict=True, gt=0)]


class _StrictModel(BaseModel):
    """Строгая неизменяемая база БЕЗ нормализации строк.

    Не обрезает пробелы: для текста сообщения это важно — исходный текст обязан
    сохраняться байт-в-байт как evidence (требование 6).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class _ConfigModel(_StrictModel):
    """База конфиг-моделей: дополнительно обрезает пробелы в строковых значениях."""

    model_config = ConfigDict(str_strip_whitespace=True)
