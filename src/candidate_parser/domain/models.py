"""Pydantic-контракты конфигурации и входящего сообщения.

Здесь `SourceConfig`, `VacancyConfig` (конфигурация) и `SourceMessage`,
`AuthorMetadata` (нормализованное входящее сообщение). Модели анализа
(`AnalysisRequest`/`AnalysisResponse`, профиль, scoring) — следующие шаги Phase 1,
их тут нет намеренно.

Строгость (требование 4) и общие типы (`IdStr`, `NonEmptyStr`, `Percent`, …) вместе с
базами `_StrictModel`/`_ConfigModel` живут в `domain/base.py` — одна точка правды,
переиспользуемая и здесь, и в `analysis.py`, и в `results.py`.

Две базы различаются одним: конфиг-модели обрезают пробелы в строках (в YAML это
удобно), а модели сообщения — НЕТ (текст сообщения сохраняется как есть, см. ниже).

Домен не зависит от Telethon и любой Telegram-библиотеки: это чистые контракты,
которые адаптер (Phase 3) заполняет, а не наоборот.
"""

from typing import Annotated

from pydantic import AwareDatetime, Field, StrictBool, StrictInt

from candidate_parser.domain.base import (
    IdStr,
    NonEmptyStr,
    NonNegInt,
    Percent,
    PositiveInt,
    _ConfigModel,
    _StrictModel,
)
from candidate_parser.domain.enums import LanguageCode, WorkMode


class SourceConfig(_ConfigModel):
    """Один источник из белого списка (`config/sources.yaml`)."""

    id: IdStr
    name: NonEmptyStr
    telegram_chat_id: StrictInt
    enabled: StrictBool = True
    languages: Annotated[list[LanguageCode], Field(min_length=1)]
    category: NonEmptyStr | None = None


class VacancyConfig(_ConfigModel):
    """Одна активная вакансия. В новом формате — один YAML-файл на вакансию.

    Пороги решения об отчёте (`notification_threshold`, `min_coverage`,
    `report_cooldown_days`) относятся к скорингу Phase 6, но задаются на вакансии,
    поэтому живут в её контракте. Значения по умолчанию совпадают с
    `PROJECT_LOGIC §8 шаг 11`.
    """

    id: IdStr
    title: NonEmptyStr
    active: StrictBool = True

    role_aliases: list[NonEmptyStr] = Field(default_factory=list)
    must_have: list[NonEmptyStr] = Field(default_factory=list)
    nice_to_have: list[NonEmptyStr] = Field(default_factory=list)
    disqualifiers: list[NonEmptyStr] = Field(default_factory=list)

    minimum_experience_years: NonNegInt = 0

    accepted_locations: list[NonEmptyStr] = Field(default_factory=list)
    accepted_work_modes: list[WorkMode] = Field(default_factory=list)

    notification_threshold: Percent = 70
    min_coverage: Percent = 40
    report_cooldown_days: NonNegInt = 30


class AuthorMetadata(_StrictModel):
    """Публичная информация об авторе сообщения.

    Только то, что Telegram отдаёт публично и что нужно рекрутингу и дедупликации
    (`BUILD_SPEC §8.5`, `§10.3`): user id, username, отображаемое имя. Все поля
    необязательны — бывают анонимные авторы и посты от имени канала.

    Чувствительные поля (телефон, email) сюда НЕ входят: их не берут из профиля,
    а только из текста сообщения на этапе анализа, и хранятся они отдельно как
    контакты кандидата (требование 5).
    """

    telegram_user_id: StrictInt | None = None
    username: str | None = None
    display_name: str | None = None


class SourceMessage(_StrictModel):
    """Одно нормализованное сообщение из allowlisted источника.

    Форма, которую отдаёт Telegram-адаптер (`BUILD_SPEC §5.5`) и которая уходит в
    n8n (`§10.3`). Ключ идемпотентности — `(chat_id, message_id)`.

    `text` хранится БЕЗ нормализации: Unicode, украинский/русский/английский и
    смешанный текст сохраняются как есть, включая пробелы и эмодзи. Любая чистка
    для префильтра происходит отдельно и исходный текст не портит (требование 6,
    `PROJECT_LOGIC §8 шаг 3`). Пустой текст допустим — бывают сообщения из одного
    вложения.
    """

    source_id: IdStr
    chat_id: StrictInt
    message_id: PositiveInt
    text: str
    published_at: AwareDatetime
    url: str | None = None
    has_attachment: StrictBool = False
    author: AuthorMetadata
